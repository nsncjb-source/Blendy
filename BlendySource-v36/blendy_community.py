"""Community accounts, entries and chat for Blendy.

Local mode is deliberately device-local. Configure Supabase to enable shared
accounts, Google/Apple OAuth and backend-verified role badges.
"""
from __future__ import annotations

import base64
import contextlib
import gzip
import hashlib
import hmac
import http.client
import http.server
import json
import mimetypes
import os
import re
import secrets
import socket
import ssl
import sqlite3
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zstandard
from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QImageReader

EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
MAX_MESSAGE = 2000
MAX_ITEM_TITLE = 100
MAX_ITEM_BODY = 4000


def normalize_email(email: str) -> str:
    return email.strip().lower()


def valid_email(email: str) -> bool:
    return bool(EMAIL_RE.fullmatch(normalize_email(email)))


class CommunityError(Exception):
    pass


class _WebSocket:
    """Small RFC 6455 client for Supabase Realtime, using only the stdlib."""
    GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(self, url):
        parsed=urllib.parse.urlparse(url)
        if parsed.scheme!="wss" or not parsed.hostname:raise CommunityError("Invalid realtime WebSocket URL.")
        self.host=parsed.hostname; self.port=parsed.port or 443
        self.target=parsed.path+(("?"+parsed.query) if parsed.query else "")
        self.sock=None; self._send_lock=threading.Lock()

    def connect(self):
        raw=socket.create_connection((self.host,self.port),timeout=12)
        self.sock=ssl.create_default_context().wrap_socket(raw,server_hostname=self.host)
        self.sock.settimeout(1.0)
        key=base64.b64encode(os.urandom(16)).decode("ascii")
        request=(f"GET {self.target} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode("ascii")
        self.sock.sendall(request)
        response=bytearray()
        while b"\r\n\r\n" not in response:
            block=self.sock.recv(4096)
            if not block:raise CommunityError("Realtime connection closed during handshake.")
            response.extend(block)
            if len(response)>16384:raise CommunityError("Realtime server sent an invalid handshake.")
        headers=response.split(b"\r\n\r\n",1)[0].decode("latin1").split("\r\n")
        if len(headers[0].split())<2 or headers[0].split()[1]!="101":
            raise CommunityError("Realtime server rejected the WebSocket connection.")
        parsed_headers={}
        for line in headers[1:]:
            if ":" in line:
                name,value=line.split(":",1); parsed_headers[name.strip().lower()]=value.strip()
        expected=base64.b64encode(hashlib.sha1((key+self.GUID).encode("ascii")).digest()).decode("ascii")
        if parsed_headers.get("sec-websocket-accept")!=expected:
            raise CommunityError("Realtime server returned an invalid WebSocket handshake.")

    def _send_frame(self, opcode, payload=b""):
        if self.sock is None:raise CommunityError("Realtime WebSocket is disconnected.")
        payload=bytes(payload); length=len(payload); mask=os.urandom(4)
        first=bytes([0x80|(opcode&0x0f)])
        if length<126:head=first+bytes([0x80|length])
        elif length<65536:head=first+bytes([0x80|126])+struct.pack("!H",length)
        else:head=first+bytes([0x80|127])+struct.pack("!Q",length)
        masked=bytes(value^mask[i&3] for i,value in enumerate(payload))
        with self._send_lock:self.sock.sendall(head+mask+masked)

    def send_json(self, value):
        self._send_frame(1,json.dumps(value,separators=(",",":")).encode("utf-8"))

    def _read_exact(self, count, allow_idle=False):
        result=bytearray()
        while len(result)<count:
            try:block=self.sock.recv(count-len(result))
            except socket.timeout:
                if allow_idle and not result:return None
                continue
            if not block:raise CommunityError("Realtime WebSocket was closed.")
            result.extend(block)
        return bytes(result)

    def receive_text(self):
        while True:
            head=self._read_exact(2,allow_idle=True)
            if head is None:return None
            opcode=head[0]&0x0f; length=head[1]&0x7f; masked=bool(head[1]&0x80)
            if length==126:length=struct.unpack("!H",self._read_exact(2))[0]
            elif length==127:length=struct.unpack("!Q",self._read_exact(8))[0]
            if length>8_000_000:raise CommunityError("Realtime message exceeded the safety limit.")
            mask=self._read_exact(4) if masked else b""
            payload=self._read_exact(length) if length else b""
            if masked:payload=bytes(value^mask[i&3] for i,value in enumerate(payload))
            if opcode==8:raise CommunityError("Realtime server closed the connection.")
            if opcode==9:self._send_frame(10,payload); continue
            if opcode in (10,0):continue
            if opcode==1:return payload.decode("utf-8","replace")

    def close(self):
        if self.sock:
            try:self._send_frame(8,struct.pack("!H",1000))
            except Exception:pass
            try:self.sock.close()
            except Exception:pass
            self.sock=None


class CommunityService(QObject):
    """Thread-safe local store plus optional Supabase REST/OAuth adapter."""
    changed = Signal()
    busyChanged = Signal(bool)
    statusChanged = Signal(str)
    oauthFinished = Signal(bool, str)
    operationFinished = Signal(str, object, str)
    uploadProgress = Signal(int)

    def __init__(self, db_path: Path, settings_get, settings_set):
        super().__init__()
        self.db_path = Path(db_path)
        self.settings_get = settings_get
        self.settings_set = settings_set
        self.user = None
        # Remember missing Supabase tables so the UI can explain why the
        # shared feed and authoritative role badge are unavailable.
        self.setup_required = False
        self.messages = []
        self.items = []
        self.marketplace_items = []
        self.marketplace_purchased_ids = set()
        self._oauth_server = None
        self._oauth_thread = None
        self._oauth_verifier = ""
        self._oauth_state = ""
        self._oauth_provider = ""
        self._cloud_lock = threading.Lock()
        self._session_refresh_lock = threading.Lock()
        self._realtime_app = None
        self._realtime_thread = None
        self._realtime_stop = threading.Event()
        self._init_db()
        self._restore_session()
        self.refresh()

    @property
    def cloud_configured(self):
        return bool(self.settings_get("community_supabase_url").strip() and
                    self.settings_get("community_supabase_key").strip())

    @property
    def mode(self):
        return "Supabase shared community" if self.cloud_configured else "Local on this device"

    @contextlib.contextmanager
    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        finally:
            db.close()

    def _init_db(self):
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS community_users(
                    id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL, salt TEXT NOT NULL,
                    display_name TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS community_state(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS community_messages(
                    id TEXT PRIMARY KEY, body TEXT NOT NULL, user_id TEXT NOT NULL,
                    display_name TEXT NOT NULL, email TEXT NOT NULL, title TEXT NOT NULL,
                    created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS community_items(
                    id TEXT PRIMARY KEY, item_title TEXT NOT NULL, body TEXT NOT NULL,
                    user_id TEXT NOT NULL, display_name TEXT NOT NULL, email TEXT NOT NULL,
                    title TEXT NOT NULL, created_at TEXT NOT NULL);
            """)

    def _local_user(self, uid):
        with self._connect() as db:
            row = db.execute("SELECT id,email,display_name FROM community_users WHERE id=?", (uid,)).fetchone()
        if not row:
            return None
        return {"id": row["id"], "email": normalize_email(row["email"]),
                "display_name": row["display_name"], "title": "Member", "provider": "Email"}

    def _restore_session(self):
        with self._connect() as db:
            state = dict(db.execute("SELECT key,value FROM community_state"))
        cloud = state.get("cloud_session")
        if self.cloud_configured and cloud:
            try:
                from blendy_ai import reveal_secret
                session = json.loads(reveal_secret(cloud))
                if session.get("access_token"):
                    self._set_cloud_session(session)
                    return
            except Exception:
                pass
        if not self.cloud_configured and state.get("local_user_id"):
            self.user = self._local_user(state["local_user_id"])

    def _state(self, key, value):
        with self._connect() as db:
            if value is None:
                db.execute("DELETE FROM community_state WHERE key=?", (key,))
            else:
                db.execute("INSERT INTO community_state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))

    def _set_cloud_session(self, session):
        from blendy_ai import protect_secret
        self._state("cloud_session", protect_secret(json.dumps(session)))
        user = session.get("user") or {}
        metadata = user.get("user_metadata") or {}
        email = normalize_email(user.get("email", ""))
        self.user = {"id": user.get("id", ""), "email": email,
                     "display_name": (metadata.get("display_name") or metadata.get("full_name") or email.split("@")[0])[:80],
                     "title": "Member", "provider": metadata.get("provider", "Email")}
        self._fetch_authoritative_profile(session.get("access_token", ""))
        self._start_realtime(session.get("access_token", ""))

    def _cloud_url(self):
        return self.settings_get("community_supabase_url").strip().rstrip("/")

    def _cloud_key(self):
        return self.settings_get("community_supabase_key").strip()

    def _cloud_request(self, path, method="GET", data=None, access_token=None, query=None, prefer=None):
        url = self._cloud_url() + path
        if query:
            url += "?" + urllib.parse.urlencode(query, doseq=True, safe="(),.*:")
        headers = {"apikey": self._cloud_key(), "Content-Type": "application/json"}
        if access_token:
            headers["Authorization"] = "Bearer " + access_token
        if prefer:
            headers["Prefer"] = prefer
        body = None if data is None else json.dumps(data).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=18) as response:
                raw = response.read()
                return json.loads(raw.decode("utf-8")) if raw else None
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:800]
            try:
                parsed = json.loads(detail)
                detail = parsed.get("msg") or parsed.get("message") or parsed.get("error_description") or detail
            except Exception:
                pass
            raise CommunityError(str(detail)) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise CommunityError("Could not reach the Community service. Check the connection and Supabase settings.") from exc

    def _session(self):
        with self._connect() as db:
            state = dict(db.execute("SELECT key,value FROM community_state"))
        if not state.get("cloud_session"):
            return None
        try:
            from blendy_ai import reveal_secret
            session=json.loads(reveal_secret(state["cloud_session"]))
            token=session.get("access_token","")
            try:
                part=token.split(".")[1]; part += "="*((4-len(part)%4)%4)
                expires=json.loads(base64.urlsafe_b64decode(part.encode())).get("exp",0)
            except Exception:expires=0
            if expires > time.time()+90:return session
            with self._session_refresh_lock:
                if session.get("refresh_token"):
                    refreshed=self._auth_request("/token?grant_type=refresh_token",{"refresh_token":session["refresh_token"]})
                    self._set_cloud_session(refreshed)
                    return refreshed
            return session
        except Exception:
            self._state("cloud_session",None)
            self.user=None
            return None

    def _fetch_authoritative_profile(self, access_token):
        if not self.user or not access_token:
            return
        try:
            rows = self._cloud_request("/rest/v1/community_profiles", access_token=access_token,
                                       query={"id": "eq." + self.user["id"], "select": "id,email,display_name,title,is_verified,badge_type"}) or []
            if rows:
                row = rows[0]
                self.user.update({"email": normalize_email(row.get("email") or self.user["email"]),
                                  "display_name": row.get("display_name") or self.user["display_name"],
                                  "title": row.get("title") or "Member",
                                  "is_verified": bool(row.get("is_verified", False)),
                                  "badge_type": row.get("badge_type") or "none"})
        except CommunityError as exc:
            # Auth still works if migration is not applied; never infer Owner client-side.
            self.user.update({"title":"Member","is_verified":False,"badge_type":"none"})
            detail=str(exc).lower()
            if "community_profiles" in detail and ("schema cache" in detail or "could not find" in detail):
                self.setup_required = True

    def _auth_request(self, path, data):
        return self._cloud_request("/auth/v1" + path, method="POST", data=data)

    def rpc(self, name, params=None):
        """Invoke a server-side Blendy operation with the current user session."""
        if not re.fullmatch(r"blendy_[a-z0-9_]+", str(name)):
            raise CommunityError("Invalid Blendy operation.")
        if not self.cloud_configured or not self.user:
            raise CommunityError("Sign in to the shared Community to use this feature.")
        session=self._session(); token=(session or {}).get("access_token")
        if not token: raise CommunityError("Your session expired. Sign in again.")
        return self._cloud_request("/rest/v1/rpc/"+name,"POST",params or {},token)

    def run_rpc_async(self, tag, name, params=None):
        def work():
            try:self.operationFinished.emit(str(tag),self.rpc(name,params),"")
            except Exception as exc:self.operationFinished.emit(str(tag),None,str(exc))
        threading.Thread(target=work,name="BlendySecureOperation",daemon=True).start()

    def query_table_async(self, tag, table, query):
        allowed={"blendy_token_transactions","blendy_admin_audit","blendy_marketplace_audit","blendy_marketplace_listings","blendy_marketplace_purchases","blendy_marketplace_scans","blendy_currency_rules","blendy_conversion_rates"}
        if table not in allowed:raise CommunityError("Unsupported data view.")
        expected_user=str((self.user or {}).get("id") or "") if table=="blendy_marketplace_purchases" else None
        def work():
            try:
                if expected_user and str((self.user or {}).get("id") or "")!=expected_user:return
                session=self._session(); token=(session or {}).get("access_token")
                if not token:raise CommunityError("Your session expired. Sign in again.")
                result=self._cloud_request("/rest/v1/"+table,access_token=token,query=query) or []
                if expected_user and str((self.user or {}).get("id") or "")!=expected_user:return
                self.operationFinished.emit(str(tag),result,"")
            except Exception as exc:self.operationFinished.emit(str(tag),None,str(exc))
        threading.Thread(target=work,name="BlendyReadView",daemon=True).start()

    def refresh_marketplace(self):
        if not self.cloud_configured or not self.user:
            self.marketplace_items=[]; self.marketplace_purchased_ids=set(); self.changed.emit(); return
        def work():
            try:
                session=self._session(); token=(session or {}).get("access_token")
                if not token: raise CommunityError("Your session expired. Sign in again.")
                self.marketplace_items=self._cloud_request("/rest/v1/blendy_marketplace_listings",access_token=token,
                    query={"select":"id,creator_id,title,description,category,tags,file_path,file_name,file_extension,file_size,file_sha256,preview_path,ownership_confirmed,is_free,price_amount,price_currency,status,scan_status,moderation_note,archived,created_at,updated_at",
                           "order":"created_at.desc","limit":"200"}) or []
            except Exception as exc:self.statusChanged.emit(str(exc))
            finally:self.changed.emit()
        threading.Thread(target=work,name="BlendyMarketplaceRefresh",daemon=True).start()

    def buy_marketplace_listing(self, listing, idempotency_key):
        """Buy an approved listing; the server determines the price and moves tokens atomically."""
        if not self.cloud_configured or not self.user:
            raise CommunityError("Sign in to the shared Community before buying marketplace items.")
        listing_id=str((listing or {}).get("id") or "")
        if not re.fullmatch(r"[0-9a-fA-F-]{36}",listing_id):
            raise CommunityError("Choose a valid marketplace listing.")
        if not re.fullmatch(r"[0-9a-fA-F-]{36}",str(idempotency_key or "")):
            raise CommunityError("The purchase request could not be identified safely.")
        session=self._session(); token=(session or {}).get("access_token")
        buyer_id=str((self.user or {}).get("id") or "")
        if not token or not buyer_id:raise CommunityError("Your session expired. Sign in again.")
        payload={"p_listing":listing_id,"p_idempotency_key":str(idempotency_key)}
        def work():
            try:
                result=self._cloud_request("/rest/v1/rpc/blendy_marketplace_purchase","POST",payload,token)
                if str((self.user or {}).get("id") or "")==buyer_id:
                    self.operationFinished.emit("marketplace_purchase",result,"")
            except Exception as exc:
                if str((self.user or {}).get("id") or "")==buyer_id:
                    self.operationFinished.emit("marketplace_purchase",None,str(exc))
        threading.Thread(target=work,name="BlendyMarketplacePurchase",daemon=True).start()

    @staticmethod
    def _validate_model_file(path):
        path=Path(path); ext=path.suffix.lower().lstrip(".")
        allowed={"blend","fbx","obj","stl","gltf","glb","usd","usdz","abc","ply"}
        if ext not in allowed: raise CommunityError("Choose a supported model file: .blend, .fbx, .obj, .stl, .gltf, .glb, .usd, .usdz, .abc, or .ply.")
        if not path.is_file(): raise CommunityError("The selected model file could not be found.")
        size=path.stat().st_size
        if size<1 or size>100*1024*1024: raise CommunityError("Model files must be between 1 byte and 100 MB.")
        with path.open("rb") as stream:head=stream.read(256)
        valid=True
        if ext=="blend":
            # Blender can save plain, gzip-compressed, or zstd-compressed
            # project files. Check the decompressed Blender signature for
            # compressed files without loading the complete model into RAM.
            if head.startswith(b"BLENDER"):
                valid=True
            elif head.startswith(b"\x1f\x8b"):
                try:
                    with gzip.open(path,"rb") as stream:valid=stream.read(7)==b"BLENDER"
                except (OSError,EOFError):valid=False
            elif head.startswith(b"\x28\xb5\x2f\xfd"):
                try:
                    with path.open("rb") as source, zstandard.ZstdDecompressor().stream_reader(source) as stream:
                        valid=stream.read(7)==b"BLENDER"
                except (OSError,EOFError,zstandard.ZstdError):valid=False
            else:valid=False
        elif ext=="fbx":
            ascii_head=head.lstrip(b"\xef\xbb\xbf \t\r\n")
            valid=(head.startswith(b"Kaydara FBX Binary") or ascii_head.upper().startswith(b"; FBX")
                   or ascii_head.startswith(b"FBXHeaderExtension:"))
        elif ext=="glb":
            if head.startswith(b"glTF") and len(head)>=20:
                version=int.from_bytes(head[4:8],"little"); declared=int.from_bytes(head[8:12],"little")
                first_chunk=int.from_bytes(head[12:16],"little"); first_type=head[16:20]
                valid=(version==2 and 20<=declared<=size and first_type==b"JSON"
                       and first_chunk>0 and first_chunk<=declared-20 and first_chunk%4==0)
            else:valid=False
        elif ext=="gltf":
            try:
                if size>32*1024*1024:raise CommunityError("Text .gltf files are limited to 32 MB to keep validation memory bounded.")
                with path.open("r",encoding="utf-8-sig") as stream:doc=json.load(stream)
                valid=isinstance(doc,dict) and isinstance(doc.get("asset"),dict) and str(doc["asset"].get("version","" )).startswith("2")
            except (OSError,UnicodeError,ValueError):valid=False
        elif ext=="usd":valid=head.lstrip(b"\xef\xbb\xbf \t\r\n").startswith((b"#usda",b"PXR-USDC"))
        elif ext=="usdz":
            try:
                if zipfile.is_zipfile(path):
                    with zipfile.ZipFile(path) as archive:
                        valid=any(Path(name).suffix.lower() in (".usd",".usda",".usdc") for name in archive.namelist())
                else:valid=False
            except (OSError,zipfile.BadZipFile):valid=False
        elif ext=="abc":
            valid=head.startswith(b"Ogawa")
            if not valid:
                with path.open("rb") as stream:
                    for offset in range(0,min(size,65536),512):
                        stream.seek(offset)
                        if stream.read(8)==b"\x89HDF\r\n\x1a\n":valid=True; break
        elif ext=="ply":
            with path.open("rb") as stream:header=stream.read(65536).lstrip(b"\xef\xbb\xbf \t\r\n")
            valid=header.startswith(b"ply\n") or header.startswith(b"ply\r\n")
            valid=valid and b"format " in header and b"end_header" in header
        elif ext=="stl":
            if size>=84:
                triangle_count=int.from_bytes(head[80:84],"little",signed=False)
                # Exporters may append metadata or padding after the standard
                # triangle records. Accept those files when the declared mesh
                # still fits in the file instead of requiring an exact size.
                valid=triangle_count>0 and 84+triangle_count*50<=size
            if not valid:
                with path.open("rb") as stream:sample=stream.read(65536).lower().lstrip(b"\xef\xbb\xbf \t\r\n")
                valid=sample.startswith(b"solid") and b"facet normal" in sample and b"vertex " in sample
        elif ext=="obj":
            try:
                with path.open("r",encoding="utf-8-sig",errors="replace") as stream:
                    sample=stream.read(16*1024*1024)
                valid=bool(re.search(r"(?m)^\s*(?:v|f|l|p)(?:\s|$)",sample))
            except OSError:valid=False
        if not valid:
            raise CommunityError(f"This file's contents don't look like a valid .{ext} model. Check that the file extension is correct or export it again as .{ext}.")
        digest=hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda:stream.read(1024*1024),b""):digest.update(block)
        return path,size,digest.hexdigest()

    @staticmethod
    def _validate_preview(path):
        if not path:return None
        path=Path(path)
        if not path.is_file() or path.stat().st_size>8*1024*1024:raise CommunityError("Preview images must be smaller than 8 MB.")
        with path.open("rb") as stream:head=stream.read(16)
        ext=path.suffix.lower()
        valid=(ext==".png" and head.startswith(b"\x89PNG\r\n\x1a\n")) or (ext in (".jpg",".jpeg") and head.startswith(b"\xff\xd8\xff")) or (ext==".webp" and head.startswith(b"RIFF") and head[8:12]==b"WEBP")
        if not valid:raise CommunityError("Preview must be a valid PNG, JPEG, or WebP image.")
        reader=QImageReader(str(path)); reader.setDecideFormatFromContent(True); dimensions=reader.size()
        if not reader.canRead() or dimensions.width()<=0 or dimensions.height()<=0 or dimensions.width()*dimensions.height()>16_000_000:
            raise CommunityError("Preview image is damaged or exceeds the 16-megapixel safety limit.")
        image=reader.read()
        if image.isNull():raise CommunityError("Preview image could not be decoded safely.")
        return path

    def _storage_upload(self, object_path, local_path, content_type, progress_start, progress_span, total_bytes):
        parsed=urllib.parse.urlsplit(self._cloud_url())
        if parsed.scheme!="https":raise CommunityError("Marketplace uploads require the secure HTTPS Supabase endpoint.")
        session=self._session(); token=(session or {}).get("access_token")
        if not token:raise CommunityError("Your session expired. Sign in again.")
        target="/storage/v1/object/blendy-marketplace/"+urllib.parse.quote(object_path,safe="/")
        conn=http.client.HTTPSConnection(parsed.hostname,parsed.port or 443,timeout=90)
        sent=0
        try:
            conn.putrequest("POST",target)
            conn.putheader("Host",parsed.netloc); conn.putheader("apikey",self._cloud_key())
            conn.putheader("Authorization","Bearer "+token); conn.putheader("Content-Type",content_type)
            conn.putheader("Content-Length",str(total_bytes)); conn.putheader("x-upsert","false"); conn.putheader("Connection","close"); conn.endheaders()
            with Path(local_path).open("rb") as stream:
                while True:
                    block=stream.read(256*1024)
                    if not block:break
                    conn.send(block); sent+=len(block)
                    self.uploadProgress.emit(progress_start+int(progress_span*sent/max(1,total_bytes)))
            response=conn.getresponse(); raw=response.read(3000)
            if response.status<200 or response.status>=300:
                try:detail=json.loads(raw.decode("utf-8","replace")).get("message") or raw.decode("utf-8","replace")
                except Exception:detail=raw.decode("utf-8","replace")
                raise CommunityError(f"Storage rejected the upload ({response.status}): {detail[:500]}")
        except (OSError,http.client.HTTPException) as exc:
            raise CommunityError("The secure upload was interrupted. Check your connection and try again.") from exc
        finally:conn.close()

    def create_marketplace_listing(self, title, description, category, tags, model_path, preview_path, is_free, price_amount=None, price_currency=None):
        if not self.cloud_configured or not self.user:raise CommunityError("Sign in to the shared Community before uploading.")
        title=str(title).strip(); description=str(description).strip(); category=str(category).strip()
        if not title or len(title)>120:raise CommunityError("Enter a title from 1 to 120 characters.")
        if not description or len(description)>8000:raise CommunityError("Enter a description from 1 to 8,000 characters.")
        if not category or len(category)>80:raise CommunityError("Enter a category from 1 to 80 characters.")
        tags=[str(tag).strip()[:40] for tag in tags if str(tag).strip()][:20]
        if not is_free:
            if price_amount is None or int(price_amount)<=0 or int(price_amount)>2**63-1:raise CommunityError("Enter a positive whole-token price.")
            if price_currency not in ("SPP","BPP","IPPP","NPP","GPP"):raise CommunityError("Choose a supported currency.")
        model,size,digest=self._validate_model_file(model_path); preview=self._validate_preview(preview_path)
        uid=self.user["id"]; prefix=uid+"/"+secrets.token_hex(16); object_path=prefix+model.suffix.lower()
        preview_object=(prefix+"_preview"+preview.suffix.lower()) if preview else None
        def work():
            uploaded=[]
            try:
                self._storage_upload(object_path,model,mimetypes.guess_type(model.name)[0] or "application/octet-stream",0,90,size); uploaded.append(object_path)
                if preview:
                    self._storage_upload(preview_object,preview,mimetypes.guess_type(preview.name)[0] or "application/octet-stream",90,10,preview.stat().st_size); uploaded.append(preview_object)
                payload={"creator_id":uid,"title":title,"description":description,"category":category,"tags":tags,
                    "file_path":object_path,"file_name":model.name[:240],"file_extension":model.suffix.lower().lstrip("."),
                    "file_size":size,"file_sha256":digest,"preview_path":preview_object,"ownership_confirmed":True,
                    "is_free":bool(is_free),"price_amount":None if is_free else int(price_amount),
                    "price_currency":None if is_free else price_currency}
                session=self._session(); token=(session or {}).get("access_token")
                self._cloud_request("/rest/v1/blendy_marketplace_listings","POST",payload,token,prefer="return=minimal")
                self.statusChanged.emit("Upload complete. Your listing is private until file review and administrator approval.")
                self.refresh_marketplace()
            except Exception:
                for path in uploaded:
                    try:self._storage_delete(path)
                    except Exception:pass
                raise
        self._run_async(work)

    def _storage_delete(self, object_path):
        session=self._session(); token=(session or {}).get("access_token")
        if token:self._cloud_request("/storage/v1/object/blendy-marketplace","DELETE",{"prefixes":[object_path]},token)

    def download_marketplace_listing(self, listing, destination):
        if not self.cloud_configured or not self.user:raise CommunityError("Sign in to the shared Community to download.")
        purchased=str(listing.get("id")) in self.marketplace_purchased_ids
        if (listing.get("status")!="published" or listing.get("scan_status")!="clean"
                or (listing.get("archived") and not purchased)):
            # A buyer keeps access to a creator-archived listing, but a removed
            # or unreviewed listing is never served. Storage RLS independently
            # verifies the purchase entitlement before issuing a signed URL.
            raise CommunityError("This file is not approved for download.")
        def work():
            tmp=Path(str(destination)+".part")
            try:
                session=self._session(); token=(session or {}).get("access_token")
                signed=self._cloud_request("/storage/v1/object/sign/blendy-marketplace/"+urllib.parse.quote(listing["file_path"],safe="/"),"POST",{"expiresIn":60},token)
                url=signed.get("signedURL") or signed.get("signedUrl") or ""
                if url.startswith("/"):url=self._cloud_url().rstrip("/")+"/storage/v1"+url
                req=urllib.request.Request(url,headers={"apikey":self._cloud_key(),"Authorization":"Bearer "+token})
                with urllib.request.urlopen(req,timeout=90) as response,tmp.open("wb") as output:
                    received=0
                    digest=hashlib.sha256()
                    while True:
                        block=response.read(256*1024)
                        if not block:break
                        output.write(block); received+=len(block); digest.update(block)
                if received!=int(listing.get("file_size") or 0):raise CommunityError("The downloaded file size did not match the approved listing.")
                if not hmac.compare_digest(digest.hexdigest(),str(listing.get("file_sha256") or "")):raise CommunityError("The downloaded file hash did not match the approved listing.")
                tmp.replace(destination); self.statusChanged.emit("Download saved to "+str(destination))
            except Exception:
                try:tmp.unlink(missing_ok=True)
                except OSError:pass
                raise
        self._run_async(work)

    def download_admin_review_file(self, listing, destination):
        """Fetch a quarantined file for admin inspection; this never marks it clean."""
        if not self.cloud_configured or not self.user:raise CommunityError("Sign in to the shared Community to inspect listings.")
        if listing.get("status") not in ("pending_review","rejected"):raise CommunityError("Only quarantined files can be downloaded for review.")
        def work():
            tmp=Path(str(destination)+".part")
            try:
                session=self._session(); token=(session or {}).get("access_token")
                signed=self._cloud_request("/storage/v1/object/sign/blendy-marketplace/"+urllib.parse.quote(listing["file_path"],safe="/"),"POST",{"expiresIn":120},token)
                url=signed.get("signedURL") or signed.get("signedUrl") or ""
                if url.startswith("/"):url=self._cloud_url().rstrip("/")+"/storage/v1"+url
                req=urllib.request.Request(url,headers={"apikey":self._cloud_key(),"Authorization":"Bearer "+token})
                with urllib.request.urlopen(req,timeout=90) as response,tmp.open("wb") as output:
                    received=0; digest=hashlib.sha256()
                    while True:
                        block=response.read(256*1024)
                        if not block:break
                        output.write(block); received+=len(block); digest.update(block)
                if received!=int(listing.get("file_size") or 0) or not hmac.compare_digest(digest.hexdigest(),str(listing.get("file_sha256") or "")):
                    raise CommunityError("The downloaded file failed its recorded size or SHA-256 check.")
                tmp.replace(destination); self.statusChanged.emit("Quarantined file downloaded for inspection. It remains unavailable to users until a trusted server scanner reports clean.")
            except Exception:
                try:tmp.unlink(missing_ok=True)
                except OSError:pass
                raise
        self._run_async(work)

    def replace_marketplace_file(self, listing, model_path, preview_path, ownership_confirmed):
        if not self.cloud_configured or not self.user:raise CommunityError("Sign in to manage your listing.")
        if not ownership_confirmed:raise CommunityError("Confirm that you own or may distribute this work.")
        model,size,digest=self._validate_model_file(model_path); preview=self._validate_preview(preview_path)
        uid=self.user["id"]; prefix=uid+"/"+secrets.token_hex(16); object_path=prefix+model.suffix.lower()
        preview_object=(prefix+"_preview"+preview.suffix.lower()) if preview else None
        def work():
            uploaded=[]
            try:
                self._storage_upload(object_path,model,mimetypes.guess_type(model.name)[0] or "application/octet-stream",0,90,size); uploaded.append(object_path)
                if preview:
                    self._storage_upload(preview_object,preview,mimetypes.guess_type(preview.name)[0] or "application/octet-stream",90,10,preview.stat().st_size); uploaded.append(preview_object)
                session=self._session(); token=(session or {}).get("access_token")
                result=self._cloud_request("/rest/v1/rpc/blendy_replace_marketplace_file","POST",{
                    "p_listing":listing["id"],"p_file_path":object_path,"p_file_name":model.name[:240],
                    "p_file_extension":model.suffix.lower().lstrip("."),"p_file_size":size,"p_file_sha256":digest,
                    "p_preview_path":preview_object,"p_ownership_confirmed":True},token) or []
                old=result[0] if isinstance(result,list) and result else {}
                for path in (old.get("old_file_path"),old.get("old_preview_path")):
                    if path:
                        try:self._storage_delete(path)
                        except CommunityError:pass
                self.statusChanged.emit("Replacement uploaded. The listing is quarantined again until trusted server scanning and administrator review.")
                self.refresh_marketplace()
            except Exception:
                for path in uploaded:
                    try:self._storage_delete(path)
                    except Exception:pass
                raise
        self._run_async(work)

    def update_marketplace_listing(self, listing, title, description, category, tags, is_free, price_amount=None, price_currency=None):
        if not self.user:raise CommunityError("Sign in to manage your listing.")
        title=str(title).strip(); description=str(description).strip(); category=str(category).strip()
        if not title or len(title)>120:raise CommunityError("Enter a title from 1 to 120 characters.")
        if not description or len(description)>8000:raise CommunityError("Enter a description from 1 to 8,000 characters.")
        if not category or len(category)>80:raise CommunityError("Enter a category from 1 to 80 characters.")
        tags=[str(tag).strip()[:40] for tag in tags if str(tag).strip()][:20]
        if not is_free and (price_amount is None or int(price_amount)<=0 or price_currency not in ("SPP","BPP","IPPP","NPP","GPP")):
            raise CommunityError("Enter a valid price and currency.")
        def work():
            session=self._session(); token=(session or {}).get("access_token")
            self._cloud_request("/rest/v1/blendy_marketplace_listings","PATCH",
                {"title":title,"description":description,"category":category,"tags":tags,"is_free":bool(is_free),
                 "price_amount":None if is_free else int(price_amount),"price_currency":None if is_free else price_currency},token,
                query={"id":"eq."+str(listing["id"])},prefer="return=minimal")
            self.statusChanged.emit("Listing updated. Its approval status and file review are unchanged.")
            self.refresh_marketplace()
        self._run_async(work)

    def remove_marketplace_listing(self, listing):
        if not self.user:raise CommunityError("Sign in to manage your listing.")
        def work():
            session=self._session(); token=(session or {}).get("access_token")
            # Keep the listing record and file so token-sale receipts remain
            # auditable and buyers retain access. The database policy hides
            # archived listings from new buyers.
            self._cloud_request("/rest/v1/blendy_marketplace_listings","PATCH",{"archived":True},token,
                query={"id":"eq."+str(listing["id"])},prefer="return=minimal")
            self.statusChanged.emit("Your listing was hidden. Existing buyers keep access to their purchased file."); self.refresh_marketplace()
        self._run_async(work)

    def _run_async(self, work):
        self.busyChanged.emit(True)
        def runner():
            try:
                work()
            except Exception as exc:
                self.statusChanged.emit(str(exc))
            finally:
                self.busyChanged.emit(False)
                self.changed.emit()
        threading.Thread(target=runner, name="BlendyCommunity", daemon=True).start()

    def sign_up(self, email, password, display_name):
        email = normalize_email(email); display_name = display_name.strip()[:80]
        if not valid_email(email): raise CommunityError("Enter a valid email address.")
        if len(password) < 8: raise CommunityError("Use a password with at least 8 characters.")
        if not display_name: raise CommunityError("Enter a display name.")
        if self.cloud_configured:
            def work():
                result = self._auth_request("/signup", {"email": email, "password": password,
                                                          "data": {"display_name": display_name}}) or {}
                if result.get("access_token"):
                    self._set_cloud_session(result)
                    self.statusChanged.emit("Account created and signed in.")
                else:
                    self.statusChanged.emit("Account created. Check your email to verify it, then sign in.")
            self._run_async(work); return
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 240_000)
        uid = secrets.token_hex(16)
        try:
            with self._connect() as db:
                db.execute("INSERT INTO community_users(id,email,password_hash,salt,display_name,created_at) VALUES(?,?,?,?,?,?)",
                           (uid,email,digest.hex(),salt.hex(),display_name,datetime.now(timezone.utc).isoformat()))
        except sqlite3.IntegrityError as exc:
            raise CommunityError("An account with this email already exists. Sign in instead.") from exc
        self._state("local_user_id", uid); self.user = self._local_user(uid)
        self.statusChanged.emit("Account created. This account and its Community content are stored on this device.")
        self.changed.emit()

    def sign_in(self, email, password):
        email = normalize_email(email)
        if not valid_email(email): raise CommunityError("Enter a valid email address.")
        if not password: raise CommunityError("Enter your password.")
        if self.cloud_configured:
            def work():
                session = self._auth_request("/token?grant_type=password", {"email": email, "password": password})
                self._set_cloud_session(session)
                self.statusChanged.emit("Signed in to the shared Community.")
            self._run_async(work); return
        with self._connect() as db:
            row = db.execute("SELECT id,password_hash,salt FROM community_users WHERE email=?", (email,)).fetchone()
        if not row: raise CommunityError("No account was found for this email on this device. Create an account or configure shared sign-in.")
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(row["salt"]), 240_000).hex()
        if not hmac.compare_digest(digest, row["password_hash"]): raise CommunityError("Email or password is incorrect.")
        self._state("local_user_id", row["id"]); self.user = self._local_user(row["id"])
        self.statusChanged.emit("Signed in. Local mode is only available on this device.")
        self.changed.emit()

    def sign_out(self):
        session = self._session()
        if session and self.cloud_configured:
            def work():
                try:
                    self._cloud_request("/auth/v1/logout", "POST", {}, session.get("access_token"))
                finally:
                    self._stop_realtime()
                    self._state("cloud_session", None); self._state("local_user_id", None); self.user = None
                    self.statusChanged.emit("Signed out.")
            self._run_async(work); return
        self._state("local_user_id", None); self._state("cloud_session", None); self.user = None
        self._stop_realtime()
        self.statusChanged.emit("Signed out."); self.changed.emit()

    def _stop_realtime(self):
        self._realtime_stop.set()
        app=self._realtime_app
        self._realtime_app=None
        if app:
            try:app.close()
            except Exception:pass

    def _start_realtime(self, access_token):
        """Subscribe to Supabase Postgres changes; REST polling remains the fallback."""
        self._stop_realtime()
        self._realtime_stop=threading.Event()
        parsed=urllib.parse.urlparse(self._cloud_url())
        if parsed.scheme!="https":return
        ws_url="wss://"+parsed.netloc+"/realtime/v1/websocket?"+urllib.parse.urlencode({"apikey":self._cloud_key(),"vsn":"1.0.0"})
        def run():
            while not self._realtime_stop.is_set():
                ws=_WebSocket(ws_url); self._realtime_app=ws
                try:
                    ws.connect()
                    payload={"topic":"realtime:public:blendy_community","event":"phx_join","ref":"1","join_ref":"1","payload":{"access_token":access_token,"config":{"broadcast":{"ack":False,"self":False},"presence":{"key":""},"postgres_changes":[{"event":"INSERT","schema":"public","table":"community_messages"},{"event":"INSERT","schema":"public","table":"community_items"}]}}}
                    ws.send_json(payload); next_heartbeat=time.monotonic()+25; ref=1
                    while not self._realtime_stop.is_set():
                        message=ws.receive_text()
                        if message:
                            try:
                                data=json.loads(message)
                                if data.get("event")=="postgres_changes":self.refresh()
                            except (ValueError,TypeError):pass
                        if time.monotonic()>=next_heartbeat:
                            ref+=1; ws.send_json({"topic":"phoenix","event":"heartbeat","payload":{},"ref":str(ref)})
                            next_heartbeat=time.monotonic()+25
                except Exception:
                    if not self._realtime_stop.is_set():self.statusChanged.emit("Community live updates are reconnecting; feed refresh continues in the background.")
                finally:
                    ws.close()
                    if self._realtime_app is ws:self._realtime_app=None
                if self._realtime_stop.wait(4):break
        self._realtime_thread=threading.Thread(target=run,name="BlendyCommunityRealtime",daemon=True)
        self._realtime_thread.start()

    def start_oauth(self, provider):
        if not self.cloud_configured:
            raise CommunityError("To use Google or Apple: configure the Supabase project URL and public key in Settings → Community, run the included SQL setup, and add that provider's OAuth client credentials in Supabase Authentication → Providers.")
        if provider not in ("google", "apple"): raise CommunityError("Unsupported sign-in provider.")
        if self._oauth_server: raise CommunityError("A sign-in window is already waiting for a response.")
        self._oauth_provider = provider
        self._oauth_verifier = secrets.token_urlsafe(48)
        self._oauth_state = secrets.token_urlsafe(24)
        callback_path = "/callback/" + self._oauth_state
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self._oauth_verifier.encode()).digest()).decode().rstrip("=")
        service = self
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                args = urllib.parse.parse_qs(parsed.query)
                if parsed.path != callback_path:
                    self.send_error(404); return
                code = args.get("code", [""])[0]
                error = args.get("error_description", args.get("error", [""]))[0]
                service._oauth_result = (code, error)
                body = b"<html><body style='font:16px sans-serif;background:#111;color:#eee;padding:32px'><h2>Blendy sign-in</h2><p>You can close this tab and return to Blendy.</p></body></html>"
                self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            def log_message(self, *_): pass
        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        server.timeout = 1
        self._oauth_server = server
        port = server.server_address[1]
        redirect = f"http://127.0.0.1:{port}{callback_path}"
        self._oauth_result = None
        query = urllib.parse.urlencode({"provider": provider, "redirect_to": redirect,
            "code_challenge": challenge, "code_challenge_method": "s256"})
        url = self._cloud_url() + "/auth/v1/authorize?" + query
        self.statusChanged.emit(f"Complete {provider.title()} sign-in in your browser…")
        def listen():
            deadline = time.monotonic() + 180
            try:
                while time.monotonic() < deadline and self._oauth_result is None:
                    server.handle_request()
                result = self._oauth_result
                if not result:
                    raise CommunityError("Sign-in timed out or was cancelled.")
                code, provider_error = result
                if provider_error: raise CommunityError(provider_error)
                if not code: raise CommunityError("The provider returned no sign-in code. Try again.")
                session = self._auth_request("/token?grant_type=pkce", {"auth_code": code, "code_verifier": self._oauth_verifier})
                self._set_cloud_session(session)
                self.oauthFinished.emit(True, f"Signed in with {provider.title()}.")
            except Exception as exc:
                self.oauthFinished.emit(False, str(exc))
            finally:
                try: server.server_close()
                except Exception: pass
                self._oauth_server = None
                self.changed.emit()
        self._oauth_thread = threading.Thread(target=listen, name="BlendyOAuth", daemon=True); self._oauth_thread.start()
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        if not QDesktopServices.openUrl(QUrl(url)):
            server.server_close(); self._oauth_server = None
            raise CommunityError("Could not open your browser for sign-in.")

    def _local_rows(self, table):
        with self._connect() as db:
            rows = db.execute(f"SELECT * FROM {table} ORDER BY created_at ASC LIMIT 300").fetchall()
        return [dict(r) for r in rows]

    def refresh(self):
        if self.cloud_configured and self.user:
            if not self._cloud_lock.acquire(blocking=False):return
            session = self._session()
            if not session:
                self._cloud_lock.release(); return
            token = session.get("access_token")
            def work():
                try:
                    self.messages = self._cloud_request("/rest/v1/community_messages", access_token=token,
                        query={"select":"id,body,display_name,email,title,badge_type,created_at","order":"created_at.asc","limit":"300"}) or []
                    self.items = self._cloud_request("/rest/v1/community_items", access_token=token,
                        query={"select":"id,item_title,body,display_name,email,title,badge_type,created_at","order":"created_at.desc","limit":"200"}) or []
                    self.changed.emit()
                except CommunityError as exc:
                    detail=str(exc).lower()
                    if "schema cache" in detail and "community_" in detail:
                        self.setup_required = True
                    self.statusChanged.emit(str(exc))
                finally:self._cloud_lock.release()
            threading.Thread(target=work, name="BlendyCommunityRefresh", daemon=True).start()
        else:
            self.messages = self._local_rows("community_messages")
            self.items = list(reversed(self._local_rows("community_items")))
            self.changed.emit()

    def send_message(self, body):
        if not self.user: raise CommunityError("Sign in to send a message.")
        body = body.strip()
        if not body: raise CommunityError("Write a message first.")
        if len(body) > MAX_MESSAGE: raise CommunityError(f"Messages can be up to {MAX_MESSAGE} characters.")
        if self.cloud_configured:
            session = self._session(); token = (session or {}).get("access_token")
            if not token: raise CommunityError("Your session expired. Sign in again.")
            self._run_async(lambda: (self._cloud_request("/rest/v1/community_messages", "POST", {"body": body}, token, prefer="return=minimal"), self.refresh()))
            return
        row = {"id": secrets.token_hex(16), "body": body, "user_id": self.user["id"],
               "display_name": self.user["display_name"], "email": self.user["email"],
               "title": "Member", "created_at": datetime.now(timezone.utc).isoformat()}
        with self._connect() as db:
            db.execute("INSERT INTO community_messages VALUES(:id,:body,:user_id,:display_name,:email,:title,:created_at)", row)
        self.messages.append(row); self.changed.emit()

    def add_item(self, title, body):
        if not self.user: raise CommunityError("Sign in to add an item.")
        title = title.strip(); body = body.strip()
        if not title: raise CommunityError("Enter a title.")
        if len(title) > MAX_ITEM_TITLE: raise CommunityError(f"Titles can be up to {MAX_ITEM_TITLE} characters.")
        if not body: raise CommunityError("Enter a description.")
        if len(body) > MAX_ITEM_BODY: raise CommunityError(f"Descriptions can be up to {MAX_ITEM_BODY} characters.")
        if self.cloud_configured:
            session=self._session(); token=(session or {}).get("access_token")
            if not token: raise CommunityError("Your session expired. Sign in again.")
            self._run_async(lambda: (self._cloud_request("/rest/v1/community_items", "POST", {"item_title":title,"body":body}, token, prefer="return=minimal"), self.refresh()))
            return
        row={"id":secrets.token_hex(16),"item_title":title,"body":body,"user_id":self.user["id"],
             "display_name":self.user["display_name"],"email":self.user["email"],"title":"Member",
             "created_at":datetime.now(timezone.utc).isoformat()}
        with self._connect() as db:
            db.execute("INSERT INTO community_items VALUES(:id,:item_title,:body,:user_id,:display_name,:email,:title,:created_at)",row)
        self.items.insert(0,row); self.changed.emit()
