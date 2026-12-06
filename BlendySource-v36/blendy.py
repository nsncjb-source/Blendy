"""Blendy — a customizable Windows launcher for Blender."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import uuid
import threading
import secrets
import socket
import http.server
import socketserver
import time
import shlex
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PySide6.QtCore import Qt, QSize, QTimer, QPointF, QRectF, Signal, QUrl, QFileInfo
from PySide6.QtGui import (QColor, QCursor, QDesktopServices, QFont, QImage, QImageReader, QMovie,
    QPainter, QPainterPath, QPen, QPixmap, QIcon, QKeySequence, QShortcut, QTextDocument)
from PySide6.QtWidgets import (QApplication, QCheckBox, QColorDialog, QComboBox, QFileDialog,
    QFormLayout, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMainWindow, QMessageBox, QPushButton, QSlider, QSpinBox, QStackedWidget, QDialog,
    QVBoxLayout, QWidget, QTextEdit, QSplashScreen, QTabWidget, QGraphicsOpacityEffect, QScrollArea, QSizePolicy, QProgressBar, QInputDialog, QMenu, QFileIconProvider)
from blendy_mcp import BlendyMCPServer
from blendy_ai import (DEFAULT_ENDPOINT, DEFAULT_MODEL, DEFAULT_TIMEOUT_SECONDS, AI_LOG_PATH, API_PROVIDERS, API_PROVIDER_DEFAULTS,
    API_FORMAT_OPENAI, infer_provider_id, protect_secret, reveal_secret, usage_for_today, MESSAGE_LIMIT, BUILD_LIMIT,
    SCENE_LIMIT, MASTER_PROMPTS, validate_api_key)
from blendy_community import CommunityService, CommunityError
from blendy_images import image_data_url_to_bytes, image_file_to_data_url
from blendy_downloader import BlenderInstallWorker, BlenderReleaseCheckWorker, NewsFeedWorker

APP_NAME = "Blendy"
ROOT = Path(os.environ.get("APPDATA", Path.home())) / "Blendy"
ASSETS = ROOT / "assets"
DB_PATH = ROOT / "blendy.sqlite3"
ROOT.mkdir(parents=True, exist_ok=True)
ASSETS.mkdir(parents=True, exist_ok=True)


def badge_asset_path(kind):
    if kind not in {"verified", "admin"}:
        return None
    bundle_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    path = bundle_root / f"blendy_badge_{kind}.png"
    return path if path.is_file() else None


def user_badge_type(user):
    if not user:
        return "none"
    badge = str(user.get("badge_type") or "none").lower()
    if badge in {"verified", "admin"}:
        return badge
    return "admin" if user.get("title") == "Owner" else "none"

DEFAULTS = {
    "theme": "Dark", "accent": "#8A5CFF", "background": "", "window_title": "Blendy",
    "username": "Blender Artist", "bio": "Creating something wonderful.", "avatar": "",
    "banner": "", "profile_color": "#8A5CFF", "sidebar_style": "Default", "sidebar_color": "",
    "blender_path": "", "blender_theme": "", "palette": "[]", "cursor": "", "avatar_zoom": "100",
    "blender_version": "", "blender_auto_update": "False", "news_url": "",
    "launch_args": "", "mcp_enabled": "False", "mcp_permissions": "{}",
    "ai_provider": "", "ai_provider_configs": "{}", "ai_api_format": API_FORMAT_OPENAI,
    "ai_api_endpoint": DEFAULT_ENDPOINT, "ai_model": DEFAULT_MODEL, "ai_api_key_enc": "",
    "ai_master_prompt": "", "ai_timeout_seconds": str(DEFAULT_TIMEOUT_SECONDS),
    "blendy_ai_usage": "{}",
    "community_supabase_url": "https://uaarkqbbapzvexubryhc.supabase.co",
    # Supabase publishable key (designed for desktop/client applications).
    "community_supabase_key": "sb_publishable_hk1bHpjCbhvA4NdJyglA4Q_4WnoCNKP",
}


class Store:
    def __init__(self):
        self.db = sqlite3.connect(DB_PATH)
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS palettes (name TEXT PRIMARY KEY, colors TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS profiles (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, created_at TEXT DEFAULT CURRENT_TIMESTAMP)")
        self.db.execute("CREATE TABLE IF NOT EXISTS profile_settings (profile_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(profile_id,key), FOREIGN KEY(profile_id) REFERENCES profiles(id) ON DELETE CASCADE)")
        self.db.execute("CREATE TABLE IF NOT EXISTS profile_palettes (profile_id TEXT NOT NULL, name TEXT NOT NULL, colors TEXT NOT NULL, PRIMARY KEY(profile_id,name), FOREIGN KEY(profile_id) REFERENCES profiles(id) ON DELETE CASCADE)")
        self.db.execute("CREATE TABLE IF NOT EXISTS app_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.db.execute("PRAGMA foreign_keys=ON")
        if not self.db.execute("SELECT 1 FROM profiles LIMIT 1").fetchone():
            self.db.execute("INSERT INTO profiles(id,name) VALUES('main','Blender Artist')")
        legacy = self.db.execute("SELECT key,value FROM settings").fetchall()
        self.db.executemany("INSERT OR IGNORE INTO profile_settings(profile_id,key,value) VALUES('main',?,?)", [(r[0], r[1]) for r in legacy])
        old_palettes = self.db.execute("SELECT name,colors FROM palettes").fetchall()
        self.db.executemany("INSERT OR IGNORE INTO profile_palettes(profile_id,name,colors) VALUES('main',?,?)", [(r[0], r[1]) for r in old_palettes])
        legacy_name=self.db.execute("SELECT value FROM profile_settings WHERE profile_id='main' AND key='username'").fetchone()
        if legacy_name and legacy_name[0].strip():self.db.execute("UPDATE profiles SET name=? WHERE id='main' AND name='Blender Artist'",(legacy_name[0].strip()[:40],))
        active = self.db.execute("SELECT value FROM app_meta WHERE key='active_profile'").fetchone()
        self.active_profile_id = active[0] if active and self.db.execute("SELECT 1 FROM profiles WHERE id=?", (active[0],)).fetchone() else 'main'
        self.db.execute("INSERT OR REPLACE INTO app_meta(key,value) VALUES('active_profile',?)", (self.active_profile_id,))
        self.db.commit()

    def get(self, key):
        # Community OAuth/realtime workers call this getter from background
        # threads. Open a short-lived connection per read instead of sharing
        # the UI thread's SQLite connection across threads.
        with sqlite3.connect(DB_PATH, timeout=10) as db:
            row = db.execute("SELECT value FROM profile_settings WHERE profile_id=? AND key=?", (self.active_profile_id,key)).fetchone()
        # Existing installations may have an old empty value saved before the
        # Community connection was wired in. Fall back to the bundled public key.
        if key in ("community_supabase_url", "community_supabase_key") and not row:
            return DEFAULTS[key]
        return row[0] if row else DEFAULTS.get(key, "")

    def set(self, key, value):
        self.db.execute("INSERT INTO profile_settings(profile_id,key,value) VALUES(?,?,?) ON CONFLICT(profile_id,key) DO UPDATE SET value=excluded.value", (self.active_profile_id,key, str(value)))
        self.db.commit()

    def set_many(self, values):
        self.db.executemany("INSERT INTO profile_settings(profile_id,key,value) VALUES(?,?,?) ON CONFLICT(profile_id,key) DO UPDATE SET value=excluded.value",[(self.active_profile_id,key,str(value)) for key,value in values.items()])
        self.db.commit()

    def profiles(self):
        return self.db.execute("SELECT id,name FROM profiles ORDER BY created_at,id").fetchall()

    def active_profile_name(self):
        row=self.db.execute("SELECT name FROM profiles WHERE id=?",(self.active_profile_id,)).fetchone()
        return row[0] if row else "Blender Artist"

    def rename_active_profile(self,name):
        self.db.execute("UPDATE profiles SET name=? WHERE id=?",(name.strip()[:40],self.active_profile_id)); self.db.commit()

    def create_profile(self,name):
        name=name.strip()[:40]
        if not name: raise ValueError("Enter a profile name.")
        pid=uuid.uuid4().hex
        self.db.execute("INSERT INTO profiles(id,name) VALUES(?,?)",(pid,name))
        self.db.execute("INSERT INTO profile_settings(profile_id,key,value) SELECT ?,key,value FROM profile_settings WHERE profile_id=?",(pid,self.active_profile_id))
        self.db.execute("UPDATE profile_settings SET value=? WHERE profile_id=? AND key='username'",(name,pid))
        self.db.commit(); return pid

    def set_active_profile(self,pid):
        if not self.db.execute("SELECT 1 FROM profiles WHERE id=?",(pid,)).fetchone(): return False
        self.active_profile_id=pid; self.db.execute("INSERT OR REPLACE INTO app_meta(key,value) VALUES('active_profile',?)",(pid,)); self.db.commit(); return True

    def delete_profile(self,pid):
        if pid=="main" or pid==self.active_profile_id: return False
        self.db.execute("DELETE FROM profiles WHERE id=?",(pid,)); self.db.commit(); return True

    def save_palette(self, name, colors):
        self.db.execute("INSERT OR REPLACE INTO profile_palettes VALUES(?,?,?)", (self.active_profile_id,name, json.dumps(colors)))
        self.db.commit()

    def palettes(self):
        return self.db.execute("SELECT name,colors FROM profile_palettes WHERE profile_id=? ORDER BY name",(self.active_profile_id,)).fetchall()


def valid_image(path: str) -> bool:
    if not path:
        return False
    reader = QImageReader(path)
    reader.setDecideFormatFromContent(True)
    if not reader.canRead():
        return False
    size = reader.size()
    return size.isValid() and size.width() <= 12000 and size.height() <= 12000 and size.width() * size.height() <= 60_000_000

def blender_executable(path):
    """Return Blender's main executable, upgrading a launcher path to its sibling when possible."""
    if not path:return None
    candidate=Path(str(path).strip().strip('"'))
    if candidate.name.lower()!="blender.exe":
        sibling=candidate.with_name("blender.exe")
        if sibling.is_file():candidate=sibling
    return candidate if candidate.is_file() and candidate.name.lower()=="blender.exe" else None


def load_cursor_image(path: str):
    """Decode PNG, bitmap, and Windows CUR files, returning image and hotspot."""
    suffix = Path(path).suffix.lower()
    if suffix != ".cur":
        image = QImage(path)
        return (image, QPointF(image.width() / 2, image.height() / 2)) if not image.isNull() else (QImage(), QPointF())
    try:
        return decode_cursor_data(Path(path).read_bytes())
    except (OSError, ValueError, struct.error) as exc:
        raise ValueError(f"This .cur file could not be decoded: {exc}") from exc


def decode_cursor_data(data: bytes):
    """Decode a CUR resource, including the hotspot from an ANI frame."""
    reserved, kind, count = struct.unpack_from("<HHH", data, 0)
    if reserved != 0 or kind != 2 or count < 1 or count > 64 or len(data) < 6 + 16 * count:
        raise ValueError("Not a valid Windows cursor resource")
    entries = [struct.unpack_from("<BBBBHHII", data, 6 + 16 * i) for i in range(count)]
    entry = max(entries, key=lambda e: (e[0] or 256) * (e[1] or 256))
    width, height, _, _, hot_x, hot_y, byte_count, offset = entry
    width, height = width or 256, height or 256
    payload = data[offset:offset + byte_count]
    if not payload or offset + byte_count > len(data):
        raise ValueError("Cursor image data is incomplete")
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        image = QImage.fromData(payload, "PNG")
    else:
        header_size = struct.unpack_from("<I", payload, 0)[0]
        if header_size < 40 or len(payload) < header_size:
            raise ValueError("Unsupported cursor bitmap")
        dib = bytearray(payload[:header_size])
        dib_height = struct.unpack_from("<i", dib, 8)[0]
        struct.pack_into("<i", dib, 8, height if dib_height >= 0 else -height)
        bits = struct.unpack_from("<H", dib, 14)[0]
        compression = struct.unpack_from("<I", dib, 16)[0]
        colors = struct.unpack_from("<I", dib, 32)[0]
        palette = (colors or (1 << bits if bits <= 8 else 0)) * 4
        masks = 12 if compression == 3 and header_size == 40 else 0
        pixel_offset = 14 + header_size + masks + palette
        row_bytes = ((width * bits + 31) // 32) * 4
        xor_size = row_bytes * height
        if header_size >= 24:
            struct.pack_into("<I", dib, 20, xor_size)
        bmp = bytes(dib) + payload[header_size:]
        bmp = struct.pack("<2sIHHI", b"BM", 14 + len(bmp), 0, 0, pixel_offset) + bmp
        image = QImage.fromData(bmp, "BMP")
    if image.isNull():
        raise ValueError("Windows cursor image could not be decoded")
    return image, QPointF(min(hot_x, image.width() - 1), min(hot_y, image.height() - 1))


def load_ani_frames(path: str):
    """Read bounded RIFF/ACON ANI files into image, hotspot, duration tuples."""
    data=Path(path).read_bytes()
    if len(data)<12 or len(data)>16_000_000 or data[:4]!=b"RIFF" or data[8:12]!=b"ACON":
        raise ValueError("Not a supported Windows animated cursor (.ani) file")
    riff_end=8+struct.unpack_from("<I",data,4)[0]
    if riff_end>len(data) or riff_end<12:raise ValueError("ANI file has an invalid RIFF size")
    chunks=[]
    def walk(start,end,parent=None):
        offset=start
        while offset+8<=end:
            tag=data[offset:offset+4]; size=struct.unpack_from("<I",data,offset+4)[0]; body=offset+8; stop=body+size
            if stop>end:raise ValueError("ANI chunk exceeds the file boundary")
            payload=data[body:stop]
            if tag==b"LIST":
                if size<4:raise ValueError("Invalid ANI list chunk")
                list_type=payload[:4]
                if list_type==b"fram":walk(body+4,stop,"fram")
            else:chunks.append((tag,payload,parent))
            offset=stop+(size&1)
        if offset!=end:raise ValueError("ANI chunk padding is malformed")
    walk(12,riff_end)
    headers=[payload for tag,payload,_ in chunks if tag==b"anih"]
    if not headers or len(headers[0])<36:raise ValueError("ANI header is missing or incomplete")
    cb_size,n_frames,n_steps,cx,cy,bits,planes,default_rate,flags=struct.unpack_from("<9I",headers[0])
    if cb_size<36 or not 1<=n_frames<=128 or not 1<=n_steps<=512:raise ValueError("ANI frame counts are outside supported limits")
    icons=[payload for tag,payload,parent in chunks if tag==b"icon" and parent=="fram"]
    if len(icons)<n_frames:raise ValueError("ANI file is missing cursor frames")
    rates=[]; sequences=[]
    for tag,payload,_ in chunks:
        if tag==b"rate" and len(payload)%4==0:rates=list(struct.unpack("<"+"I"*(len(payload)//4),payload))
        elif tag==b"seq " and len(payload)%4==0:sequences=list(struct.unpack("<"+"I"*(len(payload)//4),payload))
    order=sequences[:n_steps] if sequences else list(range(n_steps))
    ticks=rates[:n_steps] if rates else [default_rate or 6]*n_steps
    result=[]
    for i,index in enumerate(order):
        if index>=n_frames:raise ValueError("ANI sequence refers to a missing frame")
        image,hotspot=decode_cursor_data(icons[index])
        delay=max(16,min(3000,round((ticks[i] if i<len(ticks) else default_rate or 6)*1000/60)))
        result.append((image,hotspot,delay))
    return result


def reserve_local_port():
    with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1",0)); return sock.getsockname()[1]


class ColorWheel(QWidget):
    colorChanged = Signal(QColor)
    def __init__(self, initial="#8A5CFF"):
        super().__init__(); self.setMinimumSize(230, 230); self.color = QColor(initial)
        self.hue, self.sat, self.val, _ = self.color.getHsvF(); self.dragging = False
    def sizeHint(self): return QSize(260, 260)
    def paintEvent(self, _):
        p=QPainter(self); p.setRenderHint(QPainter.RenderHint.Antialiasing); side=min(self.width(),self.height()); cx=self.width()/2; cy=self.height()/2; r=side*.43
        # Saturated circular spectrum; the center is an unobstructed live-color preview.
        for i in range(360):
            c=QColor.fromHsv(i,255,255); p.setPen(QPen(c, max(2.0, side*.025))); p.drawArc(int(cx-r),int(cy-r),int(2*r),int(2*r),i*16,16)
        inner=r*.72; p.setPen(Qt.PenStyle.NoPen); p.setBrush(QColor.fromHsvF(self.hue,self.sat,self.val)); p.drawEllipse(QPointF(cx,cy),inner,inner)
        p.setBrush(Qt.BrushStyle.NoBrush); p.setPen(QPen(QColor("#ffffff"),2)); angle=self.hue*6.2831853
        p.drawEllipse(QPointF(cx+math_cos(angle)*r,cy+math_sin(angle)*r),6,6)
    def mousePressEvent(self,e): self.dragging=True; self._pick(e.position())
    def mouseMoveEvent(self,e):
        if self.dragging: self._pick(e.position())
    def mouseReleaseEvent(self,_): self.dragging=False
    def _pick(self,pos):
        import math
        dx=pos.x()-self.width()/2; dy=pos.y()-self.height()/2; rad=(dx*dx+dy*dy)**.5; maxr=min(self.width(),self.height())*.43
        if rad > maxr*.70:
            self.hue=(math.atan2(dy,dx)/(2*math.pi))%1; self.sat=1.0
        else:
            self.sat=max(0,min(1,rad/(maxr*.70)))
        self._emit()
    def _emit(self):
        self.color=QColor.fromHsvF(max(0,self.hue),max(0,self.sat),max(0,self.val)); self.update(); self.colorChanged.emit(self.color)
    def setBrightness(self,v): self.val=v/100; self._emit()
    def setColor(self,c): self.hue,self.sat,self.val,_=c.getHsvF(); self._emit()


class CircularPreview(QLabel):
    """Circular avatar crop with centered, user-adjustable zoom."""
    def __init__(self, zoom=100, parent=None):
        super().__init__(parent); self.zoom=max(100,min(300,int(zoom))); self.source=""; self.movie=None
        self.setFixedSize(116,116); self.setAlignment(Qt.AlignmentFlag.AlignCenter); self.setText("Profile\npicture")
        self.setStyleSheet("background:#17171f;border:2px solid #8A5CFF;border-radius:58px;color:#aaa;font-size:11px")
    def sizeHint(self): return QSize(116,116)
    def setZoom(self,value): self.zoom=max(100,min(300,int(value))); self.update()
    def setSource(self,path):
        self.source=path
        if self.movie: self.movie.stop(); self.movie=None
        if path and Path(path).suffix.lower()==".gif":
            self.movie=QMovie(path); self.movie.frameChanged.connect(self.update); self.movie.start()
        self.update()
    def paintEvent(self,event):
        p=QPainter(self); p.setRenderHint(QPainter.RenderHint.Antialiasing); p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        rect=self.rect().adjusted(2,2,-2,-2); path=QPainterPath(); path.addEllipse(QRectF(rect)); p.setClipPath(path)
        pix=self.movie.currentPixmap() if self.movie else (QPixmap(self.source) if self.source else QPixmap())
        if not pix.isNull():
            side=max(rect.width(),rect.height())*self.zoom/100; scaled=pix.scaled(int(side),int(side),Qt.AspectRatioMode.KeepAspectRatioByExpanding,Qt.TransformationMode.SmoothTransformation)
            x=(self.width()-scaled.width())/2; y=(self.height()-scaled.height())/2; p.drawPixmap(QPointF(x,y),scaled)
        else:
            p.fillPath(path,QColor("#17171f")); p.setPen(QColor("#b7b4c2")); p.drawText(rect,Qt.AlignmentFlag.AlignCenter,"Profile\npicture")
        p.setClipping(False); p.setBrush(Qt.BrushStyle.NoBrush); p.setPen(QPen(QColor("#8A5CFF"),3)); p.drawEllipse(rect)


class BannerPreview(QLabel):
    """Banner image preview cropped to fill its area without changing aspect ratio."""
    def __init__(self,parent=None):
        super().__init__("Choose a banner to personalize your profile",parent)
        self.setObjectName("bannerPreview"); self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._banner_pixmap=QPixmap(); self._banner_movie=None
    def setBanner(self,path):
        if self._banner_movie:
            self._banner_movie.stop(); self._banner_movie=None
        self._banner_pixmap=QPixmap()
        if path and Path(path).suffix.lower()==".gif":
            self._banner_movie=QMovie(path); self._banner_movie.frameChanged.connect(self.update); self._banner_movie.start()
        elif path:
            self._banner_pixmap=QPixmap(path)
        self.setText("Choose a banner to personalize your profile" if not path else "")
        self.update()
    def paintEvent(self,event):
        super().paintEvent(event)
        pix=self._banner_movie.currentPixmap() if self._banner_movie else self._banner_pixmap
        if pix.isNull():return
        bounds=QRectF(self.rect()).adjusted(1,1,-1,-1)
        scale=max(bounds.width()/pix.width(),bounds.height()/pix.height())
        width=pix.width()*scale; height=pix.height()*scale
        target=QRectF(bounds.center().x()-width/2,bounds.center().y()-height/2,width,height)
        painter=QPainter(self); painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.setClipRect(bounds); painter.drawPixmap(target,pix,QRectF(pix.rect()))


class ProfileShowcase(QFrame):
    """Banner and avatar composition, with the circular avatar overlapping its edge."""
    def __init__(self, zoom=100, parent=None):
        super().__init__(parent); self.setObjectName("profileShowcase"); self.setMinimumHeight(222)
        self.banner=BannerPreview(self)
        self.avatar=CircularPreview(zoom,self); self.name=QLabel("Blender Artist",self); self.name.setObjectName("cardTitle")
        self.bio=QLabel("Creating something wonderful.",self); self.bio.setObjectName("muted")
    def resizeEvent(self,event):
        super().resizeEvent(event); width=self.width(); banner_h=132
        self.banner.setGeometry(0,0,width,banner_h); self.avatar.move(24,banner_h-58)
        self.name.setGeometry(156,banner_h+8,max(0,width-172),28); self.bio.setGeometry(156,banner_h+38,max(0,width-172),24)

def math_cos(v):
    import math
    return math.cos(v)
def math_sin(v):
    import math
    return math.sin(v)


class BlendyWindow(QMainWindow):
    mcpApprovalRequested = Signal(str, object, object)
    def __init__(self):
        super().__init__(); self.store=Store(); self.mcp_manager=None; self.blender_process=None; self._ai_provider_drafts={}; self._ai_loaded_provider=""; self._ai_active_key_enc=""; self._ai_key_pending_save=False; self._community_last_prefetch=0.0; self.setMinimumSize(960,640); self.resize(1280,800)
        self.ai_autosave_timer=QTimer(self); self.ai_autosave_timer.setSingleShot(True); self.ai_autosave_timer.setInterval(700); self.ai_autosave_timer.timeout.connect(self._autosave_ai_settings)
        self.community=CommunityService(DB_PATH, self.store.get, self.store.set)
        self.community.changed.connect(self._refresh_community_ui)
        self.community.statusChanged.connect(self._community_status)
        self.community.oauthFinished.connect(self._oauth_finished)
        self.community.operationFinished.connect(self._community_operation_finished)
        self.community.uploadProgress.connect(self._marketplace_upload_progress)
        self.community.busyChanged.connect(self._community_busy)
        self.mcpApprovalRequested.connect(self._show_mcp_approval)
        self.mcp_status_timer=QTimer(self); self.mcp_status_timer.setInterval(1200); self.mcp_status_timer.timeout.connect(self._refresh_mcp_status)
        self.mcp_status_timer.start()
        saved_title=self.store.get("window_title"); self.setWindowTitle("Blendy - Blender Launcher" if not saved_title or saved_title.strip().casefold()=="blendy" else saved_title); self.setWindowIcon(QApplication.windowIcon())
        self.download_worker=None; self.release_check_worker=None; self.news_worker=None; self._download_auto=False
        self.setObjectName("window"); self.pages={}; self._build(); self.apply_theme(); self._show_page("Library")
        self.profile_pulse_timer=QTimer(self); self.profile_pulse_timer.setInterval(520); self.profile_pulse_on=False; self.profile_pulse_timer.timeout.connect(self._pulse_profile)
        self._update_profile_effect()
        self._apply_background()
        self.cursor_frames=[]; self.cursor_index=0; self.cursor_timer=QTimer(self); self.cursor_timer.setSingleShot(True); self.cursor_timer.timeout.connect(self._advance_cursor); self._restore_cursor()
        self.community_timer=QTimer(self); self.community_timer.setInterval(2500); self.community_timer.timeout.connect(self._refresh_community_data); self.community_timer.start()
        self.admin_shortcut=QShortcut(QKeySequence("F2"),self); self.admin_shortcut.activated.connect(self._open_admin_access)
        self.admin_shortcut_legacy=QShortcut(QKeySequence("F7"),self); self.admin_shortcut_legacy.activated.connect(self._open_admin_access)
        QTimer.singleShot(100,self._preload_workspace_data)
        QTimer.singleShot(1400,self._maybe_auto_update)

    def _build(self):
        shell=QWidget(); self.setCentralWidget(shell); self.shell=shell
        self.background_label=QLabel(shell); self.background_label.setScaledContents(True); self.background_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents); self.background_effect=QGraphicsOpacityEffect(self.background_label); self.background_effect.setOpacity(.18); self.background_label.setGraphicsEffect(self.background_effect); self.background_label.lower()
        outer=QVBoxLayout(shell); outer.setContentsMargins(8,8,8,8); outer.setSpacing(0)
        body=QHBoxLayout(); body.setContentsMargins(0,0,0,0); body.setSpacing(0); outer.addLayout(body,1)
        self.sidebar=QFrame(); self.sidebar.setObjectName("sidebar"); self.sidebar.setFixedWidth(216); sv=QVBoxLayout(self.sidebar); sv.setContentsMargins(12,14,12,12); sv.setSpacing(4)
        logo_row=QHBoxLayout(); logo_row.setContentsMargins(5,2,3,12); logo_row.setSpacing(10)
        logo=QLabel(); logo.setObjectName("sidebarLogo"); logo.setFixedSize(44,44); app_icon=QApplication.windowIcon()
        if not app_icon.isNull():logo.setPixmap(app_icon.pixmap(40,40))
        logo_row.addWidget(logo); brand_stack=QVBoxLayout(); brand_stack.setSpacing(1); logo_name=QLabel("Blendy"); logo_name.setObjectName("sidebarBrand"); brand_stack.addWidget(logo_name); brand_caption=QLabel("BLENDER LAUNCHER"); brand_caption.setObjectName("sidebarCaption"); brand_stack.addWidget(brand_caption); logo_row.addLayout(brand_stack,1); sv.addLayout(logo_row)
        separator_top=QFrame(); separator_top.setObjectName("sidebarSeparator"); separator_top.setFixedHeight(1); sv.addWidget(separator_top)
        self.sidebar_nav_buttons={}
        for heading,navigation in [("WORKSPACE",[("▦","Library","Library"),("◈","Blender","Blender")]),("BLENDY",[("◉","Profiles","Profiles"),("✧","Customization","Customization"),("◎","Community","Community")]),("DISCOVER",[("◇","Market","Market"),("◷","News","News")]),("SYSTEM",[("⚙","Settings","Settings"),("ⓘ","About","About")])]:
            section=QLabel(heading); section.setObjectName("sidebarSection"); sv.addWidget(section)
            for icon,label,route in navigation:
                button=QPushButton(f"{icon}    {label}"); button.setObjectName("sidebarNav"); button.setCheckable(True); button.setMinimumHeight(38); button.setCursor(Qt.CursorShape.PointingHandCursor); button.clicked.connect(lambda _checked=False,target=route:self._show_page(target)); self.sidebar_nav_buttons[route]=button; sv.addWidget(button)
        sv.addStretch(1)
        separator=QFrame(); separator.setObjectName("sidebarSeparator"); separator.setFixedHeight(1); sv.addWidget(separator)
        self.account_button=self._button("⚙   Account & profiles     ⌄",self._show_account_menu); self.account_button.setObjectName("accountButton"); self.account_button.setMinimumHeight(38); sv.addWidget(self.account_button)
        self.profile_short=QLabel(f"◉   {self.store.get('username')}\n      Creative profile"); self.profile_short.setObjectName("profileCard"); self.profile_short.setWordWrap(True); self.profile_short.setMinimumHeight(54); sv.addWidget(self.profile_short)
        body.addWidget(self.sidebar)
        self.right_content=QFrame(); self.right_content.setObjectName("rightContent"); right=QVBoxLayout(self.right_content); right.setContentsMargins(0,0,0,0); right.setSpacing(0)
        self.workspace_toolbar=QFrame(); self.workspace_toolbar.setObjectName("workspaceToolbar"); self.workspace_toolbar.setFixedHeight(44); top=QHBoxLayout(self.workspace_toolbar); top.setContentsMargins(14,3,15,3); top.setSpacing(4)
        self.primary_nav_buttons={}
        for label,route in [("Library","Library"),("Market","Market"),("News","News"),("Settings","Settings")]:
            button=QPushButton(label); button.setObjectName("primaryTab"); button.setCheckable(True); button.clicked.connect(lambda _checked=False,target=route:self._show_page(target)); self.primary_nav_buttons[route]=button; top.addWidget(button)
        top.addStretch(1)
        self.search_input=QLineEdit(); self.search_input.setObjectName("globalSearch"); self.search_input.setPlaceholderText("⌕  Search"); self.search_input.setClearButtonEnabled(True); self.search_input.setFixedWidth(210); self.search_input.textChanged.connect(self._search_versions); top.addWidget(self.search_input)
        right.addWidget(self.workspace_toolbar); self.stack=QStackedWidget(); right.addWidget(self.stack,1)
        self.launch_footer=QFrame(); self.launch_footer.setObjectName("launchFooter"); self.launch_footer.setFixedHeight(72); footer=QHBoxLayout(self.launch_footer); footer.setContentsMargins(16,8,16,8); footer.setSpacing(11)
        profile_mark=QLabel("◉"); profile_mark.setObjectName("footerAvatar"); profile_mark.setFixedSize(34,34); profile_mark.setAlignment(Qt.AlignmentFlag.AlignCenter); footer.addWidget(profile_mark)
        footer_profile=QVBoxLayout(); footer_profile.setSpacing(1); self.footer_profile_name=QLabel(self.store.active_profile_name()); self.footer_profile_name.setObjectName("footerProfileName"); footer_profile.addWidget(self.footer_profile_name); footer_hint=QLabel("Active profile"); footer_hint.setObjectName("footerProfileHint"); footer_profile.addWidget(footer_hint); footer.addLayout(footer_profile)
        divider=QFrame(); divider.setObjectName("footerDivider"); divider.setFixedSize(1,38); footer.addWidget(divider)
        version_box=QVBoxLayout(); version_box.setSpacing(1); version_box.addWidget(QLabel("BLENDER VERSION")); self.footer_version_combo=QComboBox(); self.footer_version_combo.setObjectName("footerVersionCombo"); self.footer_version_combo.setMinimumWidth(210); self.footer_version_combo.currentIndexChanged.connect(self._footer_version_changed); version_box.addWidget(self.footer_version_combo); footer.addLayout(version_box,1)
        self.footer_status=QLabel("READY"); self.footer_status.setObjectName("footerStatus"); footer.addWidget(self.footer_status)
        footer.addStretch(1); self.footer_launch_button=self._button("▶   Launch Blender",self.launch_blender,True); self.footer_launch_button.setObjectName("launchButton"); self.footer_launch_button.setMinimumWidth(205); self.footer_launch_button.setMinimumHeight(46); footer.addWidget(self.footer_launch_button)
        right.addWidget(self.launch_footer); body.addWidget(self.right_content,1)
        self._build_pages()

    def _show_account_menu(self):
        menu=QMenu(self.account_button)
        for label,route in [("Profile","Profiles"),("Customization","Customization"),("Community","Community"),("Blender settings","Blender"),("About Blendy","About")]:
            action=menu.addAction(label); action.triggered.connect(lambda _checked=False,target=route:self._show_page(target))
        menu.addSeparator(); menu.addAction("Admin access  ·  F2",self._open_admin_access)
        menu.exec(self.account_button.mapToGlobal(self.account_button.rect().bottomLeft()))

    def _footer_version_changed(self,index):
        if index<0 or not hasattr(self,"footer_version_combo"):return
        path=self.footer_version_combo.itemData(index)
        if path and str(path)!=str(blender_executable(self.store.get("blender_path")) or ""):
            self._select_library_version(str(path))

    def _build_pages(self):
        while self.stack.count():
            old=self.stack.widget(0); self.stack.removeWidget(old); old.deleteLater()
        self.pages={}
        for name,builder in [("Library",self._library_page),("Blender",self._blender_page),("Profiles",self._profile),("Customization",self._customization),("Community",self._community),("Market",self._market),("News",self._news),("Settings",self._settings),("About",self._about)]:
            page=QWidget(); page.setObjectName("page"); self.pages[name]=page; self.stack.addWidget(page); builder(page)

    def _preload_workspace_data(self):
        """Populate every tab's local/remote data before the user opens it."""
        self._refresh_blender(); self._refresh_recent_projects()
        if self.store.get("news_url"):self._load_news_feed()
        self.community.refresh()
        if self.community.cloud_configured and self.community.user:self._prefetch_community_hub(force=True)

    def _page_layout(self,page,title,sub):
        v=QVBoxLayout(page); v.setContentsMargins(30,26,30,28); v.setSpacing(14)
        eyebrow=QLabel("BLENDY  /  WORKSPACE"); eyebrow.setObjectName("eyebrow"); v.addWidget(eyebrow)
        title_lbl=QLabel(title); title_lbl.setObjectName("pageTitle"); v.addWidget(title_lbl)
        sub_lbl=QLabel(sub); sub_lbl.setObjectName("pageSubtitle"); sub_lbl.setWordWrap(True); v.addWidget(sub_lbl); v.addSpacing(5)
        return v
    def _card(self,title=None):
        card=QFrame(); card.setObjectName("card"); v=QVBoxLayout(card); v.setContentsMargins(22,20,22,20); v.setSpacing(13)
        if title:
            lbl=QLabel(title); lbl.setObjectName("cardTitle"); v.addWidget(lbl)
        return card,v
    def _button(self,text,callback,primary=False):
        b=QPushButton(text); b.setProperty("primary",primary); b.clicked.connect(callback); return b
    def _configure_tabs(self,tabs):
        """Keep tab labels separated and horizontally scrollable when space is tight."""
        tabs.setUsesScrollButtons(True)
        bar=tabs.tabBar()
        bar.setUsesScrollButtons(True)
        bar.setExpanding(False)
        bar.setElideMode(Qt.TextElideMode.ElideRight)
        bar.setMovable(False)
        bar.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        return tabs
    def _library_page(self,page):
        outer=QVBoxLayout(page); outer.setContentsMargins(0,0,0,0); outer.setSpacing(0)
        scroll=QScrollArea(); scroll.setWidgetResizable(True); scroll.setFrameShape(QFrame.Shape.NoFrame); scroll.setStyleSheet("background:transparent"); scroll.viewport().setStyleSheet("background:transparent")
        content=QWidget(); v=QVBoxLayout(content); v.setContentsMargins(24,18,24,24); v.setSpacing(13)
        title_row=QHBoxLayout(); title_stack=QVBoxLayout(); title_stack.setSpacing(3)
        eyebrow=QLabel("BLENDY  /  VERSIONS"); eyebrow.setObjectName("eyebrow"); title_stack.addWidget(eyebrow)
        title_lbl=QLabel("My Blender Library"); title_lbl.setObjectName("pageTitle"); title_stack.addWidget(title_lbl)
        sub_lbl=QLabel("Your Blender versions, ready to launch."); sub_lbl.setObjectName("pageSubtitle"); title_stack.addWidget(sub_lbl); title_row.addLayout(title_stack,1)
        self.library_count=QLabel(""); self.library_count.setObjectName("muted"); title_row.addWidget(self.library_count,0,Qt.AlignmentFlag.AlignBottom); v.addLayout(title_row)
        scroll.setWidget(content); outer.addWidget(scroll)

        self.version_grid=QGridLayout(); self.version_grid.setHorizontalSpacing(12); self.version_grid.setVerticalSpacing(12); v.addLayout(self.version_grid)
        self.version_cards=[]; self.version_empty=None; self._refresh_library_versions()
        self.no_version_results=QLabel("No Blender versions match this search."); self.no_version_results.setObjectName("emptyVersions"); self.no_version_results.setVisible(False); v.addWidget(self.no_version_results)

        add_heading=QLabel("Add New Version"); add_heading.setObjectName("sectionTitle"); v.addWidget(add_heading)
        add_row=QHBoxLayout(); add_row.setSpacing(8)
        plus_button=QPushButton("+"); plus_button.setObjectName("addVersionPlus"); plus_button.setFixedSize(38,38); plus_button.setToolTip("Add an existing Blender installation"); plus_button.clicked.connect(self.choose_blender); add_row.addWidget(plus_button)
        self.download_latest_button=self._button("Download Latest",lambda:self._check_blender_release(automatic=False),True); add_row.addWidget(self.download_latest_button)
        self.check_updates_button=self._button("Check for updates",lambda:self._check_blender_release(automatic=False)); add_row.addWidget(self.check_updates_button)
        self.auto_update_checkbox=QCheckBox("Auto-update"); self.auto_update_checkbox.setToolTip("Download a newer stable Blender release in the background when available."); self.auto_update_checkbox.setChecked(self.store.get("blender_auto_update")=="True"); self.auto_update_checkbox.toggled.connect(self._auto_update_toggled); add_row.addWidget(self.auto_update_checkbox); add_row.addStretch(1); v.addLayout(add_row)
        self.download_progress=QProgressBar(); self.download_progress.setRange(0,100); self.download_progress.setValue(0); self.download_progress.setVisible(False); v.addWidget(self.download_progress)
        self.download_status=QLabel("Downloads run in the background and keep your current Blender copy."); self.download_status.setObjectName("muted"); self.download_status.setWordWrap(True); self.download_status.setVisible(False); v.addWidget(self.download_status)

        tools_heading=QLabel("Settings & Tools"); tools_heading.setObjectName("sectionTitle"); v.addWidget(tools_heading)
        tools,tv=self._card(); tv.addWidget(QLabel("Manage your Blender library and Blendy support."))
        tool_row=QHBoxLayout(); tool_row.addWidget(self._button("Library Paths",self.choose_blender)); tool_row.addWidget(self._button("Add-ons",lambda:self._show_page("Market"))); tool_row.addWidget(self._button("Updates",lambda:self._check_blender_release(automatic=False))); tv.addLayout(tool_row); v.addWidget(tools)

        quick,qv=self._card("Recent projects"); self.recent_projects=QListWidget(); self.recent_projects.setMaximumHeight(88); self.recent_projects.itemDoubleClicked.connect(lambda item:self.launch_blender(item.text())); self._refresh_recent_projects(); qv.addWidget(self.recent_projects); qrow=QHBoxLayout(); qrow.addWidget(self._button("Open .blend project…",self.choose_project)); qrow.addWidget(self._button("Explore Community",lambda:self._show_page("Community"))); qv.addLayout(qrow); v.addWidget(quick)
        v.addStretch(); self._refresh_blender()

    def _refresh_library_versions(self):
        if not hasattr(self,"version_grid"):return
        while self.version_grid.count():
            item=self.version_grid.takeAt(0); widget=item.widget()
            if widget:widget.deleteLater()
        self.version_cards=[]
        paths=self.detect_blenders(); selected=str(blender_executable(self.store.get("blender_path")) or "")
        if selected and selected not in [str(path) for path in paths]:paths.insert(0,Path(selected))
        self._sync_footer_versions(paths,selected)
        if not paths:
            self._library_version_count=0; self.version_empty=QLabel("No Blender versions found yet. Choose blender.exe or download the latest stable version below."); self.version_empty.setObjectName("emptyVersions"); self.version_empty.setWordWrap(True); self.version_grid.addWidget(self.version_empty,0,0,1,3); self.library_count.setText("No installations yet"); return
        valid_paths=[]
        for index,path in enumerate(paths):
            exe=blender_executable(path)
            if not exe:continue
            valid_paths.append(exe); version_name=self._version_label(str(exe)); is_selected=str(exe).casefold()==selected.casefold()
            card=QFrame(); card.setObjectName("versionCard"); card.setMinimumHeight(158); layout=QVBoxLayout(card); layout.setContentsMargins(13,11,13,12); layout.setSpacing(7)
            title=QLabel(version_name); title.setObjectName("versionTitle"); title.setWordWrap(True); title.setAlignment(Qt.AlignmentFlag.AlignCenter); layout.addWidget(title)
            heading=QHBoxLayout(); icon=QLabel(); icon.setFixedSize(42,42); icon.setAlignment(Qt.AlignmentFlag.AlignCenter); app_pixmap=QFileIconProvider().icon(QFileInfo(str(exe))).pixmap(40,40)
            if app_pixmap.isNull():icon.setObjectName("blenderMark"); icon.setText("B")
            else:icon.setObjectName("blenderAppIcon"); icon.setPixmap(app_pixmap)
            heading.addWidget(icon)
            details=QVBoxLayout(); details.setSpacing(3); status=QLabel("Current" if is_selected else "Installed"); status.setObjectName("versionStatusCurrent" if is_selected else "versionStatus"); details.addWidget(status)
            path_label=QLabel("Local installation"); path_label.setObjectName("muted"); path_label.setToolTip(str(exe)); details.addWidget(path_label); heading.addLayout(details,1); layout.addLayout(heading)
            actions=QHBoxLayout(); launch=self._button("Launch",lambda _checked=False,p=str(exe):self._launch_library_version(p),True); launch.setMinimumHeight(35); actions.addWidget(launch,1)
            more=self._button("···",lambda:None); more.setObjectName("versionMenuButton"); more.setFixedWidth(38); menu=QMenu(more); use_action=menu.addAction("Use as selected"); use_action.triggered.connect(lambda _checked=False,p=str(exe):self._select_library_version(p)); folder_action=menu.addAction("Open install folder"); folder_action.triggered.connect(lambda _checked=False,p=str(exe):QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(p).parent)))); more.setMenu(menu); actions.addWidget(more); layout.addLayout(actions)
            self.version_grid.addWidget(card,index//3,index%3); self.version_cards.append((card,(version_name+" "+str(exe.parent)).casefold()))
        self._library_version_count=len(valid_paths); self.library_count.setText(f"{len(valid_paths)} installed" if valid_paths else "No installations yet")
        self._search_versions(self.search_input.text() if hasattr(self,"search_input") else "")

    def _sync_footer_versions(self,paths,selected):
        combo=getattr(self,"footer_version_combo",None)
        if not combo:return
        combo.blockSignals(True); combo.clear()
        for path in paths:
            exe=blender_executable(path)
            if exe:combo.addItem(self._version_label(str(exe)),str(exe))
        if combo.count()==0:combo.addItem("Choose Blender installation…","")
        index=combo.findData(selected) if selected else -1
        combo.setCurrentIndex(index if index>=0 else 0)
        combo.setToolTip(selected or "Select an installed Blender version")
        combo.blockSignals(False)

    def _version_label(self,path):
        exe=blender_executable(path)
        if not exe:return "Blender"
        match=re.search(r"(?<!\d)(\d+\.\d+(?:\.\d+)?)(?!\d)",str(exe))
        return "Blender "+match.group(1) if match else exe.parent.name

    def _search_versions(self,text):
        query=(text or "").strip().casefold()
        if query and self.stack.currentWidget() is not getattr(self,"pages",{}).get("Library"):
            self._show_page("Library")
        visible=0
        for card,search_text in getattr(self,"version_cards",[]):
            shown=not query or query in search_text; card.setVisible(shown); visible+=int(shown)
        if hasattr(self,"library_count"):
            self.library_count.setText((f"{visible} matching version"+("s" if visible!=1 else "")) if query else (f"{getattr(self,'_library_version_count',0)} installed" if getattr(self,"_library_version_count",0) else "No installations yet"))
        if getattr(self,"version_empty",None):
            self.version_empty.setVisible(not query)
            if query:self.version_empty.setText("No Blender versions are installed. Clear search or choose blender.exe below.")
            else:self.version_empty.setText("No Blender versions found yet. Choose blender.exe or download the latest stable version below.")
        if hasattr(self,"no_version_results"):self.no_version_results.setVisible(bool(query) and visible==0 and bool(self.version_cards))

    def _side_action(self,route):
        if route=="__official__":QDesktopServices.openUrl(QUrl("https://www.blender.org/download/")); return
        if route=="__daily__":QDesktopServices.openUrl(QUrl("https://builder.blender.org/download/daily/")); return
        if route=="__updates__":self._check_blender_release(automatic=False); return
        self._show_page(route)

    def _select_library_version(self,path):
        exe=blender_executable(path)
        if exe:
            self.store.set("blender_path",str(exe)); self.store.set("blender_version",self._version_from_path(str(exe))); self._refresh_blender()
            if self.store.get("blender_auto_update")=="True":self._check_blender_release(automatic=True)

    def _launch_library_version(self,path):
        self._select_library_version(path); self.launch_blender()

    def _community(self,page):
        outer=QVBoxLayout(page); outer.setContentsMargins(0,0,0,0)
        scroll=QScrollArea(); scroll.setWidgetResizable(True); scroll.setFrameShape(QFrame.Shape.NoFrame)
        content=QWidget(); v=self._page_layout(content,"Community","Chat and share Blender resources with your community.")
        outer.addWidget(scroll); scroll.setWidget(content)
        mode_row=QHBoxLayout(); self.community_mode_label=QLabel(self.community.mode); self.community_mode_label.setObjectName("muted"); mode_row.addWidget(self.community_mode_label,1)
        self.community_refresh_button=self._button("Refresh Community",self._refresh_community_data); mode_row.addWidget(self.community_refresh_button); v.addLayout(mode_row)
        self.community_service_status=QLabel(""); self.community_service_status.setObjectName("muted"); self.community_service_status.setWordWrap(True); self.community_service_status.setVisible(False); v.addWidget(self.community_service_status)
        self.community_account_card,self.community_account_layout=self._card("Your account")
        v.addWidget(self.community_account_card)
        self.community_auth=QTabWidget(); self._configure_tabs(self.community_auth); self.community_auth.setObjectName("communityAuth"); self.community_auth.setMinimumHeight(250)
        login=QWidget(); lv=QVBoxLayout(login); lv.setContentsMargins(8,10,8,8)
        self.community_email=QLineEdit(); self.community_email.setPlaceholderText("Email address"); self.community_email.setAccessibleName("Email address")
        self.community_password=QLineEdit(); self.community_password.setPlaceholderText("Password"); self.community_password.setEchoMode(QLineEdit.EchoMode.Password); self.community_password.setAccessibleName("Password")
        for control in (self.community_email,self.community_password): control.setMinimumHeight(42)
        lv.addWidget(self.community_email); lv.addWidget(self.community_password)
        self.community_signin=self._button("Sign in",self._community_signin,True); self.community_signin.setMinimumHeight(42); lv.addWidget(self.community_signin)
        signup=QWidget(); sv=QVBoxLayout(signup); sv.setContentsMargins(8,10,8,8)
        self.community_name=QLineEdit(); self.community_name.setPlaceholderText("Display name"); self.community_name.setAccessibleName("Display name")
        self.community_signup_email=QLineEdit(); self.community_signup_email.setPlaceholderText("Email address"); self.community_signup_email.setAccessibleName("Email address")
        self.community_signup_password=QLineEdit(); self.community_signup_password.setPlaceholderText("Password (8+ characters)"); self.community_signup_password.setEchoMode(QLineEdit.EchoMode.Password); self.community_signup_password.setAccessibleName("Password")
        for widget in (self.community_name,self.community_signup_email,self.community_signup_password): widget.setMinimumHeight(42); sv.addWidget(widget)
        self.community_signup=self._button("Create account",self._community_signup,True); self.community_signup.setMinimumHeight(42); sv.addWidget(self.community_signup)
        self.community_auth.addTab(login,"Sign in"); self.community_auth.addTab(signup,"Create account")
        self.community_account_layout.addWidget(self.community_auth)
        self.community_provider_buttons=QWidget(); provider_row=QHBoxLayout(self.community_provider_buttons); provider_row.setContentsMargins(0,0,0,0); self.google_signin=self._button("Continue with Google",lambda:self._community_oauth("google")); self.apple_signin=self._button("Continue with Apple",lambda:self._community_oauth("apple"))
        for button in (self.google_signin,self.apple_signin): button.setMinimumHeight(42); button.setSizePolicy(QSizePolicy.Policy.Expanding,QSizePolicy.Policy.Fixed)
        provider_row.addWidget(self.google_signin); provider_row.addWidget(self.apple_signin); self.community_account_layout.addWidget(self.community_provider_buttons)
        self.community_auth_status=QLabel(""); self.community_auth_status.setObjectName("muted"); self.community_auth_status.setWordWrap(True); self.community_account_layout.addWidget(self.community_auth_status)
        self.community_user_bar=QWidget(); ub=QHBoxLayout(self.community_user_bar); ub.setContentsMargins(0,0,0,0)
        self.community_identity=QLabel(); ub.addWidget(self.community_identity,1); self.community_badge=QLabel(); self.community_badge.setFixedSize(26,26); self.community_badge.setScaledContents(True); self.community_badge.setToolTip("Community account badge"); ub.addWidget(self.community_badge); self.community_signout=self._button("Sign out",self.community.sign_out); ub.addWidget(self.community_signout)
        self.community_account_layout.addWidget(self.community_user_bar)
        self.community_tabs=QTabWidget(); self._configure_tabs(self.community_tabs); self.community_tabs.setObjectName("communityTabs")
        chat=QWidget(); chat_l=QVBoxLayout(chat); chat_l.setContentsMargins(6,10,6,6)
        self.community_chat=QTextEdit(); self.community_chat.setReadOnly(True); self.community_chat.setAccessibleName("Community messages"); self.community_chat.setMinimumHeight(220); chat_l.addWidget(self.community_chat,1)
        compose=QHBoxLayout(); self.community_message=QLineEdit(); self.community_message.setMinimumHeight(42); self.community_message.setPlaceholderText("Write a message… (max 2,000 characters)"); self.community_message.setMaxLength(2000); self.community_message.returnPressed.connect(self._send_community_message); compose.addWidget(self.community_message,1)
        self.community_send=self._button("Send",self._send_community_message,True); self.community_send.setMinimumHeight(42); compose.addWidget(self.community_send); chat_l.addLayout(compose)
        self.community_tabs.addTab(chat,"Chat")
        items=QWidget(); items_l=QVBoxLayout(items); items_l.setContentsMargins(6,10,6,6)
        self.community_add_button=self._button("＋  Add item",self._add_community_item,True); items_l.addWidget(self.community_add_button,0,Qt.AlignmentFlag.AlignRight)
        self.community_items_view=QTextEdit(); self.community_items_view.setReadOnly(True); self.community_items_view.setAccessibleName("Community items and posts"); items_l.addWidget(self.community_items_view,1)
        self.community_tabs.addTab(items,"Items")
        market=QWidget(); market_l=QVBoxLayout(market); market_l.setContentsMargins(6,10,6,6)
        market_l.addWidget(QLabel("Approved items are browseable here. New uploads stay private until an administrator reviews the file and approves the listing."))
        market_controls=QVBoxLayout(); market_actions=QHBoxLayout(); market_manage=QHBoxLayout()
        self.market_refresh_button=self._button("Refresh listings",self._refresh_marketplace); self.market_upload_button=self._button("＋ Upload 3D work…",self._create_marketplace_listing,True); self.market_buy_button=self._button("Buy with tokens",self._buy_marketplace_listing,True); self.market_download_button=self._button("Download selected",self._download_marketplace_listing); self.market_edit_button=self._button("Edit my listing…",self._edit_marketplace_listing); self.market_replace_button=self._button("Replace 3D file…",self._replace_marketplace_file); self.market_remove_button=self._button("Hide my listing",self._remove_marketplace_listing)
        for button in (self.market_refresh_button,self.market_upload_button,self.market_buy_button,self.market_download_button):button.setMinimumHeight(38); market_actions.addWidget(button)
        for button in (self.market_edit_button,self.market_replace_button,self.market_remove_button):button.setMinimumHeight(38); market_manage.addWidget(button)
        market_actions.addStretch(); market_manage.addStretch(); market_controls.addLayout(market_actions); market_controls.addLayout(market_manage)
        market_l.addLayout(market_controls); self.marketplace_list=QListWidget(); self.marketplace_list.currentRowChanged.connect(self._show_marketplace_selection); market_l.addWidget(self.marketplace_list,1)
        self.marketplace_detail=QTextEdit(); self.marketplace_detail.setReadOnly(True); self.marketplace_detail.setMaximumHeight(125); market_l.addWidget(self.marketplace_detail)
        self.marketplace_upload_status=QLabel("Marketplace uploads are limited to 100 MB per model and require a rights confirmation."); self.marketplace_upload_status.setObjectName("muted"); self.marketplace_upload_status.setWordWrap(True); market_l.addWidget(self.marketplace_upload_status)
        self.marketplace_progress=QProgressBar(); self.marketplace_progress.setRange(0,100); self.marketplace_progress.setValue(0); self.marketplace_progress.setVisible(False); market_l.addWidget(self.marketplace_progress)
        self.community_tabs.addTab(market,"Marketplace")
        wallet=QWidget(); wallet_l=QVBoxLayout(wallet); wallet_l.setContentsMargins(6,10,6,6)
        wallet_l.addWidget(QLabel("Balances and transaction history come from the signed-in Supabase account. Client-side balance edits are disabled."))
        self.wallet_refresh=self._button("Refresh balances and history",self._refresh_wallet,True); self.wallet_refresh.setMinimumHeight(40); wallet_l.addWidget(self.wallet_refresh)
        wallet_l.addWidget(QLabel("Configured token conversions")); conversion_row=QHBoxLayout(); self.wallet_from=QComboBox(); self.wallet_from.addItems(["SPP","BPP","IPPP","NPP","GPP"]); self.wallet_to=QComboBox(); self.wallet_to.addItems(["SPP","BPP","IPPP","NPP","GPP"]); self.wallet_convert_amount=QLineEdit(); self.wallet_convert_amount.setPlaceholderText("Amount"); self.wallet_convert_amount.setMaximumWidth(140); self.wallet_convert_button=self._button("Convert",self._convert_tokens,True); self.wallet_convert_button.setEnabled(False); conversion_row.addWidget(self.wallet_from); conversion_row.addWidget(QLabel("→")); conversion_row.addWidget(self.wallet_to); conversion_row.addWidget(self.wallet_convert_amount); conversion_row.addWidget(self.wallet_convert_button); wallet_l.addLayout(conversion_row)
        self.wallet_conversion_note=QLabel("No conversion rates have been configured. Blendy will not invent conversion values."); self.wallet_conversion_note.setObjectName("muted"); self.wallet_conversion_note.setWordWrap(True); wallet_l.addWidget(self.wallet_conversion_note)
        self.wallet_view=QTextEdit(); self.wallet_view.setReadOnly(True); self.wallet_view.setPlaceholderText("Sign in, then refresh your wallet."); wallet_l.addWidget(self.wallet_view,1)
        self.community_tabs.addTab(wallet,"Wallet")
        self.marketplace_currencies=[]
        self._marketplace_purchase_request_key=None; self._marketplace_purchase_request_listing=None
        v.addWidget(self.community_tabs,1)
        hint=QLabel("Local mode stores accounts and posts on this PC only. Configure Supabase in Settings → Community for shared users, server-verified roles, and Google/Apple sign-in."); hint.setObjectName("muted"); hint.setWordWrap(True); v.addWidget(hint)
        self._refresh_community_ui()

    def _community_status(self,message):
        message=str(message)
        lowered=message.lower()
        missing_community_schema=("schema cache" in lowered and "community_" in lowered) or "could not find the table 'public.community_" in lowered
        if missing_community_schema:
            self.community.setup_required=True
            message=("Shared Community setup is missing in Supabase. In Supabase → SQL Editor, run "
                     "supabase_community_setup.sql. This creates chat and assigns Owner to the confirmed "
                     "nsncjb@gmail.com account. Then sign out and sign back in.")
            lowered=message.lower()
        missing_economy_schema=("schema cache" in lowered or "could not find the table" in lowered or "relation \"public.blendy_" in lowered) and any(name in lowered for name in ("blendy_marketplace","blendy_currency","blendy_token","blendy_conversion"))
        if missing_economy_schema:
            message=("Marketplace and the token wallet need the Supabase economy setup. In Supabase → SQL Editor, run "
                     "supabase_blendy_marketplace_economy.sql, then refresh Blendy. This creates the missing "
                     "tables and asks Supabase to reload its schema cache.")
        auth_related=(not (missing_community_schema or missing_economy_schema or "community setup is missing" in lowered or "marketplace and the token wallet need" in lowered)
                      and any(term in lowered for term in ("sign in","sign up","signed in","signed out","password","email","oauth","account created","session expired","verify your email")))
        if hasattr(self,"community_auth_status"):
            self.community_auth_status.setText(message if auth_related else "")
            self.community_auth_status.setVisible(bool(auth_related and not self.community.user))
        if hasattr(self,"community_service_status"):
            self.community_service_status.setText(message if not auth_related else "")
            self.community_service_status.setVisible(bool(message and not auth_related))
        if hasattr(self,"marketplace_upload_status") and any(word in message.lower() for word in ("upload","download","listing","storage","marketplace")):
            self.marketplace_upload_status.setText(message)
            if any(word in message.lower() for word in ("complete","saved","removed","updated","quarantined")):
                if hasattr(self,"marketplace_progress"):self.marketplace_progress.setValue(100); QTimer.singleShot(2500,self.marketplace_progress.hide)
    def _oauth_finished(self,ok,message):
        self._community_status(message)
        if ok:self.community.refresh()
    def _community_busy(self,busy):
        for name in ("community_signin","community_signup","google_signin","apple_signin","community_send","community_add_button"):
            widget=getattr(self,name,None)
            if widget is not None:widget.setEnabled(not busy)
        for name in ("market_upload_button","market_refresh_button","wallet_refresh","market_replace_button"):
            widget=getattr(self,name,None)
            if widget is not None:widget.setEnabled(not busy)
        if busy:self._community_status("Working…")

    def _community_operation_finished(self,tag,result,error):
        if error:
            message=str(error)
            if tag.startswith("admin_"):
                lowered=message.lower()
                if ("schema cache" in lowered or "could not find the function public.blendy_" in lowered
                        or "relation public.blendy_" in lowered):
                    message=("The Supabase admin database setup is missing. In your Supabase SQL Editor, run "
                             "supabase_community_setup.sql, then supabase_blendy_marketplace_economy.sql, "
                             "and press Refresh server data. The economy migration provisions the confirmed "
                             "nsncjb@gmail.com account as the first administrator.")
                elif "administrator permission required" in lowered:
                    message=("This signed-in account is not on the server's admin list. Confirm that you are "
                             "signed into nsncjb@gmail.com, then rerun supabase_blendy_marketplace_economy.sql "
                             "in Supabase SQL Editor and refresh.")
                elif "owner permission required" in lowered:
                    message="Only the Owner account can add or remove administrators."
                if hasattr(self,"admin_status"):self.admin_status.setText(message)
                if tag=="admin_permission_check" and hasattr(self,"admin_dashboard_view"):
                    self.admin_dashboard_view.setPlainText("Could not check administrator access.\n\n"+message)
                if tag=="admin_grant" and hasattr(self,"admin_grant_button"):self.admin_grant_button.setEnabled(True)
                if tag in ("admin_set_verified","admin_set_admin"):
                    self.admin_verified_button.setEnabled(True); self.admin_admin_button.setEnabled(True)
            elif tag.startswith("wallet_"):
                if tag=="wallet_convert":
                    self.wallet_convert_button.setEnabled(bool(getattr(self,"_wallet_conversion_rates",[])))
                    self.wallet_conversion_note.setText("Conversion failed: "+message)
                elif hasattr(self,"wallet_view"):self.wallet_view.setPlainText("Wallet request failed: "+message)
            elif tag=="marketplace_purchase":
                lowered=message.lower()
                if "schema cache" in lowered or "could not find the function public.blendy_marketplace_purchase" in lowered:
                    message="Token purchases are not set up on this Supabase project yet. Run supabase_blendy_marketplace_tokens.sql after the Community and economy migrations."
                self.marketplace_upload_status.setText("Purchase failed: "+message)
                self._show_marketplace_selection(self.marketplace_list.currentRow())
            elif tag=="marketplace_purchases":
                self.marketplace_upload_status.setText("Could not load your purchase history. Run the token marketplace migration in Supabase, then refresh listings.")
            else:self._community_status(message)
            return
        if tag=="wallet_balance":
            rows=result if isinstance(result,list) else []
            self._wallet_balances=rows
            balances="\n".join(f"{row.get('currency','?')}: {int(row.get('balance') or 0):,}" for row in rows) or "No wallet balances returned."
            self.wallet_view.setPlainText("Balances\n"+balances+"\n\nLoading transaction history…")
            user_id=(self.community.user or {}).get("id","")
            if user_id:self.community.query_table_async("wallet_history","blendy_token_transactions",{"select":"currency,amount,balance_before,balance_after,transaction_type,reason,created_at","user_id":"eq."+user_id,"order":"created_at.desc","limit":"100"})
        elif tag=="wallet_history":
            rows=result if isinstance(result,list) else []
            chunks=[f"{r.get('created_at','')[:19].replace('T',' ')} · {r.get('transaction_type','')} · {r.get('currency','')} {int(r.get('amount') or 0):+,} · {int(r.get('balance_before') or 0):,} → {int(r.get('balance_after') or 0):,}\n{r.get('reason','')}" for r in rows]
            current=self.wallet_view.toPlainText().split("\n\nLoading transaction history…",1)[0]
            self.wallet_view.setPlainText(current+"\n\nRecent transactions\n"+("\n\n".join(chunks) if chunks else "No transactions yet."))
        elif tag=="wallet_conversions":
            self._wallet_conversion_rates=list(result or [])
            self.wallet_convert_button.setEnabled(bool(self._wallet_conversion_rates))
            if self._wallet_conversion_rates:
                self.wallet_conversion_note.setText("Configured conversion pairs: "+", ".join(f"{r.get('from_amount')} {r.get('from_currency')} → {r.get('to_amount')} {r.get('to_currency')}" for r in self._wallet_conversion_rates))
                first=self._wallet_conversion_rates[0]; self.wallet_from.setCurrentText(str(first.get("from_currency"))); self.wallet_to.setCurrentText(str(first.get("to_currency")))
            else:self.wallet_conversion_note.setText("No conversion rates have been configured. Blendy will not invent conversion values.")
        elif tag=="wallet_convert":
            row=(result[0] if isinstance(result,list) and result else result) or {}
            if isinstance(row,dict) and "from_balance_before" in row:
                self.wallet_convert_button.setEnabled(bool(getattr(self,"_wallet_conversion_rates",[])))
                self._wallet_convert_request_key=None; self._wallet_convert_request_signature=None
                QMessageBox.information(self,"Conversion complete",f"{row.get('from_balance_before')} → {row.get('from_balance_after')} {self.wallet_from.currentText()}\n{row.get('to_balance_before')} → {row.get('to_balance_after')} {self.wallet_to.currentText()}\nConverted: {row.get('converted_amount')}")
                self._refresh_wallet()
        elif tag=="admin_dashboard":
            data=result if isinstance(result,dict) else {}
            self.admin_dashboard_view.setPlainText("Server-authorized Blendy administration\n\n"+"\n".join(f"{label}: {data.get(key,'—')}" for key,label in (("users","Accounts"),("pending_listings","Listings awaiting review"),("published_listings","Published listings"),("token_transactions","Token transactions")))+"\n\nAll privileged actions are checked again by Supabase.")
            self.admin_status.setText("Admin dashboard refreshed.")
        elif tag=="admin_owner_check":
            self._is_blendy_owner = result is True
            self.admin_admin_button.setVisible(self._is_blendy_owner)
            self.admin_role_note.setText("Blue badge: verified. Gray badge: administrator. Only the Owner account can assign administrators." if self._is_blendy_owner else "Blue badge: verified. Gray badge: administrator. Administrator assignment is available to the Owner only.")
            self._admin_update_role_controls()
        elif tag=="admin_permission_check":
            self._is_blendy_admin=result is True
            if not self._is_blendy_admin:
                message=("Supabase says this account is not an administrator. Sign in with the confirmed Owner account "
                         "nsncjb@gmail.com, then run the latest supabase_blendy_marketplace_economy.sql in Supabase SQL Editor and refresh.")
                self.admin_dashboard_view.setPlainText("Administrator access is not enabled for this account.\n\n"+message)
                self.admin_status.setText(message)
                self.admin_admin_button.setVisible(False)
                self.admin_verified_button.setEnabled(False); self.admin_grant_button.setEnabled(False)
                return
            self.admin_grant_button.setEnabled(True)
            self.admin_status.setText("Admin access confirmed. Loading server data…")
            self.community.run_rpc_async("admin_owner_check","blendy_is_owner",{})
            self.community.run_rpc_async("admin_dashboard","blendy_admin_dashboard",{})
            self._admin_refresh_listings(); self._admin_refresh_audit()
        elif tag=="admin_search":
            self.admin_users_list.clear()
            for row in result or []:
                badge="[ADMIN]" if row.get("is_admin") else ("[VERIFIED]" if row.get("is_verified") else "")
                item=QListWidgetItem(f"{badge} {row.get('username') or 'User'}  ·  {row.get('email') or ''}  ·  {row.get('user_id','')}")
                item.setData(Qt.ItemDataRole.UserRole,row); self.admin_users_list.addItem(item)
            self.admin_status.setText(f"Found {len(result or [])} matching account(s).")
        elif tag in ("admin_set_verified","admin_set_admin"):
            self.admin_verified_button.setEnabled(True); self.admin_admin_button.setEnabled(True)
            row=result if isinstance(result,dict) else {}
            if row.get("user_id"):
                selected=getattr(self,"admin_selected_user",{}) or {}
                selected["is_verified"]=bool(row.get("is_verified",selected.get("is_verified",False)))
                selected["is_admin"]=bool(row.get("is_admin",selected.get("is_admin",False)))
                selected["badge_type"]=row.get("badge_type","none")
                self.admin_selected_user=selected
                current=self.admin_users_list.currentItem()
                if current:
                    current.setData(Qt.ItemDataRole.UserRole,selected)
                    badge="[ADMIN]" if selected["is_admin"] else ("[VERIFIED]" if selected["is_verified"] else "")
                    current.setText(f"{badge} {selected.get('username') or 'User'}  ·  {selected.get('email') or ''}  ·  {selected.get('user_id','')}")
                signed_in=self.community.user
                if signed_in and signed_in.get("id")==row.get("user_id"):
                    signed_in["badge_type"]=row.get("badge_type","none")
                    if "is_verified" in row:signed_in["is_verified"]=bool(row["is_verified"])
                self._admin_update_role_controls()
                self.community.refresh()
                self._refresh_community_ui()
                self.admin_status.setText("Account badge and access updated on the server. The change was added to the audit log.")
            self._admin_refresh_audit()
        elif tag=="admin_user_wallet":
            self.admin_selected_balances={r.get("currency"):int(r.get("balance") or 0) for r in (result or [])}
            self._render_admin_balances()
        elif tag=="admin_grant":
            row=(result[0] if isinstance(result,list) and result else result) or {}
            self.admin_grant_button.setEnabled(True)
            if isinstance(row,dict) and "balance_before" in row:
                self._admin_grant_request_key=None; self._admin_grant_request_signature=None
                self.admin_status.setText(f"Grant recorded. {row.get('balance_before')} → {row.get('balance_after')} {self.admin_grant_currency.currentText()}.")
                QMessageBox.information(self.admin_dialog,"Grant recorded",f"Balance before: {row.get('balance_before')}\nBalance after: {row.get('balance_after')}\nTransaction: {row.get('transaction_id','')}")
                self._admin_refresh_selected_wallet()
            else:self.admin_status.setText("Grant completed; refresh the selected user's wallet to verify the new balance.")
            self.community.run_rpc_async("admin_dashboard","blendy_admin_dashboard",{})
            self.community.query_table_async("admin_audit","blendy_admin_audit",{"select":"admin_id,action,recipient_id,currency,amount,reason,created_at","order":"created_at.desc","limit":"100"})
        elif tag=="admin_listings":
            self.admin_listing_list.clear(); self._admin_listings=list(result or [])
            for row in self._admin_listings:
                item=QListWidgetItem(f"{row.get('title','Untitled')}  ·  {row.get('status','')} / scan {row.get('scan_status','')}")
                item.setData(Qt.ItemDataRole.UserRole,row); self.admin_listing_list.addItem(item)
            self.admin_status.setText(f"Loaded {len(self._admin_listings)} listing(s) visible to administrators.")
        elif tag=="admin_scans":
            rows=result or []
            summary="No trusted server scan result is recorded for this file. Publishing is blocked until a scanner integration reports a matching SHA-256 as clean."
            if rows:
                scan=rows[0]; summary=f"Scanner: {scan.get('scanner')} · Result: {scan.get('result')} · Scanned: {str(scan.get('scanned_at',''))[:19]}\n{scan.get('report','')}"
            self.admin_listing_scan.setText(summary)
        elif tag=="admin_audit":
            rows=result or []
            self.admin_audit_view.setPlainText("\n\n".join(f"{str(r.get('created_at',''))[:19]} · {r.get('action')} · {r.get('currency') or ''} {r.get('amount') or ''}\nAdmin {r.get('admin_id')} · Recipient {r.get('recipient_id')}\n{r.get('reason')}" for r in rows) or "No administrative actions recorded.")
        elif tag=="admin_moderate":
            self.admin_status.setText("Moderation decision recorded on the server.")
            self._admin_refresh_listings(); self._admin_refresh_audit(); self.community.run_rpc_async("admin_dashboard","blendy_admin_dashboard",{})
        elif tag=="marketplace_currencies":
            self.marketplace_currencies=[str(r.get("currency")) for r in (result or []) if r.get("marketplace_enabled")]
            if not self.marketplace_currencies:self.marketplace_upload_status.setText("Free uploads are enabled. Paid listings stay disabled until an administrator enables eligible marketplace currencies in Supabase.")
        elif tag=="marketplace_purchases":
            self.community.marketplace_purchased_ids={str(row.get("listing_id")) for row in (result or []) if row.get("listing_id")}
            self._refresh_community_ui()
        elif tag=="marketplace_purchase":
            row=(result[0] if isinstance(result,list) and result else result) or {}
            if not isinstance(row,dict) or not row.get("listing_id"):
                self.marketplace_upload_status.setText("The server returned no purchase receipt. Refresh your wallet and listings before trying again.")
                self._show_marketplace_selection(self.marketplace_list.currentRow()); return
            listing_id=str(row.get("listing_id")); self.community.marketplace_purchased_ids.add(listing_id)
            self._marketplace_purchase_request_key=None; self._marketplace_purchase_request_listing=None
            self.marketplace_upload_status.setText(f"Purchase complete: {int(row.get('amount') or 0):,} {row.get('currency','')} tokens. Your balance: {int(row.get('buyer_balance_before') or 0):,} → {int(row.get('buyer_balance_after') or 0):,}.")
            self._show_marketplace_selection(self.marketplace_list.currentRow())
            self.community.run_rpc_async("wallet_balance","blendy_get_wallet",{})
            QMessageBox.information(self,"Purchase complete",f"Paid {int(row.get('amount') or 0):,} {row.get('currency','')} tokens.\nYour balance: {int(row.get('buyer_balance_before') or 0):,} → {int(row.get('buyer_balance_after') or 0):,}.\nThe creator received the tokens. You can now download this approved file.")

    def _marketplace_upload_progress(self,value):
        if hasattr(self,"marketplace_progress"):
            self.marketplace_progress.setVisible(True); self.marketplace_progress.setValue(max(0,min(100,int(value))))
            if value>=100:QTimer.singleShot(2500,self.marketplace_progress.hide)

    def _refresh_marketplace(self):
        if not self.community.user:
            self.community_auth.setCurrentIndex(0); self.community_tabs.setCurrentIndex(0); self._community_status("Sign in to browse the shared marketplace."); return
        self.community.refresh_marketplace()
        self.community.query_table_async("marketplace_currencies","blendy_currency_rules",{"select":"currency,marketplace_enabled","order":"currency"})
        self.community.query_table_async("marketplace_purchases","blendy_marketplace_purchases",{"select":"listing_id","buyer_id":"eq."+str(self.community.user.get("id")),"limit":"500"})

    def _show_marketplace_selection(self,row):
        if row<0 or row>=self.marketplace_list.count():
            for name in ("market_buy_button","market_download_button","market_edit_button","market_replace_button","market_remove_button"):
                button=getattr(self,name,None)
                if button:button.setEnabled(False)
            return
        listing=self.marketplace_list.item(row).data(Qt.ItemDataRole.UserRole) or {}
        creator=str(listing.get("creator_id") or ""); own=creator==(self.community.user or {}).get("id")
        purchased=str(listing.get("id")) in getattr(self.community,"marketplace_purchased_ids",set())
        price="Free" if listing.get("is_free") else f"{listing.get('price_amount')} {listing.get('price_currency')} tokens"+(" · purchased" if purchased else "")
        self.marketplace_detail.setPlainText(f"{listing.get('title','Untitled')}\nCategory: {listing.get('category','')} · Tags: {', '.join(listing.get('tags') or [])}\nPrice: {price}\nStatus: {listing.get('status')} · File scan: {listing.get('scan_status')}\nCreator account: {creator}\n\n{listing.get('description','')}" )
        self.market_edit_button.setEnabled(own); self.market_replace_button.setEnabled(own); self.market_remove_button.setEnabled(own)
        approved=listing.get("status")=="published" and listing.get("scan_status")=="clean"
        self.market_download_button.setEnabled(bool(approved and ((listing.get("is_free") and not listing.get("archived")) or purchased)))
        self.market_buy_button.setEnabled(bool(approved and not listing.get("archived") and not listing.get("is_free") and not own and not purchased and listing.get("price_currency") in self.marketplace_currencies))

    def _selected_marketplace_listing(self):
        item=self.marketplace_list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _buy_marketplace_listing(self):
        listing=self._selected_marketplace_listing()
        if not listing:return
        if not self.community.user:
            self.community_auth.setCurrentIndex(0); self.community_tabs.setCurrentIndex(0); self._community_status("Sign in before buying marketplace items."); return
        price=int(listing.get("price_amount") or 0); currency=str(listing.get("price_currency") or "")
        if price<=0 or currency not in self.marketplace_currencies:
            self.marketplace_upload_status.setText("This listing's token price is not currently enabled."); return
        listing_id=str(listing.get("id") or "")
        if self._marketplace_purchase_request_listing!=listing_id:
            self._marketplace_purchase_request_listing=listing_id; self._marketplace_purchase_request_key=str(uuid.uuid4())
        confirm=QMessageBox.question(self,"Confirm token purchase",f"Buy {listing.get('title','this listing')} for {price:,} {currency} tokens?\n\nThe tokens go to the creator. The approved file will be available to download after the server confirms the purchase.")
        if confirm!=QMessageBox.StandardButton.Yes:return
        self.market_buy_button.setEnabled(False); self.marketplace_upload_status.setText("Confirming your balance and recording the purchase securely…")
        try:self.community.buy_marketplace_listing(listing,self._marketplace_purchase_request_key)
        except CommunityError as exc:
            self.marketplace_upload_status.setText("Purchase failed: "+str(exc)); self._show_marketplace_selection(self.marketplace_list.currentRow())

    def _choose_market_file(self,label,preview=False):
        filters="Images (*.png *.jpg *.jpeg *.webp)" if preview else "3D models (*.blend *.fbx *.obj *.stl *.gltf *.glb *.usd *.usdz *.abc *.ply)"
        path,_=QFileDialog.getOpenFileName(self,"Choose preview image" if preview else "Choose 3D model","",filters)
        if path:label.setText(path)

    def _create_marketplace_listing(self):
        if not self.community.user:
            self.community_auth.setCurrentIndex(0); self.community_tabs.setCurrentIndex(0); self._community_status("Sign in before uploading a listing."); return
        dialog=QDialog(self); dialog.setWindowTitle("Upload 3D work"); dialog.setMinimumWidth(560)
        layout=QVBoxLayout(dialog); title=QLineEdit(); title.setMaxLength(120); title.setPlaceholderText("Title"); description=QTextEdit(); description.setPlaceholderText("Description"); description.setMaximumHeight(110); category=QLineEdit(); category.setMaxLength(80); category.setPlaceholderText("Category, e.g. Characters"); tags=QLineEdit(); tags.setPlaceholderText("Tags separated by commas")
        model_label=QLabel("No model selected"); preview_label=QLabel("No preview image (optional)"); model_btn=QPushButton("Choose 3D file…"); model_btn.clicked.connect(lambda:self._choose_market_file(model_label)); preview_btn=QPushButton("Choose preview…"); preview_btn.clicked.connect(lambda:self._choose_market_file(preview_label,True))
        for label,control in (("Title",title),("Description",description),("Category",category),("Tags",tags)):
            layout.addWidget(QLabel(label)); layout.addWidget(control)
        layout.addWidget(model_btn); layout.addWidget(model_label); layout.addWidget(preview_btn); layout.addWidget(preview_label)
        free=QCheckBox("List for free (uncheck to set a token price)"); free.setChecked(True); layout.addWidget(free)
        price=QLineEdit(); price.setPlaceholderText("Price in whole tokens"); currency=QComboBox(); currency.addItems(self.marketplace_currencies)
        price_row=QHBoxLayout(); price_row.addWidget(price); price_row.addWidget(currency); layout.addLayout(price_row)
        if not self.marketplace_currencies:
            price.setEnabled(False); currency.setEnabled(False); free.setToolTip("Paid listings are disabled until an administrator enables a marketplace currency.")
        def update_paid():price.setEnabled(not free.isChecked() and bool(self.marketplace_currencies)); currency.setEnabled(not free.isChecked() and bool(self.marketplace_currencies))
        free.toggled.connect(update_paid)
        rights=QCheckBox("I own this work or have permission to distribute it."); layout.addWidget(rights)
        note=QLabel("Files stay private until a trusted server scanner and an administrator approve them. Paid sales transfer existing Blendy tokens to you; they do not charge real money."); note.setWordWrap(True); note.setObjectName("muted"); layout.addWidget(note)
        status=QLabel(""); status.setWordWrap(True); layout.addWidget(status)
        buttons=QHBoxLayout(); buttons.addStretch(); cancel=QPushButton("Cancel"); submit=QPushButton("Upload for review"); submit.setProperty("primary",True); cancel.clicked.connect(dialog.reject); buttons.addWidget(cancel); buttons.addWidget(submit); layout.addLayout(buttons)
        def submit_listing():
            if not rights.isChecked():status.setText("Confirm that you have rights to distribute this file."); return
            if model_label.text()=="No model selected":status.setText("Choose a 3D model file first."); return
            try:
                amount=int(price.text()) if not free.isChecked() else None
                self.community.create_marketplace_listing(title.text(),description.toPlainText(),category.text(),tags.text().split(","),model_label.text(),None if preview_label.text().startswith("No preview") else preview_label.text(),free.isChecked(),amount,currency.currentText() if not free.isChecked() else None)
                status.setText("Upload started. The file remains quarantined until server scanning and admin review."); submit.setEnabled(False)
            except (CommunityError,ValueError) as exc:status.setText(str(exc))
        submit.clicked.connect(submit_listing); dialog.exec()

    def _download_marketplace_listing(self):
        listing=self._selected_marketplace_listing()
        if not listing:return
        destination,_=QFileDialog.getSaveFileName(self,"Save marketplace model",listing.get("file_name") or "model."+str(listing.get("file_extension") or "blend"),"3D model (*.*)")
        if destination:
            try:self.community.download_marketplace_listing(listing,destination)
            except CommunityError as exc:self.marketplace_upload_status.setText(str(exc))

    def _edit_marketplace_listing(self):
        listing=self._selected_marketplace_listing()
        if not listing:return
        dialog=QDialog(self); dialog.setWindowTitle("Edit listing details"); dialog.setMinimumWidth(500); layout=QVBoxLayout(dialog)
        title=QLineEdit(str(listing.get("title") or "")); description=QTextEdit(); description.setPlainText(str(listing.get("description") or "")); category=QLineEdit(str(listing.get("category") or "")); tags=QLineEdit(", ".join(listing.get("tags") or [])); free=QCheckBox("List for free (uncheck to set a token price)"); free.setChecked(bool(listing.get("is_free"))); price=QLineEdit(str(listing.get("price_amount") or "")); currency=QComboBox(); currency.addItems(self.marketplace_currencies)
        if listing.get("price_currency") and currency.findText(str(listing.get("price_currency")))<0:currency.addItem(str(listing.get("price_currency")))
        for name,control in (("Title",title),("Description",description),("Category",category),("Tags",tags),("Price",price),("Currency",currency)):
            layout.addWidget(QLabel(name)); layout.addWidget(control)
        layout.addWidget(free); status=QLabel(""); layout.addWidget(status); row=QHBoxLayout(); row.addStretch(); cancel=QPushButton("Cancel"); save=QPushButton("Save changes"); save.setProperty("primary",True); cancel.clicked.connect(dialog.reject); row.addWidget(cancel); row.addWidget(save); layout.addLayout(row)
        def save_listing():
            try:
                amount=None if free.isChecked() else int(price.text())
                self.community.update_marketplace_listing(listing,title.text(),description.toPlainText(),category.text(),tags.text().split(","),free.isChecked(),amount,None if free.isChecked() else currency.currentText())
                dialog.accept()
            except (CommunityError,ValueError) as exc:status.setText(str(exc))
        save.clicked.connect(save_listing); dialog.exec()

    def _remove_marketplace_listing(self):
        listing=self._selected_marketplace_listing()
        if listing and QMessageBox.question(self,"Remove listing","Hide this listing from the Marketplace? Any users who already bought it keep download access.")==QMessageBox.StandardButton.Yes:
            try:self.community.remove_marketplace_listing(listing)
            except CommunityError as exc:self.marketplace_upload_status.setText(str(exc))

    def _replace_marketplace_file(self):
        listing=self._selected_marketplace_listing()
        if not listing:return
        dialog=QDialog(self); dialog.setWindowTitle("Replace 3D file"); layout=QVBoxLayout(dialog); model=QLabel("Choose a replacement model file"); preview=QLabel("Optional replacement preview"); model_button=QPushButton("Choose 3D file…"); preview_button=QPushButton("Choose preview…"); model_button.clicked.connect(lambda:self._choose_market_file(model)); preview_button.clicked.connect(lambda:self._choose_market_file(preview,True)); rights=QCheckBox("I own this work or have permission to distribute it."); status=QLabel("The replacement returns the listing to quarantine for rescanning and review."); status.setWordWrap(True)
        layout.addWidget(model_button); layout.addWidget(model); layout.addWidget(preview_button); layout.addWidget(preview); layout.addWidget(rights); layout.addWidget(status); buttons=QHBoxLayout(); buttons.addStretch(); cancel=QPushButton("Cancel"); submit=QPushButton("Upload replacement"); submit.setProperty("primary",True); cancel.clicked.connect(dialog.reject); buttons.addWidget(cancel); buttons.addWidget(submit); layout.addLayout(buttons)
        def submit_file():
            if model.text()=="Choose a replacement model file":status.setText("Choose a replacement file."); return
            if not rights.isChecked():status.setText("Confirm rights to distribute the replacement."); return
            try:
                self.community.replace_marketplace_file(listing,model.text(),None if preview.text()=="Optional replacement preview" else preview.text(),True)
                status.setText("Replacement upload started."); submit.setEnabled(False)
            except CommunityError as exc:status.setText(str(exc))
        submit.clicked.connect(submit_file); dialog.exec()

    def _refresh_wallet(self):
        if not self.community.user:
            self.community_auth.setCurrentIndex(0); self.community_tabs.setCurrentIndex(0); self._community_status("Sign in to view your wallet."); return
        if not self.community.cloud_configured:
            self.wallet_view.setPlainText("A shared Supabase account is required for server-side balances."); return
        self.wallet_view.setPlainText("Loading wallet…"); self.community.run_rpc_async("wallet_balance","blendy_get_wallet",{})
        self.community.query_table_async("wallet_conversions","blendy_conversion_rates",{"select":"from_currency,to_currency,from_amount,to_amount","active":"eq.true","order":"from_currency"})

    def _convert_tokens(self):
        if not self.community.user:self._refresh_wallet(); return
        try:amount=int(self.wallet_convert_amount.text().strip())
        except ValueError:amount=0
        source=self.wallet_from.currentText(); target=self.wallet_to.currentText()
        if amount<=0:self.wallet_conversion_note.setText("Enter a positive whole-token amount."); return
        if source==target:self.wallet_conversion_note.setText("Choose two different currencies."); return
        if QMessageBox.question(self,"Confirm conversion",f"Convert {amount:,} {source} to {target} using the server-configured rate?")==QMessageBox.StandardButton.Yes:
            signature=(source,target,amount)
            if getattr(self,"_wallet_convert_request_signature",None)!=signature:
                self._wallet_convert_request_signature=signature; self._wallet_convert_request_key=str(uuid.uuid4())
            self.wallet_convert_button.setEnabled(False)
            self.community.run_rpc_async("wallet_convert","blendy_convert_tokens",{"p_from_currency":source,"p_to_currency":target,"p_from_amount":amount,"p_idempotency_key":self._wallet_convert_request_key})

    def _open_admin_access(self):
        if getattr(self,"admin_dialog",None):self.admin_dialog.raise_(); self.admin_dialog.activateWindow(); return
        entered,ok=QInputDialog.getText(self,"Blendy admin access","Enter the admin access code:",QLineEdit.EchoMode.Password)
        if not ok:return
        if not secrets.compare_digest(entered.strip(),"blond73"):
            QMessageBox.warning(self,"Blendy Admin","That code is incorrect."); return
        if not self.community.user:
            QMessageBox.information(self,"Blendy Admin","Sign in to the shared Community account first."); self._show_page("Community"); return
        if not self.community.cloud_configured:
            QMessageBox.warning(self,"Blendy Admin","The server-backed admin panel needs the shared Supabase Community configured."); return
        dialog=QDialog(self); dialog.setWindowTitle("Blendy Admin Panel"); dialog.setMinimumSize(900,650); self.admin_dialog=dialog
        outer=QVBoxLayout(dialog); head=QHBoxLayout(); title=QLabel("Blendy administration"); title.setObjectName("cardTitle"); head.addWidget(title); head.addStretch(); refresh=QPushButton("Refresh server data"); refresh.clicked.connect(self._admin_refresh_all); head.addWidget(refresh); outer.addLayout(head)
        note=QLabel("The access code only opens this window. Supabase authorizes every admin action on the server."); note.setObjectName("muted"); note.setWordWrap(True); outer.addWidget(note)
        tabs=QTabWidget(); self._configure_tabs(tabs); self.admin_tabs=tabs; outer.addWidget(tabs,1)
        dashboard=QWidget(); dl=QVBoxLayout(dashboard); self.admin_dashboard_view=QTextEdit(); self.admin_dashboard_view.setReadOnly(True); dl.addWidget(self.admin_dashboard_view); tabs.addTab(dashboard,"Dashboard")
        users=QWidget(); ul=QVBoxLayout(users); searchrow=QHBoxLayout(); self.admin_search_edit=QLineEdit(); self.admin_search_edit.setPlaceholderText("Search username, email, or account ID (2+ characters)"); self.admin_search_edit.returnPressed.connect(self._admin_search_users); searchrow.addWidget(self.admin_search_edit,1); searchrow.addWidget(QPushButton("Search",clicked=self._admin_search_users)); ul.addLayout(searchrow)
        user_split=QHBoxLayout(); self.admin_users_list=QListWidget(); self.admin_users_list.currentItemChanged.connect(self._admin_select_user); user_split.addWidget(self.admin_users_list,1)
        wallet_panel=QWidget(); wv=QVBoxLayout(wallet_panel)
        self.admin_user_identity=QLabel("Choose an account from the results."); self.admin_user_identity.setWordWrap(True); wv.addWidget(self.admin_user_identity)
        self.admin_badge_status=QLabel("Select an account to manage its badges."); self.admin_badge_status.setWordWrap(True); self.admin_badge_status.setObjectName("muted"); wv.addWidget(self.admin_badge_status)
        self.admin_role_reason=QLineEdit(); self.admin_role_reason.setPlaceholderText("Reason for badge or admin change (required)"); self.admin_role_reason.setMaxLength(500); wv.addWidget(self.admin_role_reason)
        role_row=QHBoxLayout(); self.admin_verified_button=QPushButton("Grant verification"); self.admin_verified_button.clicked.connect(self._admin_toggle_verification); role_row.addWidget(self.admin_verified_button)
        self.admin_admin_button=QPushButton("Make admin"); self.admin_admin_button.clicked.connect(self._admin_toggle_admin); self.admin_admin_button.setVisible(False); role_row.addWidget(self.admin_admin_button); wv.addLayout(role_row)
        self.admin_role_note=QLabel("Blue badge: verified. Gray badge: administrator. Only the Owner account can assign administrators."); self.admin_role_note.setWordWrap(True); self.admin_role_note.setObjectName("muted"); wv.addWidget(self.admin_role_note)
        self.admin_user_balances=QTextEdit(); self.admin_user_balances.setReadOnly(True); self.admin_user_balances.setMaximumHeight(140); wv.addWidget(self.admin_user_balances)
        self.admin_grant_currency=QComboBox(); self.admin_grant_currency.addItems(["SPP","BPP","IPPP","NPP","GPP"]); self.admin_grant_amount=QLineEdit(); self.admin_grant_amount.setPlaceholderText("Positive whole-token amount"); self.admin_grant_reason=QLineEdit(); self.admin_grant_reason.setPlaceholderText("Reason (required, max 500 characters)"); wv.addWidget(QLabel("Grant currency")); wv.addWidget(self.admin_grant_currency); wv.addWidget(QLabel("Grant amount")); wv.addWidget(self.admin_grant_amount); wv.addWidget(QLabel("Reason")); wv.addWidget(self.admin_grant_reason); grant=QPushButton("Review and grant tokens"); self.admin_grant_button=grant; grant.setProperty("primary",True); grant.clicked.connect(self._admin_grant_tokens); wv.addWidget(grant); wv.addStretch(); user_split.addWidget(wallet_panel,1); ul.addLayout(user_split,1); tabs.addTab(users,"Users & Tokens")
        listings=QWidget(); ll=QVBoxLayout(listings); lrow=QHBoxLayout(); lrow.addWidget(QPushButton("Refresh listings",clicked=self._admin_refresh_listings)); lrow.addWidget(QPushButton("Download quarantined file for inspection…",clicked=self._admin_inspect_listing)); ll.addLayout(lrow); self.admin_listing_list=QListWidget(); self.admin_listing_list.currentItemChanged.connect(self._admin_select_listing); ll.addWidget(self.admin_listing_list,1); self.admin_listing_detail=QTextEdit(); self.admin_listing_detail.setReadOnly(True); self.admin_listing_detail.setMaximumHeight(120); ll.addWidget(self.admin_listing_detail); self.admin_listing_scan=QLabel("Select a listing to view its trusted scanner record."); self.admin_listing_scan.setObjectName("muted"); self.admin_listing_scan.setWordWrap(True); ll.addWidget(self.admin_listing_scan); mrow=QHBoxLayout(); mrow.addWidget(QPushButton("Publish (requires clean scan)",clicked=lambda:self._admin_moderate_listing("publish"))); mrow.addWidget(QPushButton("Reject",clicked=lambda:self._admin_moderate_listing("reject"))); mrow.addWidget(QPushButton("Remove",clicked=lambda:self._admin_moderate_listing("remove"))); ll.addLayout(mrow); tabs.addTab(listings,"Marketplace review")
        audit=QWidget(); al=QVBoxLayout(audit); al.addWidget(QPushButton("Refresh immutable admin audit",clicked=self._admin_refresh_audit)); self.admin_audit_view=QTextEdit(); self.admin_audit_view.setReadOnly(True); al.addWidget(self.admin_audit_view,1); tabs.addTab(audit,"Audit log")
        self.admin_status=QLabel("Checking server authorization…"); self.admin_status.setWordWrap(True); self.admin_status.setObjectName("muted"); outer.addWidget(self.admin_status)
        close=QPushButton("Close"); close.clicked.connect(dialog.reject); outer.addWidget(close,0,Qt.AlignmentFlag.AlignRight); dialog.finished.connect(lambda *_:setattr(self,"admin_dialog",None)); dialog.show()
        self._admin_refresh_all()

    def _admin_refresh_all(self):
        self.admin_dashboard_view.setPlainText("Checking administrator access with Supabase…")
        self.admin_status.setText("Checking administrator access with Supabase…")
        self._is_blendy_admin=False
        self._is_blendy_owner=False
        self.admin_admin_button.setVisible(False)
        self.admin_verified_button.setEnabled(False); self.admin_admin_button.setEnabled(False); self.admin_grant_button.setEnabled(False)
        self.community.run_rpc_async("admin_permission_check","blendy_is_admin",{})

    def _admin_refresh_listings(self):
        self.admin_listing_list.clear(); self.admin_listing_detail.clear()
        self.community.query_table_async("admin_listings","blendy_marketplace_listings",{"select":"id,creator_id,title,description,category,tags,file_path,file_name,file_extension,file_size,file_sha256,preview_path,ownership_confirmed,is_free,price_amount,price_currency,status,scan_status,moderation_note,archived,created_at,updated_at","order":"created_at.desc","limit":"200"})

    def _admin_refresh_audit(self):
        self.community.query_table_async("admin_audit","blendy_admin_audit",{"select":"admin_id,action,recipient_id,currency,amount,reason,details,created_at","order":"created_at.desc","limit":"200"})

    def _admin_search_users(self):
        query=self.admin_search_edit.text().strip()
        if len(query)<2:self.admin_status.setText("Enter at least 2 characters to search."); return
        self.admin_status.setText("Searching server accounts…"); self.community.run_rpc_async("admin_search","blendy_search_users",{"p_query":query})

    def _admin_update_role_controls(self):
        row=getattr(self,"admin_selected_user",None)
        has_user=bool(row)
        if not has_user:
            self.admin_badge_status.setText("Select an account to manage its badges.")
            self.admin_verified_button.setEnabled(False); self.admin_admin_button.setEnabled(False)
            return
        verified=bool(row.get("is_verified")); is_admin=bool(row.get("is_admin"))
        badge="gray administrator badge" if is_admin else ("blue verified badge" if verified else "no badge")
        self.admin_badge_status.setText(f"Current badge: {badge}. Verification: {'on' if verified else 'off'}. Admin access: {'on' if is_admin else 'off'}.")
        self.admin_verified_button.setText("Remove verification" if verified else "Grant verification")
        self.admin_verified_button.setEnabled(True)
        self.admin_admin_button.setText("Remove admin access" if is_admin else "Make admin")
        self.admin_admin_button.setEnabled(bool(getattr(self,"_is_blendy_owner",False)))

    def _admin_select_user(self,current,previous=None):
        if not current:return
        row=current.data(Qt.ItemDataRole.UserRole) or {}; self.admin_selected_user=row
        self.admin_user_identity.setText(f"{row.get('username','User')}\n{row.get('email','')}\nAccount ID: {row.get('user_id','')}\nCreated: {row.get('created_at','')}")
        self._admin_update_role_controls()
        self.admin_user_balances.setPlainText("Loading balances…"); self._admin_refresh_selected_wallet()

    def _admin_toggle_verification(self):
        user=getattr(self,"admin_selected_user",None) or {}
        if not user.get("user_id"):
            self.admin_status.setText("Choose an account first."); return
        reason=self.admin_role_reason.text().strip()
        if not reason:
            self.admin_status.setText("Enter a reason for this badge change."); return
        verified=not bool(user.get("is_verified"))
        action="verify" if verified else "remove verification from"
        prompt=f"{action.capitalize()} {user.get('username') or user.get('email')}?\n\nThis changes the blue verified badge.\nReason: {reason}"
        if QMessageBox.question(self,"Confirm verification change",prompt)!=QMessageBox.StandardButton.Yes:return
        self.admin_verified_button.setEnabled(False)
        self.community.run_rpc_async("admin_set_verified","blendy_admin_set_verified",{"p_user":user["user_id"],"p_verified":verified,"p_reason":reason})

    def _admin_toggle_admin(self):
        user=getattr(self,"admin_selected_user",None) or {}
        if not getattr(self,"_is_blendy_owner",False):
            self.admin_status.setText("Only the Owner account can assign administrators."); return
        if not user.get("user_id"):
            self.admin_status.setText("Choose an account first."); return
        reason=self.admin_role_reason.text().strip()
        if not reason:
            self.admin_status.setText("Enter a reason for this admin access change."); return
        make_admin=not bool(user.get("is_admin"))
        action="give admin access to" if make_admin else "remove admin access from"
        prompt=f"{action} {user.get('username') or user.get('email')}?\n\nThis changes the gray admin badge and server permissions.\nReason: {reason}"
        if QMessageBox.question(self,"Confirm admin access change",prompt)!=QMessageBox.StandardButton.Yes:return
        self.admin_admin_button.setEnabled(False)
        self.community.run_rpc_async("admin_set_admin","blendy_owner_set_admin",{"p_user":user["user_id"],"p_admin":make_admin,"p_reason":reason})

    def _admin_refresh_selected_wallet(self):
        user=getattr(self,"admin_selected_user",None)
        if user:self.community.run_rpc_async("admin_user_wallet","blendy_admin_user_wallet",{"p_user":user.get("user_id")})

    def _render_admin_balances(self):
        balances=getattr(self,"admin_selected_balances",{})
        self.admin_user_balances.setPlainText("Balances before any grant\n"+"\n".join(f"{currency}: {balances.get(currency,0):,}" for currency in ("SPP","BPP","IPPP","NPP","GPP")))

    def _admin_grant_tokens(self):
        user=getattr(self,"admin_selected_user",None)
        try:amount=int(self.admin_grant_amount.text().strip())
        except ValueError:amount=0
        currency=self.admin_grant_currency.currentText(); reason=self.admin_grant_reason.text().strip()
        if not user:self.admin_status.setText("Choose a recipient first."); return
        if amount<=0:self.admin_status.setText("Enter a positive whole-token amount."); return
        if not reason or len(reason)>500:self.admin_status.setText("Enter a reason of 1 to 500 characters."); return
        before=getattr(self,"admin_selected_balances",{}).get(currency,0); after=before+amount
        prompt=f"Grant {amount:,} {currency} to {user.get('username') or user.get('email')}?\n\nBalance before: {before:,}\nBalance after: {after:,}\nReason: {reason}\n\nSupabase will validate admin permission, currency and balance server-side."
        if QMessageBox.question(self,"Confirm token grant",prompt)==QMessageBox.StandardButton.Yes:
            self.admin_status.setText("Submitting grant to the server…")
            signature=(user.get("user_id"),currency,amount,reason)
            if getattr(self,"_admin_grant_request_signature",None)!=signature:
                self._admin_grant_request_signature=signature; self._admin_grant_request_key=str(uuid.uuid4())
            self.admin_grant_button.setEnabled(False)
            self.community.run_rpc_async("admin_grant","blendy_admin_grant_tokens",{"p_recipient":user.get("user_id"),"p_currency":currency,"p_amount":amount,"p_reason":reason,"p_idempotency_key":self._admin_grant_request_key})

    def _admin_select_listing(self,current,previous=None):
        if not current:return
        row=current.data(Qt.ItemDataRole.UserRole) or {}; self.admin_selected_listing=row
        self.admin_listing_detail.setPlainText(f"{row.get('title')} · {row.get('category')} · {row.get('file_name')}\nCreator: {row.get('creator_id')}\nSize: {int(row.get('file_size') or 0):,} bytes · SHA-256: {row.get('file_sha256')}\nRights confirmed: {row.get('ownership_confirmed')}\nStatus: {row.get('status')} · scan: {row.get('scan_status')}\n\n{row.get('description','')}")
        self.admin_listing_scan.setText("Loading trusted scanner record…")
        self.community.query_table_async("admin_scans","blendy_marketplace_scans",{"select":"file_sha256,scanner,result,report,scanned_at","listing_id":"eq."+str(row.get("id")),"file_sha256":"eq."+str(row.get("file_sha256")),"order":"scanned_at.desc","limit":"1"})

    def _admin_inspect_listing(self):
        listing=getattr(self,"admin_selected_listing",None)
        if not listing:self.admin_status.setText("Select a marketplace listing first."); return
        dest,_=QFileDialog.getSaveFileName(self,"Save quarantined file for inspection",listing.get("file_name") or "blendy-review-file","3D files (*.*)")
        if dest:
            try:self.community.download_admin_review_file(listing,dest)
            except CommunityError as exc:self.admin_status.setText(str(exc))

    def _admin_moderate_listing(self,decision):
        listing=getattr(self,"admin_selected_listing",None)
        if not listing:self.admin_status.setText("Select a marketplace listing first."); return
        question={"publish":"Publish this listing? The server will reject publication unless a recent trusted scanner result matches this file's SHA-256.","reject":"Reject this listing?","remove":"Remove this listing?"}[decision]
        if decision=="publish" and listing.get("scan_status")!="clean":
            QMessageBox.warning(self,"Trusted scan required","This file has no clean trusted server scan. A client-side checkbox or manual download cannot mark it clean."); return
        if QMessageBox.question(self,"Confirm moderation",question)!=QMessageBox.StandardButton.Yes:return
        reason,ok=QInputDialog.getText(self,"Moderation reason","Required reason (1–500 characters):")
        if ok and reason.strip():self.community.run_rpc_async("admin_moderate","blendy_admin_review_listing",{"p_listing":listing.get("id"),"p_decision":decision,"p_reason":reason.strip()})

    def _community_signin(self):
        try:self.community.sign_in(self.community_email.text(),self.community_password.text())
        except CommunityError as exc:self._community_status(str(exc))
    def _community_signup(self):
        try:self.community.sign_up(self.community_signup_email.text(),self.community_signup_password.text(),self.community_name.text())
        except CommunityError as exc:self._community_status(str(exc))
    def _community_oauth(self,provider):
        try:self.community.start_oauth(provider)
        except CommunityError as exc:self._community_status(str(exc))
    def _send_community_message(self):
        if not self.community.user:
            self.community_auth.setCurrentIndex(0); self._community_status("Sign in or create an account to chat."); return
        try:
            self.community.send_message(self.community_message.text()); self.community_message.clear()
        except CommunityError as exc:self._community_status(str(exc))
    def _add_community_item(self):
        if not self.community.user:
            self.community_auth.setCurrentIndex(0); self._community_status("Sign in or create an account to add an item."); self.community_tabs.setCurrentIndex(0); return
        dialog=QDialog(self); dialog.setWindowTitle("Add a Community item"); dialog.setMinimumWidth(440)
        layout=QVBoxLayout(dialog); title=QLineEdit(); title.setPlaceholderText("Title (up to 100 characters)"); title.setMaxLength(100); body=QTextEdit(); body.setPlaceholderText("Describe your item, preset, or resource (up to 4,000 characters)"); body.setMaximumHeight(150); status=QLabel(""); status.setObjectName("muted")
        layout.addWidget(QLabel("Title")); layout.addWidget(title); layout.addWidget(QLabel("Description")); layout.addWidget(body); layout.addWidget(status)
        buttons=QHBoxLayout(); buttons.addStretch(); cancel=QPushButton("Cancel"); cancel.clicked.connect(dialog.reject); add=QPushButton("Add item"); add.setProperty("primary",True); buttons.addWidget(cancel); buttons.addWidget(add); layout.addLayout(buttons)
        def submit():
            try:self.community.add_item(title.text(),body.toPlainText()); dialog.accept()
            except CommunityError as exc:status.setText(str(exc))
        add.clicked.connect(submit); dialog.exec()
    def _refresh_community_data(self):
        if not getattr(self,"community_page_visible",False):return
        self.community.refresh()
        self._prefetch_community_hub()

    def _prefetch_community_hub(self,force=False):
        if not self.community.cloud_configured or not self.community.user:return
        now=time.monotonic()
        if not force and now-self._community_last_prefetch<20:return
        self._community_last_prefetch=now
        # Start remote reads in background threads when the Hub opens or the
        # user signs in, so each subtab is populated before it is clicked.
        self._refresh_marketplace(); self._refresh_wallet()
    def _refresh_community_ui(self):
        if not hasattr(self,"community_chat"):return
        user=self.community.user; cloud=self.community.cloud_configured
        self.community_mode_label.setText(self.community.mode + (" · shared sign-in configured" if cloud else " · entries stay on this device"))
        if getattr(self.community,"setup_required",False) and hasattr(self,"community_service_status"):
            self._community_status("Could not load the shared Community profile. The Supabase Community setup is missing; run supabase_community_setup.sql in Supabase → SQL Editor, then sign out and sign back in. The confirmed nsncjb@gmail.com account receives Owner from this migration.")
        self.community_auth.setVisible(not bool(user)); self.community_provider_buttons.setVisible(not bool(user)); self.community_user_bar.setVisible(bool(user))
        self.community_auth_status.setVisible(bool(not user and self.community_auth_status.text()))
        if user:self.community_auth_status.clear()
        self.community_identity.setText(f"{user['display_name']}  ·  {user['email']}     {user['title']}" if user else "")
        self.community_identity.setProperty("ownerBadge", bool(user and user.get("title")=="Owner"))
        self.community_identity.style().unpolish(self.community_identity); self.community_identity.style().polish(self.community_identity)
        badge_kind=user_badge_type(user)
        badge_path=badge_asset_path(badge_kind)
        self.community_badge.setPixmap(QPixmap(str(badge_path)) if badge_path else QPixmap())
        self.community_badge.setVisible(bool(user and badge_path))
        self.community_badge.setToolTip("Blendy administrator" if badge_kind=="admin" else ("Blendy verified account" if badge_kind=="verified" else ""))
        if hasattr(self,"google_signin"):
            self.google_signin.setToolTip("Configure Supabase in Settings → Community" if not cloud else "Continue with Google")
            self.apple_signin.setToolTip("Configure Supabase in Settings → Community" if not cloud else "Continue with Apple")
        bar=self.community_chat.verticalScrollBar(); at_bottom=bar.value()>=bar.maximum()-8
        import html
        badge_sources={}
        chat_doc=self.community_chat.document(); item_doc=self.community_items_view.document()
        for kind in ("verified","admin"):
            path=badge_asset_path(kind)
            if path:
                source=f"blendybadge://{kind}"
                badge_sources[kind]=source
                image=QImage(str(path))
                chat_doc.addResource(QTextDocument.ResourceType.ImageResource,QUrl(source),image)
                item_doc.addResource(QTextDocument.ResourceType.ImageResource,QUrl(source),image)
        def badge_markup(row):
            kind=user_badge_type(row)
            source=badge_sources.get(kind)
            if not source:return ""
            label="Admin" if kind=="admin" else "Verified"
            color="#aab1bd" if kind=="admin" else "#49a6ff"
            return f"<img src='{source}' alt='{label}' width='17' height='17'/> <span style='color:{color};font-weight:bold'>{label}</span> "
        chunks=[]
        for row in self.community.messages:
            name=html.escape(str(row.get("display_name") or "Member")); email=html.escape(str(row.get("email") or "")); title=html.escape(str(row.get("title") or "Member")); body=html.escape(str(row.get("body") or "")).replace("\n","<br>")
            badge_color="#aab1bd" if user_badge_type(row)=="admin" else "#49a6ff"
            chunks.append(f"<p>{badge_markup(row)}<b>{name}</b> <span style='color:{badge_color};font-weight:bold'> {title} </span><br><small>{email} · {html.escape(str(row.get('created_at',''))[:19].replace('T',' '))}</small><br>{body}</p><hr>")
        self.community_chat.setHtml("".join(chunks) or "<p style='color:#9aa0b2'>No messages yet. Start the conversation.</p>")
        if at_bottom:bar.setValue(bar.maximum())
        cards=[]
        for row in self.community.items:
            name=html.escape(str(row.get("display_name") or "Member")); email=html.escape(str(row.get("email") or "")); title=html.escape(str(row.get("title") or "Member")); heading=html.escape(str(row.get("item_title") or "")); body=html.escape(str(row.get("body") or "")).replace("\n","<br>"); badge_color="#aab1bd" if user_badge_type(row)=="admin" else "#49a6ff"
            cards.append(f"<h3>{heading}</h3><p>{body}</p><small>{badge_markup(row)}{name} · {email} · <span style='color:{badge_color};font-weight:bold'>{title}</span> · {html.escape(str(row.get('created_at',''))[:19].replace('T',' '))}</small><hr>")
        self.community_items_view.setHtml("".join(cards) or "<p style='color:#9aa0b2'>No community items yet.</p>")
        old_id=getattr(self,"_community_last_user_id",None); new_id=(user or {}).get("id")
        self._community_last_user_id=new_id
        if new_id!=old_id:
            self.community.marketplace_purchased_ids=set()
            self._marketplace_purchase_request_key=None; self._marketplace_purchase_request_listing=None
        if not new_id and old_id:
            self.community.marketplace_items=[]
            if hasattr(self,"wallet_view"):self.wallet_view.clear()
        if new_id and new_id!=old_id and cloud:
            self._prefetch_community_hub(force=True)
        if hasattr(self,"marketplace_list"):
            selected_id=None
            current=self.marketplace_list.currentItem()
            if current:selected_id=(current.data(Qt.ItemDataRole.UserRole) or {}).get("id")
            self.marketplace_list.blockSignals(True); self.marketplace_list.clear()
            for row in self.community.marketplace_items:
                own=(row.get("creator_id")==new_id)
                price="Free" if row.get("is_free") else f"{row.get('price_amount')} {row.get('price_currency')}"
                label=f"{row.get('title','Untitled')}  ·  {price}  ·  {row.get('status','')} / {row.get('scan_status','')}"+ ("  ·  yours" if own else "")+(" · archived" if row.get("archived") else "")
                item=QListWidgetItem(label); item.setData(Qt.ItemDataRole.UserRole,row); self.marketplace_list.addItem(item)
                if row.get("id")==selected_id:self.marketplace_list.setCurrentItem(item)
            self.marketplace_list.blockSignals(False)
            if self.marketplace_list.currentItem():self._show_marketplace_selection(self.marketplace_list.currentRow())
            else:
                self.marketplace_detail.setPlainText("Sign in to browse approved listings. Your own pending uploads appear here for management.")
                self.market_buy_button.setEnabled(False); self.market_download_button.setEnabled(False); self.market_edit_button.setEnabled(False); self.market_replace_button.setEnabled(False); self.market_remove_button.setEnabled(False)

    def _blender_page(self,page):
        outer=QVBoxLayout(page); outer.setContentsMargins(0,0,0,0)
        scroll=QScrollArea(); scroll.setObjectName("pageScroll"); scroll.setWidgetResizable(True); scroll.setFrameShape(QFrame.Shape.NoFrame)
        content=QWidget(); v=self._page_layout(content,"Blender","Installations, launch configuration, and Blendy session tools.")
        scroll.setWidget(content); outer.addWidget(scroll)
        c,cv=self._card("Blender installation"); self.blender_install_combo=QComboBox(); self._populate_blender_installations(); cv.addWidget(self.blender_install_combo)
        r=QHBoxLayout(); r.addWidget(self._button("Browse for blender.exe…",self.choose_blender)); r.addWidget(self._button("Use selected installation",self._save_blender_choice,True)); cv.addLayout(r); v.addWidget(c)
        c,cv=self._card("Launch configuration"); cv.addWidget(QLabel("Optional Blender command-line arguments")); self.launch_args=QLineEdit(self.store.get("launch_args")); self.launch_args.setPlaceholderText("Example: --factory-startup"); cv.addWidget(self.launch_args); cv.addWidget(self._button("Save launch configuration",lambda:self.store.set("launch_args",self.launch_args.text().strip()))); v.addWidget(c)
        c,cv=self._card("Blendy session features"); cv.addWidget(QLabel("These features load only when Blender is started through Blendy.")); cv.addWidget(QLabel("• F1 profile settings · session-only appearance\n• Local MCP tools · controlled by Settings → MCP")); cv.addWidget(self._button("Configure MCP connection",lambda:self._show_settings_tab("MCP"))); v.addWidget(c); v.addStretch()

    def _market(self,page):
        v=self._page_layout(page,"Blendy Market","A home for Blender add-ons, scene templates, and creator-made assets.")
        grid=QGridLayout(); grid.setHorizontalSpacing(14); grid.setVerticalSpacing(14)
        cards=[
            ("Community marketplace","Browse creator listings and manage your uploads through the existing Blendy Community marketplace.","Open creator marketplace",self._open_community_marketplace),
            ("Blendy add-ons","The launcher catalog is ready for curated add-ons. No add-on feed is configured yet.",None,None),
            ("Scene templates","Future templates can be listed here once a trusted catalog is configured.",None,None),
        ]
        for i,(title,description,button,callback) in enumerate(cards):
            card,layout=self._card(title); body=QLabel(description); body.setWordWrap(True); body.setObjectName("muted"); layout.addWidget(body)
            if button:layout.addWidget(self._button(button,callback,True))
            else:
                status=QLabel("Catalog not connected"); status.setObjectName("muted"); layout.addWidget(status)
            grid.addWidget(card,i//2,i%2)
        v.addLayout(grid); v.addStretch()

    def _open_community_marketplace(self):
        self._show_page("Community")
        if hasattr(self,"community_tabs"):
            self.community_tabs.setCurrentIndex(2)

    def _news(self,page):
        v=self._page_layout(page,"Blendy News","Updates load from a JSON feed you choose in Settings → General.")
        row=QHBoxLayout(); self.news_status=QLabel("Add a public HTTPS JSON feed URL in Settings → General."); self.news_status.setObjectName("muted"); self.news_status.setWordWrap(True); row.addWidget(self.news_status,1)
        self.news_refresh_button=self._button("Refresh news",self._load_news_feed,True); row.addWidget(self.news_refresh_button); row.addWidget(self._button("News settings",lambda:self._show_settings_tab("General"))); v.addLayout(row)
        self.news_list=QListWidget(); self.news_list.setWordWrap(True); self.news_list.itemDoubleClicked.connect(self._open_news_link); v.addWidget(self.news_list,1)
        if self.store.get("news_url"):QTimer.singleShot(0,self._load_news_feed)

    def _load_news_feed(self):
        url=self.store.get("news_url").strip()
        if not url:
            if hasattr(self,"news_status"):self.news_status.setText("No JSON feed URL is set. Add one in Settings → General.")
            return
        if self.news_worker and self.news_worker.isRunning():return
        if hasattr(self,"news_status"):self.news_status.setText("Loading the news feed…")
        if hasattr(self,"news_refresh_button"):self.news_refresh_button.setEnabled(False)
        self.news_worker=NewsFeedWorker(url,self)
        self.news_worker.succeeded.connect(self._news_loaded)
        self.news_worker.failed.connect(self._news_failed)
        self.news_worker.finished.connect(lambda:setattr(self,"news_worker",None))
        self.news_worker.start()

    def _news_loaded(self,items):
        if not hasattr(self,"news_list"):return
        self.news_list.clear()
        for row in items:
            label=row["title"] + (("  ·  "+row["published"]) if row.get("published") else "")
            item=QListWidgetItem(label)
            item.setToolTip(row.get("summary", "") or row["title"])
            item.setData(Qt.ItemDataRole.UserRole, row.get("url", ""))
            self.news_list.addItem(item)
            if row.get("summary"):
                summary=QListWidgetItem("    "+row["summary"][:260])
                summary.setFlags(Qt.ItemFlag.NoItemFlags)
                self.news_list.addItem(summary)
        self.news_status.setText(f"Loaded {len(items)} news item(s). Double-click an item to open its HTTPS link." if items else "The feed loaded, but it contains no usable news items.")
        self.news_refresh_button.setEnabled(True)

    def _news_failed(self,message):
        if hasattr(self,"news_status"):self.news_status.setText(message)
        if hasattr(self,"news_refresh_button"):self.news_refresh_button.setEnabled(True)

    def _open_news_link(self,item):
        url=item.data(Qt.ItemDataRole.UserRole)
        if url:QDesktopServices.openUrl(QUrl(url))

    def _save_news_url(self):
        value=self.news_url_setting.text().strip()
        if value:
            parsed=QUrl(value)
            if not parsed.isValid() or parsed.scheme().lower()!="https" or not parsed.host():
                QMessageBox.warning(self,"News feed URL","Use a public HTTPS URL that serves JSON.")
                return
        self.store.set("news_url",value)
        if hasattr(self,"news_status"):self.news_status.setText("News feed URL saved. Refresh the News page to load it.")
        QMessageBox.information(self,"News feed saved","The feed URL is saved to this Blendy profile.")

    def _auto_update_toggled(self,enabled):
        self.store.set("blender_auto_update", "True" if enabled else "False")
        if enabled:self._check_blender_release(automatic=True)
        elif hasattr(self,"download_status"):self.download_status.setVisible(True); self.download_status.setText("Automatic update checks are off.")

    def _maybe_auto_update(self):
        if self.store.get("blender_auto_update")=="True":self._check_blender_release(automatic=True)

    def _installed_blender_version(self):
        saved=self.store.get("blender_version").strip()
        if saved:return saved
        return self._version_from_path(self.store.get("blender_path"))

    def _version_from_path(self,path):
        match=re.search(r"(?<!\d)(\d+\.\d+(?:\.\d+)?)(?!\d)",str(path or ""))
        return match.group(1) if match else ""

    def _check_blender_release(self,automatic=False):
        if self.release_check_worker and self.release_check_worker.isRunning():return
        if hasattr(self,"download_latest_button"):self.download_latest_button.setEnabled(False); self.check_updates_button.setEnabled(False)
        if hasattr(self,"download_status"):self.download_status.setVisible(True); self.download_status.setText("Checking Blender.org for the latest stable Windows build…")
        worker=BlenderReleaseCheckWorker(self); self.release_check_worker=worker
        worker.succeeded.connect(lambda release,auto=automatic:self._blender_release_checked(release,auto))
        worker.failed.connect(lambda message,auto=automatic:self._release_check_failed(message,auto))
        worker.finished.connect(lambda:setattr(self,"release_check_worker",None))
        worker.start()

    def _release_check_failed(self,message,automatic):
        if hasattr(self,"download_status"):self.download_status.setVisible(True); self.download_status.setText(message)
        self._set_download_buttons_enabled(True)
        if not automatic:QMessageBox.warning(self,"Blender update check",message)

    def _blender_release_checked(self,release,automatic):
        self._set_download_buttons_enabled(True)
        current=self._installed_blender_version()
        latest=str(release.get("version") or "")
        def version_tuple(value):
            parts=[int(part) for part in re.findall(r"\d+",value)[:3]]
            return tuple((parts+[0,0,0])[:3])
        if current and latest and version_tuple(current)>=version_tuple(latest):
            message=f"Blender {current} is up to date (latest stable: {latest})."
            if hasattr(self,"download_status"):self.download_status.setVisible(True); self.download_status.setText(message)
            if not automatic:QMessageBox.information(self,"Blender is up to date",message)
            return
        if automatic and not current:
            if hasattr(self,"download_status"):self.download_status.setVisible(True); self.download_status.setText("Auto-update is on. Choose a Blender version once before automatic version checks can compare it.")
            return
        if not automatic:
            answer=QMessageBox.question(self,"Blender update available",f"Blender {latest} is available. Download and add it to your library?")
            if answer!=QMessageBox.StandardButton.Yes:return
        self._start_blender_download(release,automatic)

    def _set_download_buttons_enabled(self,enabled):
        for name in ("download_latest_button","check_updates_button"):
            button=getattr(self,name,None)
            if button:button.setEnabled(enabled)

    def _start_blender_download(self,release=None,automatic=False):
        if self.download_worker and self.download_worker.isRunning():return
        bridge_root=Path(getattr(sys,"_MEIPASS",Path(__file__).resolve().parent))
        self.download_worker=BlenderInstallWorker(ROOT/"library",bridge_root/"blendy_blender_bridge.py",bridge_root/"blendy_ai.py",release,self)
        self._download_auto=bool(automatic)
        self.download_progress.setValue(0); self.download_progress.setVisible(True)
        self.download_status.setVisible(True); self.download_status.setText("Preparing Blender download…")
        self._set_download_buttons_enabled(False)
        self.download_worker.progress.connect(self._download_progress_changed)
        self.download_worker.succeeded.connect(self._blender_download_finished)
        self.download_worker.failed.connect(self._blender_download_failed)
        self.download_worker.finished.connect(lambda:setattr(self,"download_worker",None))
        self.download_worker.start()

    def _download_progress_changed(self,value,message):
        if hasattr(self,"download_progress"):self.download_progress.setValue(value)
        if hasattr(self,"download_status"):self.download_status.setVisible(True); self.download_status.setText(message)

    def _blender_download_finished(self,exe_path,version):
        self.store.set("blender_path",exe_path); self.store.set("blender_version",version)
        self._refresh_blender(); self._refresh_library_versions(); self.download_progress.setVisible(False); self._set_download_buttons_enabled(True)
        message=f"Blender {version} was installed in your Blendy library and is ready to launch."
        self.download_status.setVisible(True); self.download_status.setText(message)
        if not self._download_auto:QMessageBox.information(self,"Blender is ready",message)

    def _blender_download_failed(self,message):
        if hasattr(self,"download_progress"):self.download_progress.setVisible(False)
        self._set_download_buttons_enabled(True)
        if hasattr(self,"download_status"):self.download_status.setVisible(True); self.download_status.setText(message)
        if not self._download_auto:QMessageBox.warning(self,"Blender download failed",message)

    def _populate_blender_installations(self):
        if not hasattr(self,"blender_install_combo"): return
        saved=self.store.get("blender_path"); current=blender_executable(saved); found=self.detect_blenders()
        paths=list(dict.fromkeys(([str(current)] if current else []) + [str(p) for p in found if blender_executable(p)]))
        if current and str(current)!=saved:self.store.set("blender_path",str(current))
        self.blender_install_combo.clear()
        for path in paths:
            if path: self.blender_install_combo.addItem(path,path)
        if not paths:self.blender_install_combo.addItem("No Blender installation selected","")

    def _save_blender_choice(self):
        path=self.blender_install_combo.currentData()
        executable=blender_executable(path)
        if executable:self.store.set("blender_path",str(executable)); self.store.set("blender_version",self._version_from_path(str(executable))); self._refresh_blender()
        elif path:QMessageBox.warning(self,"Choose blender.exe","Select Blender's main blender.exe file, not blender-launcher.exe or the downloaded installer.")

    def _about(self,page):
        outer=QVBoxLayout(page); outer.setContentsMargins(0,0,0,0)
        scroll=QScrollArea(); scroll.setObjectName("pageScroll"); scroll.setWidgetResizable(True); scroll.setFrameShape(QFrame.Shape.NoFrame)
        content=QWidget(); v=self._page_layout(content,"About Blendy","A focused launcher for your Blender workflow.")
        scroll.setWidget(content); outer.addWidget(scroll)
        c,cv=self._card("BLENDY"); cv.addWidget(QLabel("Blendy keeps profiles, launch options, and session tools together. Its Blender integration runs only in sessions launched here.")); cv.addWidget(QLabel("Version 1.0 · Windows desktop app")); cv.addWidget(self._button("Open settings",lambda:self._show_page("Settings"))); v.addWidget(c); v.addStretch()

    def _refresh_recent_projects(self):
        if not hasattr(self,"recent_projects"):return
        self.recent_projects.clear()
        for path in json.loads(self.store.get("recent_projects") or "[]"):
            if Path(path).is_file():self.recent_projects.addItem(path)

    def choose_project(self):
        path,_=QFileDialog.getOpenFileName(self,"Open Blender project","","Blender projects (*.blend)")
        if not path:return
        projects=json.loads(self.store.get("recent_projects") or "[]")
        projects=[path]+[p for p in projects if p!=path]
        self.store.set("recent_projects",json.dumps(projects[:8])); self._refresh_recent_projects(); self.launch_blender(path)

    def _show_settings_tab(self,name):
        self._show_page("Settings")
        widget=getattr(self,"settings_pages",{}).get(name)
        if widget is not None:self.settings_tabs.setCurrentWidget(widget)
    def _profile(self,page):
        v=self._page_layout(page,"Profiles","Each profile keeps its own appearance, launch options, and settings.")
        self.profile_tabs=QTabWidget(); self._configure_tabs(self.profile_tabs); self.profile_tabs.setObjectName("profileTabs"); v.addWidget(self.profile_tabs,1)
        overview=QWidget(); overview_layout=QVBoxLayout(overview); overview_layout.setContentsMargins(8,12,8,8); overview_layout.setSpacing(16)
        row=QHBoxLayout(); self.profile_select=QComboBox()
        for prof in self.store.profiles(): self.profile_select.addItem(prof["name"],prof["id"])
        self.profile_select.setCurrentIndex(max(0,self.profile_select.findData(self.store.active_profile_id)))
        self.profile_select.currentIndexChanged.connect(self._switch_profile); row.addWidget(self.profile_select,1)
        row.addWidget(self._button("＋ New profile",self.create_profile)); row.addWidget(self._button("Delete selected",self.delete_profile)); overview_layout.addLayout(row)
        self.profile_showcase=ProfileShowcase(self.store.get("avatar_zoom")); self.avatar_lbl=self.profile_showcase.avatar; self.banner_lbl=self.profile_showcase.banner; overview_layout.addWidget(self.profile_showcase,1)
        customize=QWidget(); customize_outer=QVBoxLayout(customize); customize_outer.setContentsMargins(4,8,4,4)
        scroll=QScrollArea(); scroll.setWidgetResizable(True); scroll.setFrameShape(QFrame.Shape.NoFrame)
        content=QWidget(); body=QVBoxLayout(content); body.setContentsMargins(4,4,12,8); body.setSpacing(16); scroll.setWidget(content); customize_outer.addWidget(scroll)
        overview_layout.addWidget(self._button("✦   Customize profile",lambda:self.profile_tabs.setCurrentWidget(customize),True))
        card,cv=self._card("Profile identity"); form=QFormLayout(); self.username=QLineEdit(self.store.get("username")); self.bio=QTextEdit(self.store.get("bio")); self.bio.setFixedHeight(86)
        form.addRow("Username",self.username); form.addRow("Bio",self.bio); cv.addLayout(form)
        row=QHBoxLayout(); row.addWidget(self._button("Choose picture / GIF",lambda:self._choose_image("avatar"))); row.addWidget(self._button("Choose banner / GIF",lambda:self._choose_image("banner"))); cv.addLayout(row)
        cv.addWidget(QLabel("Base64 tools let you paste or copy an image data URL. Data stays on this PC unless you share it."))
        row=QHBoxLayout(); row.addWidget(self._button("Import avatar Base64…",lambda:self._import_profile_image_base64("avatar"))); row.addWidget(self._button("Copy avatar Base64",lambda:self._copy_profile_image_base64("avatar"))); cv.addLayout(row)
        row=QHBoxLayout(); row.addWidget(self._button("Import banner Base64…",lambda:self._import_profile_image_base64("banner"))); row.addWidget(self._button("Copy banner Base64",lambda:self._copy_profile_image_base64("banner"))); cv.addLayout(row)
        cv.addWidget(QLabel("Profile picture zoom")); self.avatar_zoom=QSlider(Qt.Orientation.Horizontal); self.avatar_zoom.setRange(100,300); self.avatar_zoom.setValue(int(self.store.get("avatar_zoom"))); self.avatar_zoom.valueChanged.connect(self._avatar_zoom_changed); cv.addWidget(self.avatar_zoom)
        self.profile_color_btn=self._button("Profile color · "+self.store.get("profile_color"),self.choose_profile_color); cv.addWidget(self.profile_color_btn)
        self.profile_effect=QComboBox(); self.profile_effect.addItems(["None","Soft glow","Pulse"]); self.profile_effect.setCurrentText(self.store.get("profile_effect") or "None"); cv.addWidget(self.profile_effect)
        cv.addWidget(self._button("Save profile",self.save_profile,True)); body.addWidget(card); body.addStretch()
        overview_scroll=QScrollArea(); overview_scroll.setObjectName("pageScroll"); overview_scroll.setWidgetResizable(True); overview_scroll.setFrameShape(QFrame.Shape.NoFrame); overview_scroll.setWidget(overview)
        self.profile_tabs.addTab(overview_scroll,"Profile")
        self.profile_tabs.addTab(customize,"Customize profile")
        self._preview_profile()

    def create_profile(self):
        name,ok=QInputDialogCompat.text(self,"Create profile","Profile name")
        if not ok:return
        self._flush_ai_autosave()
        try:self.store.create_profile(name)
        except sqlite3.IntegrityError:QMessageBox.warning(self,"Name already used","Choose another profile name."); return
        except ValueError as exc:QMessageBox.warning(self,"Profile name required",str(exc)); return
        self.store.set_active_profile(self.store.db.execute("SELECT id FROM profiles WHERE name=?",(name.strip()[:40],)).fetchone()[0]); self._reload_profile()

    def delete_profile(self):
        pid=self.profile_select.currentData()
        if not pid or pid=="main":QMessageBox.information(self,"Main profile","The original profile cannot be deleted."); return
        if QMessageBox.question(self,"Delete profile","Delete this Blendy profile and its saved settings?")!=QMessageBox.StandardButton.Yes:return
        self.store.delete_profile(pid); self._reload_profile()

    def _switch_profile(self,index):
        if index<0:return
        pid=self.profile_select.itemData(index)
        if pid and pid!=self.store.active_profile_id:
            self._flush_ai_autosave()
            if self.store.set_active_profile(pid):self._reload_profile()

    def _reload_profile(self):
        current=self.stack.currentWidget(); route=next((name for name,p in self.pages.items() if p is current),"Library")
        self._build_pages(); self.apply_theme(); self._show_page(route)
        if hasattr(self,"footer_profile_name"):self.footer_profile_name.setText(self.store.active_profile_name())
        if hasattr(self,"hero_profile_label"):self.hero_profile_label.setText(self.store.active_profile_name())
        self._apply_background()
    def _customization(self,page):
        v=self._page_layout(page,"Make it yours","Themes, color, and atmosphere — all yours, all free.")
        self.custom_tabs=QTabWidget(); self._configure_tabs(self.custom_tabs); v.addWidget(self.custom_tabs,1)
        self._theme_tab(); self._sidebar_tab(); self._color_tab(); self._background_tab(); self._blender_tab()
        for index in range(self.custom_tabs.count()):
            label=self.custom_tabs.tabText(index); content=self.custom_tabs.widget(index)
            scroll=QScrollArea(); scroll.setObjectName("pageScroll"); scroll.setWidgetResizable(True); scroll.setFrameShape(QFrame.Shape.NoFrame); scroll.setWidget(content)
            self.custom_tabs.removeTab(index); self.custom_tabs.insertTab(index,scroll,label)
    def _theme_tab(self):
        page=QWidget(); v=QVBoxLayout(page); card,cv=self._card("Launcher theme"); row=QHBoxLayout(); self.theme_select=QComboBox(); self.theme_select.addItems(["Dark","Light"]); self.theme_select.setCurrentText(self.store.get("theme")); self.theme_select.currentTextChanged.connect(self._theme_changed); row.addWidget(self.theme_select); cv.addLayout(row)
        accentrow=QHBoxLayout(); self.accent_preview=QLabel("    "); self.accent_preview.setFixedSize(44,32); accentrow.addWidget(QLabel("Accent color")); accentrow.addWidget(self.accent_preview); accentrow.addWidget(self._button("Choose accent…",self.choose_accent)); accentrow.addStretch(); cv.addLayout(accentrow)
        sidebar=QComboBox(); sidebar.addItems(["Default","Compact","Soft cards"]); sidebar.setCurrentText(self.store.get("sidebar_style")); sidebar.currentTextChanged.connect(lambda x:self.store.set("sidebar_style",x)); cv.addWidget(QLabel("Sidebar appearance")); cv.addWidget(sidebar)
        title=QLineEdit(self.store.get("window_title")); title.setPlaceholderText("Custom window title"); title.editingFinished.connect(lambda:self._save_title(title.text())); cv.addWidget(QLabel("Window title")); cv.addWidget(title)
        cv.addWidget(self._button("Apply launcher appearance",self.apply_theme,True)); v.addWidget(card); v.addStretch(); self.custom_tabs.addTab(page,"Launcher")
    def _sidebar_tab(self):
        page=QWidget(); v=QVBoxLayout(page); card,cv=self._card("Sidebar color")
        label=QLabel("Pick an accent for the active navigation item. The sidebar stays neutral so the page content remains easy to read."); label.setWordWrap(True); cv.addWidget(label)
        self.sidebar_color_preview=QLabel("SIDEBAR PREVIEW  ·  ▦  Library     ◈  Blender     ◉  Profiles")
        self.sidebar_color_preview.setAlignment(Qt.AlignmentFlag.AlignCenter); self.sidebar_color_preview.setMinimumHeight(76); self.sidebar_color_preview.setWordWrap(True); cv.addWidget(self.sidebar_color_preview)
        current=self.store.get("sidebar_color"); self.sidebar_color_label=QLabel(current or "Using the default sidebar color"); cv.addWidget(self.sidebar_color_label)
        row=QHBoxLayout(); row.addWidget(self._button("Choose sidebar color…",self.choose_sidebar_color)); row.addWidget(self._button("Use current accent",self.use_accent_for_sidebar)); row.addWidget(self._button("Reset",self.reset_sidebar_color)); cv.addLayout(row)
        v.addWidget(card); v.addStretch(); self.custom_tabs.addTab(page,"Sidebar")
    def _color_tab(self):
        page=QWidget(); row=QHBoxLayout(page); wheel=ColorWheel(self.store.get("accent")); self.wheel=wheel; row.addWidget(wheel)
        card,cv=self._card("Color controls"); self.color_preview=QLabel("LIVE PREVIEW"); self.color_preview.setObjectName("colorPreview"); self.color_preview.setAlignment(Qt.AlignmentFlag.AlignCenter); self.color_preview.setMinimumHeight(54); cv.addWidget(self.color_preview)
        self.hex_input=QLineEdit(self.store.get("accent")); self.hex_input.setMaxLength(7); cv.addWidget(QLabel("HEX")); cv.addWidget(self.hex_input)
        rgbrow=QHBoxLayout(); self.rgb_inputs=[]
        for value in QColor(self.store.get("accent")).getRgb()[:3]:
            spin=QSpinBox(); spin.setRange(0,255); spin.setValue(value); spin.valueChanged.connect(self._rgb_changed); self.rgb_inputs.append(spin); rgbrow.addWidget(spin)
        cv.addWidget(QLabel("RGB")); cv.addLayout(rgbrow)
        self.brightness=QSlider(Qt.Orientation.Horizontal); self.brightness.setRange(5,100); self.brightness.setValue(int(self.wheel.val*100)); self.brightness.valueChanged.connect(self.wheel.setBrightness); cv.addWidget(QLabel("Brightness")); cv.addWidget(self.brightness)
        self.hex_input.editingFinished.connect(self._hex_changed); self.wheel.colorChanged.connect(self._color_changed)
        save_row=QHBoxLayout(); save_row.addWidget(self._button("Save palette",self.save_palette)); save_row.addWidget(self._button("Apply",self.apply_color,True)); save_row.addWidget(self._button("Reset",self.reset_color)); cv.addLayout(save_row)
        self.palette_combo=QComboBox(); self._load_palettes(); cv.addWidget(self.palette_combo); cv.addWidget(self._button("Load saved palette",self.load_palette)); row.addWidget(card,1); self.custom_tabs.addTab(page,"Color studio")
    def _background_tab(self):
        page=QWidget(); v=QVBoxLayout(page); card,cv=self._card("Launcher background"); cv.addWidget(QLabel("Use a local image or GIF. Large or unreadable files are rejected safely.")); self.bg_path=QLabel(self.store.get("background") or "No custom background selected"); self.bg_path.setWordWrap(True); cv.addWidget(self.bg_path)
        r=QHBoxLayout(); r.addWidget(self._button("Choose image / GIF…",lambda:self._choose_image("background"))); r.addWidget(self._button("Clear background",self.clear_background)); cv.addLayout(r)
        self.cursor_path=QLabel(self.store.get("cursor") or "System cursor"); cv.addWidget(QLabel("Custom cursor (.cur, animated .ani, or image)")); cv.addWidget(self.cursor_path); cv.addWidget(self._button("Choose cursor…",self.choose_cursor)); v.addWidget(card); v.addStretch(); self.custom_tabs.addTab(page,"Background")
    def _blender_tab(self):
        page=QWidget(); v=QVBoxLayout(page); card,cv=self._card("Blender theme presets"); cv.addWidget(QLabel("Blender themes are installed only after you choose Apply. The original theme is backed up first when possible.")); self.blender_theme=QComboBox(); self.blender_theme.addItems(["Blender Dark","Blender Light"]); self.blender_theme.setCurrentText(self.store.get("blender_theme") or "Blender Dark"); cv.addWidget(self.blender_theme); cv.addWidget(self._button("Apply Blender theme…",self.apply_blender_theme,True)); cv.addWidget(self._button("Restore original theme…",self.restore_blender_theme)); v.addWidget(card); v.addStretch(); self.custom_tabs.addTab(page,"Blender")
    def _settings(self,page):
        v=self._page_layout(page,"Settings","Choose how Blendy and Blendy-launched Blender behave.")
        tabs=QTabWidget(); self._configure_tabs(tabs); self.settings_tabs=tabs; self.settings_pages={}; v.addWidget(tabs,1)
        sections={name:QWidget() for name in ("General","Appearance","Customization","Profiles","Blender","Assistant","Community","Storage","MCP")}
        for name,p in sections.items():
            pv=QVBoxLayout(p); c,cv=self._card(name)
            if name=="General":
                cv.addWidget(QLabel("Blendy starts the Blender version selected in the Library. Updates run in the background and install alongside your current copy.")); cv.addWidget(QLabel("The F1 menu and local MCP bridge load only in Blendy-launched sessions."))
                cv.addWidget(QLabel("Public news JSON feed URL (HTTPS)")); self.news_url_setting=QLineEdit(self.store.get("news_url")); self.news_url_setting.setPlaceholderText("https://example.com/blendy-news.json"); cv.addWidget(self.news_url_setting)
                cv.addWidget(self._button("Save news feed URL",self._save_news_url))
            elif name=="Appearance":
                cv.addWidget(QLabel("Desktop theme: "+self.store.get("theme"))); cv.addWidget(self._button("Open appearance settings",lambda:self._show_custom_tab(0)))
            elif name=="Customization": cv.addWidget(self._button("Open customization",lambda:self._show_page("Customization")))
            elif name=="Blender": cv.addWidget(QLabel(self.store.get("blender_path") or "No Blender executable selected")); cv.addWidget(self._button("Browse for Blender…",self.choose_blender))
            elif name=="Assistant":
                note=QLabel("Choose a provider and enter its API key. Endpoint, model, timeout, and master prompt save automatically to this profile; keys are encrypted for your Windows account. You can also use Save Assistant settings. Presets include OpenAI, Google Gemini, Anthropic Claude, DeepSeek, xAI Grok, and OpenRouter, plus compatible custom APIs. In Blender, open the 3D Viewport sidebar with N → Blendy."); note.setWordWrap(True); cv.addWidget(note)
                provider_row=QHBoxLayout(); self.ai_format_select=QComboBox()
                for label,provider_id,_format_id in API_PROVIDERS:self.ai_format_select.addItem(label,provider_id)
                selected_provider=self.store.get("ai_provider") or infer_provider_id(self.store.get("ai_api_format"),self.store.get("ai_api_endpoint"))
                selected_index=self.ai_format_select.findData(selected_provider)
                if selected_index<0:
                    selected_provider=infer_provider_id(self.store.get("ai_api_format"),self.store.get("ai_api_endpoint"))
                    selected_index=self.ai_format_select.findData(selected_provider)
                if selected_index<0:
                    selected_provider="openai"; selected_index=0
                self.ai_format_select.setCurrentIndex(max(0,selected_index)); provider_row.addWidget(self.ai_format_select,1)
                provider_row.addWidget(self._button("Use provider defaults",self.use_ai_provider_defaults)); cv.addLayout(provider_row)
                cv.addWidget(QLabel("API endpoint or base URL")); self.ai_endpoint_edit=QLineEdit(); self.ai_endpoint_edit.setPlaceholderText("Choose a provider or enter a compatible endpoint"); cv.addWidget(self.ai_endpoint_edit)
                cv.addWidget(QLabel("Model name from your provider")); self.ai_model_edit=QLineEdit(); self.ai_model_edit.setPlaceholderText("Enter a model ID enabled for this API key"); cv.addWidget(self.ai_model_edit)
                cv.addWidget(QLabel("Master prompt preset")); self.ai_master_preset=QComboBox(); self.ai_master_preset.addItem("Choose a starting point…",""); self.ai_master_preset.addItem("Cinematic scene","cinematic"); self.ai_master_preset.addItem("Low-poly asset","low_poly"); self.ai_master_preset.addItem("Product render","product"); self.ai_master_preset.addItem("Stylized diorama","diorama"); self.ai_master_preset.currentIndexChanged.connect(self._apply_ai_master_preset); cv.addWidget(self.ai_master_preset)
                cv.addWidget(QLabel("Master prompt guidance for your Blender tasks")); self.ai_master_prompt_edit=QTextEdit(); self.ai_master_prompt_edit.setPlainText(self.store.get("ai_master_prompt")); self.ai_master_prompt_edit.setPlaceholderText("Optional art direction or project rules; Blendy still limits scene edits to supported, validated operations."); self.ai_master_prompt_edit.setMaximumHeight(110); cv.addWidget(self.ai_master_prompt_edit)
                cv.addWidget(QLabel("Provider API key (encrypted autosave; leave blank to keep the saved key)")); self.ai_key_edit=QLineEdit(); self.ai_key_edit.setEchoMode(QLineEdit.EchoMode.Password); self.ai_key_edit.setPlaceholderText("Paste this provider's API key — it saves automatically"); cv.addWidget(self.ai_key_edit)
                self.ai_key_status=QLabel(); self.ai_key_status.setObjectName("muted"); self.ai_key_status.setWordWrap(True); cv.addWidget(self.ai_key_status)
                cv.addWidget(QLabel("API connection and response timeout")); self.ai_timeout_spin=QSpinBox(); self.ai_timeout_spin.setRange(10,600); self.ai_timeout_spin.setSingleStep(15); self.ai_timeout_spin.setSuffix(" seconds")
                try: timeout_value=int(self.store.get("ai_timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
                except (ValueError,TypeError): timeout_value=DEFAULT_TIMEOUT_SECONDS
                self.ai_timeout_spin.setValue(timeout_value); self.ai_timeout_spin.setToolTip("The Assistant request runs in Blender's background worker. This is the maximum wait for a connection or response read."); cv.addWidget(self.ai_timeout_spin)
                self._load_ai_provider_config(selected_provider)
                self.ai_format_select.currentIndexChanged.connect(self._assistant_provider_changed)
                self.ai_key_edit.textChanged.connect(self._assistant_status_changed)
                self.ai_endpoint_edit.textChanged.connect(self._assistant_status_changed)
                self.ai_model_edit.textChanged.connect(self._queue_ai_autosave)
                self.ai_master_prompt_edit.textChanged.connect(self._queue_ai_autosave)
                self.ai_timeout_spin.valueChanged.connect(self._queue_ai_autosave)
                row=QHBoxLayout(); row.addWidget(self._button("Save Assistant settings",self.save_ai_settings,True)); row.addWidget(self._button("Remove API key",self.remove_ai_api_key)); cv.addLayout(row)
                log_path=AI_LOG_PATH or str(ROOT/"logs"/"blendy_ai.log")
                log_note=QLabel("API diagnostics: "+log_path); log_note.setObjectName("muted"); log_note.setWordWrap(True); cv.addWidget(log_note)
                cv.addWidget(self._button("Open Assistant log",self.open_ai_log))
                usage=usage_for_today(self.store.get("blendy_ai_usage")); self.ai_usage_label=QLabel(f"Today on this profile: {usage['messages']}/{MESSAGE_LIMIT} messages · {usage['builds']}/{BUILD_LIMIT} models/animations · {usage['scenes']}/{SCENE_LIMIT} scenes"); self.ai_usage_label.setWordWrap(True); cv.addWidget(self.ai_usage_label)
                cv.addWidget(QLabel("The daily limits are local to this Blendy profile. Assistant requests return a reviewable, validated plan; Blender changes only after you choose Apply."))
            elif name=="Community":
                note=QLabel("For shared accounts, Google/Apple sign-in, and the server-verified Owner badge, create a Supabase project and apply the included supabase_community_setup.sql migration. In Supabase Authentication → Providers, configure Google and Apple with OAuth client credentials from those providers. Add http://127.0.0.1/** to Supabase's allowed redirect URLs, then enter the project URL and public key below. Owner is assigned only when the verified account email is nsncjb@gmail.com; Apple Hide My Email addresses will not match it."); note.setWordWrap(True); cv.addWidget(note)
                cv.addWidget(QLabel("Project URL is prefilled. Paste the Supabase publishable key below, then save."));
                cv.addWidget(QLabel("Supabase project URL")); self.community_url_edit=QLineEdit(self.store.get("community_supabase_url")); self.community_url_edit.setPlaceholderText("https://your-project.supabase.co"); cv.addWidget(self.community_url_edit)
                cv.addWidget(QLabel("Supabase publishable/anon key (public client key)")); self.community_key_edit=QLineEdit(self.store.get("community_supabase_key")); self.community_key_edit.setEchoMode(QLineEdit.EchoMode.Password); self.community_key_edit.setPlaceholderText("sb_publishable_… or legacy anon key"); cv.addWidget(self.community_key_edit)
                cv.addWidget(QLabel("Do not paste a service-role key here. Access is constrained by Supabase authentication and row-level security."))
                self.community_settings_status=QLabel(self.community.mode); self.community_settings_status.setObjectName("muted"); self.community_settings_status.setWordWrap(True); cv.addWidget(self.community_settings_status)
                cv.addWidget(self._button("Save Community connection",self._save_community_config,True))
                cv.addWidget(self._button("Open Community",lambda:self._show_page("Community")))
            elif name=="Profiles": cv.addWidget(QLabel(f"{len(self.store.profiles())} saved profiles")); cv.addWidget(self._button("Manage profiles",lambda:self._show_page("Profiles")))
            elif name=="Storage":
                cv.addWidget(QLabel(f"Profile database: {DB_PATH}")); cv.addWidget(self._button("Open data folder",lambda:QDesktopServices.openUrl(ROOT.as_uri()))); cv.addWidget(self._button("Reset active profile…",self.reset_all))
            elif name=="MCP":
                intro=QLabel("A local MCP endpoint is available only while Blender is running through Blendy."); intro.setWordWrap(True); cv.addWidget(intro)
                self.mcp_enabled=QCheckBox("Enable Blender MCP tools for sessions launched through Blendy"); self.mcp_enabled.setChecked(self.store.get("mcp_enabled")=="True"); self.mcp_enabled.toggled.connect(self._save_mcp_enabled); cv.addWidget(self.mcp_enabled)
                self.mcp_status=QLabel("Status: disabled"); self.mcp_status.setObjectName("muted"); self.mcp_status.setWordWrap(True); cv.addWidget(self.mcp_status)
                cv.addWidget(QLabel("Session endpoint")); self.mcp_endpoint=QLineEdit(); self.mcp_endpoint.setReadOnly(True); self.mcp_endpoint.setMinimumHeight(40); self.mcp_endpoint.setPlaceholderText("Launch Blender through Blendy to create an endpoint"); cv.addWidget(self.mcp_endpoint)
                cv.addWidget(QLabel("Session token")); self.mcp_token=QLineEdit(); self.mcp_token.setReadOnly(True); self.mcp_token.setMinimumHeight(40); self.mcp_token.setPlaceholderText("A temporary token appears while connected"); cv.addWidget(self.mcp_token)
                copy_config=self._button("Copy generic client configuration",self.copy_mcp_config); copy_config.setMinimumHeight(42); cv.addWidget(copy_config)
                permission_heading=QLabel("Tool permissions"); permission_heading.setObjectName("cardTitle"); cv.addWidget(permission_heading)
                permission_help=QLabel("Enabled tools can access this Blender session. Every scene edit still asks for your approval."); permission_help.setWordWrap(True); cv.addWidget(permission_help)
                permissions=json.loads(self.store.get("mcp_permissions") or "{}")
                self.mcp_permissions={}
                for key,label in [("scene_read","Read scene and object data"),("object_write","Create and transform objects"),("material_write","Create and assign materials"),("lighting_write","Create and edit lights"),("camera_write","Create and edit cameras"),("animation_write","Add transform keyframes")]:
                    box=QCheckBox(label); box.setChecked(bool(permissions.get(key,key=="scene_read"))); box.toggled.connect(self._save_mcp_permissions); cv.addWidget(box); self.mcp_permissions[key]=box
                cv.addWidget(QLabel("The MCP listener is loopback-only and requires a per-session bearer token. All write tools require confirmation."))
            pv.addWidget(c); pv.addStretch(); scroll=QScrollArea(); scroll.setWidgetResizable(True); scroll.setFrameShape(QFrame.Shape.NoFrame); scroll.setWidget(p); tabs.addTab(scroll,name); self.settings_pages[name]=scroll

    def _assistant_provider_configs(self):
        try:
            value=json.loads(self.store.get("ai_provider_configs") or "{}")
            return value if isinstance(value,dict) else {}
        except (ValueError,TypeError):
            return {}

    def _assistant_provider_id(self):
        return (self.ai_format_select.currentData() if hasattr(self,"ai_format_select") else self.store.get("ai_provider")) or "openai"

    def _assistant_provider_profile(self,provider_id):
        configs=self._assistant_provider_configs()
        saved=configs.get(provider_id)
        if isinstance(saved,dict):
            preset=API_PROVIDER_DEFAULTS.get(provider_id,API_PROVIDER_DEFAULTS["custom"])
            return {
                "api_format":saved.get("api_format",preset[0]),
                "endpoint":saved.get("endpoint",preset[1]),
                "model":saved.get("model",preset[2]),
                "key_enc":saved.get("key_enc","") or "",
            }
        legacy_provider=self.store.get("ai_provider") or infer_provider_id(self.store.get("ai_api_format"),self.store.get("ai_api_endpoint"))
        if provider_id==legacy_provider:
            preset=API_PROVIDER_DEFAULTS.get(provider_id,API_PROVIDER_DEFAULTS["custom"])
            return {
                "api_format":self.store.get("ai_api_format") or preset[0],
                "endpoint":self.store.get("ai_api_endpoint") or preset[1],
                "model":self.store.get("ai_model") or preset[2],
                "key_enc":self.store.get("ai_api_key_enc") or "",
            }
        api_format,endpoint,model=API_PROVIDER_DEFAULTS.get(provider_id,API_PROVIDER_DEFAULTS["custom"])
        return {"api_format":api_format,"endpoint":endpoint,"model":model,"key_enc":""}

    def _load_ai_provider_config(self,provider_id):
        draft=self._ai_provider_drafts.get(provider_id)
        profile=self._assistant_provider_profile(provider_id)
        controls=(self.ai_endpoint_edit,self.ai_model_edit,self.ai_key_edit)
        blocked=[widget.blockSignals(True) for widget in controls]
        self.ai_endpoint_edit.setText(draft.get("endpoint",profile["endpoint"]) if draft else profile["endpoint"])
        self.ai_model_edit.setText(draft.get("model",profile["model"]) if draft else profile["model"])
        self.ai_key_edit.setText(draft.get("key","") if draft else "")
        for widget,state in zip(controls,blocked):widget.blockSignals(state)
        self._ai_active_key_enc=profile["key_enc"]
        self._ai_loaded_provider=provider_id
        self._ai_key_pending_save=False
        self.ai_key_status.setText(self._assistant_key_status_text())

    def _assistant_provider_changed(self,*_):
        if not hasattr(self,"ai_endpoint_edit") or not hasattr(self,"ai_key_edit"):
            return
        old=self._ai_loaded_provider
        if old:
            self._ai_provider_drafts[old]={"endpoint":self.ai_endpoint_edit.text().strip(),"model":self.ai_model_edit.text().strip(),"key":self.ai_key_edit.text()}
            self.ai_autosave_timer.stop()
            try:
                self._persist_ai_provider_config(old,self.ai_endpoint_edit.text(),self.ai_model_edit.text(),self.ai_key_edit.text())
                self._ai_provider_drafts.pop(old,None)
            except Exception as exc:
                self.ai_key_status.setText("Could not save the previous provider settings: "+str(exc)[:160])
        provider_id=self._assistant_provider_id()
        self._load_ai_provider_config(provider_id)
        try:self._persist_ai_provider_config(provider_id,self.ai_endpoint_edit.text(),self.ai_model_edit.text(),self.ai_key_edit.text())
        except Exception as exc:self.ai_key_status.setText("Could not save provider selection: "+str(exc)[:160])

    def _assistant_status_changed(self,*_):
        if self.sender() is getattr(self,"ai_key_edit",None):
            self._ai_key_pending_save=bool(self.ai_key_edit.text().strip())
        self._queue_ai_autosave()
        if hasattr(self,"ai_key_status"):
            self.ai_key_status.setText(self._assistant_key_status_text())

    def _queue_ai_autosave(self,*_):
        if getattr(self,"_ai_loaded_provider","") and hasattr(self,"ai_autosave_timer"):
            self.ai_autosave_timer.start()

    def _persist_ai_provider_config(self,provider_id,endpoint,model,key_text):
        api_format=next((format_id for _label,pid,format_id in API_PROVIDERS if pid==provider_id),API_FORMAT_OPENAI)
        endpoint=str(endpoint).strip().rstrip("/"); model=str(model).strip(); key=str(key_text or "").strip()
        profile=self._assistant_provider_profile(provider_id); key_enc=profile["key_enc"]
        if key:
            saved_key=""
            if key_enc:
                try:saved_key=reveal_secret(key_enc)
                except Exception:saved_key=""
            if saved_key!=key:key_enc=protect_secret(key)
        configs=self._assistant_provider_configs()
        configs[provider_id]={"api_format":api_format,"endpoint":endpoint,"model":model,"key_enc":key_enc}
        values={
            "ai_provider_configs":json.dumps(configs,separators=(",",":")),
            "ai_provider":provider_id,"ai_api_format":api_format,"ai_api_endpoint":endpoint,
            "ai_model":model,"ai_api_key_enc":key_enc,
            "ai_timeout_seconds":str(self.ai_timeout_spin.value()),
            "ai_master_prompt":self.ai_master_prompt_edit.toPlainText().strip()[:4000],
        }
        self.store.set_many(values)
        self._ai_active_key_enc=key_enc
        self._ai_provider_drafts.pop(provider_id,None)
        return key_enc

    def _autosave_ai_settings(self):
        provider_id=getattr(self,"_ai_loaded_provider","")
        if not provider_id or not hasattr(self,"ai_key_edit"):return
        try:
            self._persist_ai_provider_config(provider_id,self.ai_endpoint_edit.text(),self.ai_model_edit.text(),self.ai_key_edit.text())
            self._ai_key_pending_save=False
            self.ai_key_status.setText(self._assistant_key_status_text())
        except Exception as exc:
            if hasattr(self,"ai_key_status"):self.ai_key_status.setText("Automatic API save failed: "+str(exc)[:180])

    def _flush_ai_autosave(self):
        if hasattr(self,"ai_autosave_timer") and self.ai_autosave_timer.isActive():
            self.ai_autosave_timer.stop(); self._autosave_ai_settings()

    def save_ai_settings(self):
        provider_id=self._assistant_provider_id()
        api_format=next((format_id for _label,pid,format_id in API_PROVIDERS if pid==provider_id),API_FORMAT_OPENAI)
        endpoint=self.ai_endpoint_edit.text().strip().rstrip("/"); model=self.ai_model_edit.text().strip()
        if not endpoint or not model:QMessageBox.warning(self,"Assistant settings required","Enter an API endpoint and model name."); return
        try:
            validate_api_key(endpoint,"sk-validation-only" if api_format==API_FORMAT_OPENAI and provider_id=="openai" else "configured-key",api_format)
            from blendy_ai import _provider_url
            _provider_url(endpoint,api_format,model)
        except Exception as exc:QMessageBox.warning(self,"Check API settings",str(exc)); return
        self.ai_autosave_timer.stop()
        try:
            self._persist_ai_provider_config(provider_id,endpoint,model,self.ai_key_edit.text())
            self.ai_key_edit.blockSignals(True); self.ai_key_edit.clear(); self.ai_key_edit.blockSignals(False)
        except Exception as exc:QMessageBox.warning(self,"Could not save API settings",str(exc)); return
        self._ai_key_pending_save=False
        self.ai_key_status.setText(self._assistant_key_status_text())
        QMessageBox.information(self,"Assistant settings saved","Provider, model, endpoint, and encrypted API key were saved to the active Blendy profile. Other providers keep their own settings and keys.")

    def _assistant_key_status_text(self):
        if hasattr(self,"ai_key_edit") and self.ai_key_edit.text().strip():
            if getattr(self,"_ai_key_pending_save",False):return "API key will be encrypted and saved automatically."
            return "Encrypted API key saved to this provider's profile."
        encrypted=(self._ai_active_key_enc if hasattr(self,"_ai_active_key_enc") else self.store.get("ai_api_key_enc"))
        if not encrypted:return "No API key saved for this provider yet."
        try:
            key=reveal_secret(encrypted)
            provider_id=self._assistant_provider_id() if hasattr(self,"ai_format_select") else (self.store.get("ai_provider") or "openai")
            api_format=next((format_id for _label,pid,format_id in API_PROVIDERS if pid==provider_id),self.store.get("ai_api_format") or API_FORMAT_OPENAI)
            endpoint=(self.ai_endpoint_edit.text().strip() if hasattr(self,"ai_endpoint_edit") else self.store.get("ai_api_endpoint"))
            validate_api_key(endpoint,key,api_format)
        except Exception as exc:
            return str(exc)
        return "Encrypted API key saved for this provider on this Windows account."

    def use_ai_provider_defaults(self):
        provider_id=self._assistant_provider_id()
        _api_format,endpoint,model=API_PROVIDER_DEFAULTS.get(provider_id,API_PROVIDER_DEFAULTS["custom"])
        self.ai_endpoint_edit.setText(endpoint); self.ai_model_edit.setText(model)
        if hasattr(self,"ai_key_status"):self.ai_key_status.setText(self._assistant_key_status_text())

    def open_ai_log(self):
        path=Path(AI_LOG_PATH) if AI_LOG_PATH else ROOT/"logs"/"blendy_ai.log"
        target=path if path.is_file() else path.parent
        target.mkdir(parents=True,exist_ok=True)
        QDesktopServices.openUrl(target.as_uri())

    def _apply_ai_master_preset(self,index):
        key=self.ai_master_preset.itemData(index)
        if key in MASTER_PROMPTS:self.ai_master_prompt_edit.setPlainText(MASTER_PROMPTS[key])

    def _save_community_config(self):
        url=self.community_url_edit.text().strip().rstrip("/")
        key=self.community_key_edit.text().strip()
        if url and not (url.startswith("https://") or url.startswith("http://127.0.0.1") or url.startswith("http://localhost")):
            QMessageBox.warning(self,"Invalid Supabase URL","Use an https:// project URL (localhost is allowed for local development).")
            return
        if bool(url)!=bool(key):
            QMessageBox.warning(self,"Incomplete Supabase settings","Enter both the project URL and publishable/anon key, or clear both to use local mode.")
            return
        if self.community.user:
            QMessageBox.information(self,"Sign out first","Sign out in Community before changing its authentication connection.")
            return
        self.store.set("community_supabase_url",url); self.store.set("community_supabase_key",key)
        if hasattr(self,"community_settings_status"):self.community_settings_status.setText("Connection saved · "+self.community.mode)
        if hasattr(self,"community_mode_label"):self.community_mode_label.setText(self.community.mode)
        self.community.refresh()

    def remove_ai_api_key(self):
        self.ai_autosave_timer.stop()
        self.ai_key_edit.blockSignals(True); self.ai_key_edit.clear(); self.ai_key_edit.blockSignals(False)
        self._ai_key_pending_save=False
        provider_id=self._assistant_provider_id()
        configs=self._assistant_provider_configs()
        profile=self._assistant_provider_profile(provider_id)
        profile["key_enc"]=""
        configs[provider_id]=profile
        self.store.set("ai_provider_configs",json.dumps(configs,separators=(",",":")))
        if provider_id==(self.store.get("ai_provider") or infer_provider_id(self.store.get("ai_api_format"),self.store.get("ai_api_endpoint"))):
            self.store.set("ai_api_key_enc","")
        self._ai_active_key_enc=""; self._ai_provider_drafts.get(provider_id,{}).pop("key",None)
        self.ai_key_status.setText(self._assistant_key_status_text())

    def _save_mcp_enabled(self,value):
        self.store.set("mcp_enabled",str(bool(value)))
        if not value and self.mcp_manager:
            self.mcp_manager.stop(); self.mcp_manager=None; self._refresh_mcp_status()

    def _save_mcp_permissions(self,*_):
        if hasattr(self,"mcp_permissions"):
            saved={k:v.isChecked() for k,v in self.mcp_permissions.items()}; self.store.set("mcp_permissions",json.dumps(saved))
            if self.mcp_manager:self.mcp_manager.permissions=saved

    def copy_mcp_config(self):
        if not getattr(self,"mcp_manager",None) or not self.mcp_manager.running:
            QMessageBox.information(self,"MCP is not connected","Launch Blender through Blendy with MCP enabled to create a session endpoint."); return
        config={"mcpServers":{"blendy":{"type":"http","url":self.mcp_manager.endpoint,"headers":{"Authorization":"Bearer "+self.mcp_manager.token}}}}
        QApplication.clipboard().setText(json.dumps(config,indent=2)); QMessageBox.information(self,"Configuration copied","Paste the generic Streamable HTTP configuration into your compatible AI client's MCP settings.")

    def _show_mcp_approval(self,description,event,result):
        try:result["approved"]=QMessageBox.question(self,"Allow Blender edit?",description+"\n\nThis tool will modify the active Blender scene.",QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No)==QMessageBox.StandardButton.Yes
        finally:event.set()

    def _request_mcp_approval(self,name,args):
        event=threading.Event(); result={}
        description=f"AI tool: {name}\nArguments: {json.dumps(args,ensure_ascii=False)[:700]}"
        self.mcpApprovalRequested.emit(description,event,result)
        return event.wait(90) and bool(result.get("approved"))

    def _refresh_mcp_status(self):
        if hasattr(self,"ai_usage_label"):
            usage=usage_for_today(self.store.get("blendy_ai_usage"))
            self.ai_usage_label.setText(f"Today on this profile: {usage['messages']}/{MESSAGE_LIMIT} messages · {usage['builds']}/{BUILD_LIMIT} models/animations · {usage['scenes']}/{SCENE_LIMIT} scenes")
        active=self.store.db.execute("SELECT value FROM app_meta WHERE key='active_profile'").fetchone()
        if active and active[0]!=self.store.active_profile_id and self.store.set_active_profile(active[0]):
            self._reload_profile()
        manager=self.mcp_manager
        if not manager or not manager.running:
            if hasattr(self,"mcp_status"):self.mcp_status.setText("Status: disabled — launch Blender through Blendy to connect")
            return
        try:manager.permissions=json.loads(self.store.get("mcp_permissions") or "{}")
        except ValueError:manager.permissions={"scene_read":True}
        connected=manager.is_connected()
        if hasattr(self,"mcp_status"):
            self.mcp_status.setText("Status: Blender connected · loopback MCP ready" if connected else "Status: MCP endpoint ready · waiting for Blender session")
            self.mcp_endpoint.setText(manager.endpoint); self.mcp_token.setText(manager.token)

    def _show_page(self,name):
        if name=="Home":name="Library"
        if name not in self.pages:return
        self.community_page_visible = name=="Community"
        target=self.pages[name]
        # Switch pages atomically. Fading a translucent page over the previous
        # one made Marketplace and Community content appear on top of each other.
        animation=getattr(self,"page_animation",None)
        if animation is not None:animation.stop()
        for page in self.pages.values():
            if page.graphicsEffect() is not None:page.setGraphicsEffect(None)
        self.stack.setCurrentWidget(target)
        if hasattr(self,"background_label"):
            self.background_label.setVisible(name=="Library" and bool(self.store.get("background")))
            self.background_label.lower()
        for route,button in getattr(self,"primary_nav_buttons",{}).items():button.setChecked(name==route)
        for route,button in getattr(self,"sidebar_nav_buttons",{}).items():button.setChecked(name==route)
        self._refresh_page_data(name)
    def _refresh_page_data(self,name):
        """Refresh live data when a destination is opened, preserving its form state."""
        if name=="Library":
            self._refresh_blender(); self._refresh_recent_projects()
        elif name=="Blender":
            self._populate_blender_installations(); self._refresh_blender()
        elif name=="Community":
            self._refresh_community_data()
        elif name=="Market":
            if self.community.user:self._refresh_marketplace()
        elif name=="News":
            self._load_news_feed()
        elif name=="Profiles":
            if hasattr(self,"profile_short"):
                self.profile_short.setText(f"◉   {self.store.get('username')}\n      Creative profile")
            if hasattr(self,"profile_select"):
                active=self.store.active_profile_id
                self.profile_select.blockSignals(True); self.profile_select.clear()
                for profile in self.store.profiles():self.profile_select.addItem(profile["name"],profile["id"])
                index=self.profile_select.findData(active)
                if index>=0:self.profile_select.setCurrentIndex(index)
                self.profile_select.blockSignals(False)
    def _show_custom_tab(self,i): self._show_page("Customization"); self.custom_tabs.setCurrentIndex(i)
    def _toggle_maximize(self): self.showNormal() if self.isMaximized() else self.showMaximized()
    def _save_title(self,title):
        title=title.strip()[:64] or "Blendy"; self.store.set("window_title",title); self.setWindowTitle(title)
    def _theme_changed(self,value): self.store.set("theme",value); self.apply_theme()
    def choose_accent(self):
        color=QColorDialog.getColor(QColor(self.store.get("accent")),self,"Choose accent color")
        if color.isValid(): self.wheel.setColor(color); self.apply_color()
    def choose_sidebar_color(self):
        initial=self.store.get("sidebar_color") or self.store.get("accent")
        color=QColorDialog.getColor(QColor(initial),self,"Choose sidebar color")
        if color.isValid():self.store.set("sidebar_color",color.name()); self.sidebar_color_label.setText(color.name()); self.apply_theme()
    def use_accent_for_sidebar(self):
        color=self.store.get("accent"); self.store.set("sidebar_color",color); self.sidebar_color_label.setText(color+" · current accent"); self.apply_theme()
    def reset_sidebar_color(self):
        self.store.set("sidebar_color",""); self.sidebar_color_label.setText("Using the default sidebar color"); self.apply_theme()
    def apply_theme(self):
        theme=self.store.get("theme"); accent=self.store.get("accent"); light=theme=="Light"
        base="#eef0f3" if light else "#1c1d21"; panel="#ffffff" if light else "#202126"; card="#ffffff" if light else "#27292f"; surface="#f3f4f6" if light else "#303239"; text="#24262b" if light else "#f4f4f5"; muted="#737780" if light else "#a3a5ab"; border="#dfe1e5" if light else "#393b42"
        compact=self.store.get("sidebar_style")=="Compact"
        sidebar_color=self.store.get("sidebar_color") or accent
        sidebar_rgb=QColor(sidebar_color)
        sidebar_luminance=.2126*sidebar_rgb.redF()+.7152*sidebar_rgb.greenF()+.0722*sidebar_rgb.blueF()
        sidebar_selected=sidebar_rgb.darker(155 if sidebar_luminance<.52 else 120).name()
        sidebar_selected_text="#ffffff" if QColor(sidebar_selected).lightnessF()<.55 else "#202126"
        sidebar_muted=muted
        self.setStyleSheet(f"""
        QWidget#window {{background:{base};color:{text};font-family:'Segoe UI';font-size:14px}}
        QWidget#page {{background:transparent;color:{text};font-family:'Segoe UI';font-size:14px}}
        QDialog,QMessageBox,QInputDialog {{background:{base};color:{text};font-family:'Segoe UI';font-size:14px}}
        QLabel {{color:{text}}} QLabel#muted {{color:{muted}}}
        QFrame#pageScroll {{background:transparent;border:0}}
        QFrame#profileShowcase {{background:{card};border:1px solid {border};border-radius:18px}}
        QFrame#header {{background:#17181b;border-bottom:1px solid {border}}}
        QLabel#brand {{font-size:14px;font-weight:900;letter-spacing:1.6px;color:{accent}}}
        QLabel#headerTitle {{font-size:12px;font-weight:550;color:{muted}}}
        QLabel#muted {{color:{muted}}} QLabel#eyebrow {{font-size:10px;font-weight:800;letter-spacing:1.7px;color:{accent}}}
        QLabel#pageTitle {{font-size:28px;font-weight:800;color:{text}}} QLabel#pageSubtitle {{font-size:13px;color:{muted}}}
        QLabel#cardTitle {{font-size:15px;font-weight:750;color:{text}}}
        QLabel[ownerBadge="true"] {{background:#35265b;color:#d8c3ff;border:1px solid #8a5cff;border-radius:9px;padding:7px 10px;font-weight:800}}
        QFrame#sidebar {{background:{panel};color:{text};border:1px solid {border};border-radius:18px}}
        QFrame#rightContent {{background:{base};border:1px solid {border};border-left:0;border-top-right-radius:14px;border-bottom-right-radius:14px}}
        QFrame#workspaceToolbar {{background:{base};border:0;border-top-right-radius:14px;border-bottom:1px solid {border}}}
        QFrame#launchFooter {{background:#17181b;border:0;border-top:1px solid {border};border-bottom-right-radius:14px}}
        QFrame#sidebarSeparator {{background:{border};border:0;margin:6px 3px}}
        QFrame#card {{background:{card};border:1px solid {border};border-radius:14px}}
        QFrame#versionCard {{background:{card};border:1px solid {border};border-radius:13px}}
        QFrame#versionCard:hover {{border-color:{accent}}}
        QFrame#downloadCard {{background:{card};border:1px solid {border};border-radius:14px}}
        QFrame#launchBar {{background:{card};border:1px solid {accent};border-radius:14px}}
        QFrame#hero {{background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0,{accent},stop:0.58,#7042c8,stop:1,#282d5c);border:1px solid rgba(255,255,255,35);border-radius:24px}}
        QLabel#heroEyebrow {{font-size:10px;font-weight:850;letter-spacing:2px;color:#eadfff}}
        QLabel#heroTitle {{font-size:36px;font-weight:850;color:white;letter-spacing:0.2px}}
        QLabel#heroSubtitle {{font-size:14px;color:#eee8ff}}
        QLabel#heroStatus {{background:rgba(11,14,24,75);border:1px solid rgba(255,255,255,40);border-radius:10px;padding:9px 11px;color:#ffffff;font-size:13px;font-weight:650}}
        QFrame#heroDetails {{background:rgba(11,14,24,105);border:1px solid rgba(255,255,255,52);border-radius:17px}}
        QLabel#heroDetailHeading {{font-size:10px;font-weight:850;letter-spacing:1.5px;color:#e9ddff}}
        QLabel#heroDetailLabel {{font-size:9px;font-weight:750;letter-spacing:1.2px;color:#d7c9f3}}
        QLabel#heroDetailValue {{font-size:16px;font-weight:750;color:white}}
        QLabel#heroDetailPath {{font-size:12px;color:#f2edff}}
        QFrame#heroDivider {{background:rgba(255,255,255,64);border:0}}
        QLabel#sidebarLogo {{background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0,{accent},stop:1,#397dda);border-radius:13px}}
        QLabel#sidebarBrand {{font-size:18px;font-weight:850;color:{text}}}
        QLabel#sidebarCaption {{font-size:8px;font-weight:800;letter-spacing:1.15px;color:{muted}}}
        QLabel#sidebarSection {{color:{muted};font-size:9px;font-weight:850;letter-spacing:1.4px;padding:10px 9px 3px}}
        QPushButton#sidebarNav {{background:transparent;border:1px solid transparent;text-align:left;padding:7px 10px;border-radius:11px;color:{sidebar_muted};font-size:12px;font-weight:650;min-height:22px}}
        QPushButton#sidebarNav:hover {{background:{surface};color:{text};border-color:{border}}}
        QPushButton#sidebarNav:checked {{background:{sidebar_selected};border:1px solid {sidebar_selected};border-left:3px solid {sidebar_color};color:{sidebar_selected_text};font-weight:800}}
        QLabel#profileCard {{background:{surface};border:1px solid {border};border-radius:12px;padding:9px 10px;color:{text};font-weight:650;font-size:11px}}
        QPushButton#accountButton {{background:transparent;border:1px solid {border};text-align:left;padding:7px 10px;border-radius:10px;color:{sidebar_muted};font-size:11px;font-weight:650;min-height:20px}}
        QPushButton#accountButton:hover {{background:{surface};color:{text};border-color:{accent}}}
        QLabel#sidebarFooter {{color:{muted};font-size:10px;font-weight:750;letter-spacing:1.4px;padding:8px 4px}}
        QPushButton#sidebarUtility {{background:transparent;border:0;text-align:left;padding:7px 8px;border-radius:8px;color:{sidebar_muted};font-size:12px;min-height:17px}}
        QPushButton#sidebarUtility:hover {{background:{surface};color:{text}}}
        QPushButton#primaryTab {{background:transparent;border:0;border-bottom:2px solid transparent;border-radius:0;padding:8px 10px;color:{muted};font-weight:550;min-height:24px}}
        QPushButton#primaryTab:hover {{color:{text};background:transparent}}
        QPushButton#primaryTab:checked {{color:{text};border-bottom:2px solid {accent};font-weight:750}}
        QLineEdit#globalSearch {{background:{panel};border:1px solid {border};border-radius:8px;padding:7px 10px;min-height:18px}}
        QLabel#sectionHeading {{font-size:9px;font-weight:850;letter-spacing:1.4px;color:{muted}}}
        QLabel#sectionTitle {{font-size:17px;font-weight:750;color:{text};padding-top:2px}}
        QLabel#blenderMark {{background:#ed7d28;color:white;border:0;border-radius:20px;font-size:20px;font-weight:850}}
        QLabel#versionTitle {{font-size:13px;font-weight:750;color:{text}}}
        QLabel#versionStatus {{color:#53bd79;font-size:11px;font-weight:650}}
        QLabel#versionStatusCurrent {{color:#53bd79;font-size:11px;font-weight:750}}
        QLabel#addVersionIcon {{background:{surface};color:{accent};border:1px solid {border};border-radius:21px;font-size:25px;font-weight:400}}
        QLabel#emptyVersions {{background:{card};border:1px dashed {border};border-radius:12px;padding:16px;color:{muted}}}
        QPushButton#versionMenuButton {{padding:5px;border-radius:8px;font-size:17px;min-height:28px}}
        QPushButton#addVersionPlus {{background:{surface};color:{text};border:1px solid {border};border-radius:8px;padding:4px;font-size:23px;font-weight:400;min-height:28px}}
        QPushButton#addVersionPlus:hover {{border-color:{accent};color:{accent}}}
        QLabel#footerAvatar {{background:{surface};color:{accent};border:1px solid {border};border-radius:17px;font-size:15px;font-weight:800}}
        QLabel#footerProfileName {{font-size:12px;font-weight:750;color:{text}}}
        QLabel#footerProfileHint {{font-size:10px;color:{muted}}}
        QLabel#blenderAppIcon {{background:transparent;border:0}}
        QLabel#footerDivider {{background:{border};border:0}}
        QLabel#footerStatus {{color:#55c681;font-size:9px;font-weight:850;letter-spacing:1px;padding:0 6px}}
        QComboBox#footerVersionCombo {{background:#222329;color:{text};border:1px solid {border};border-radius:9px;padding:6px 10px;min-height:22px;font-size:11px;font-weight:650}}
        QComboBox#footerVersionCombo::drop-down {{width:26px;border:0;background:{surface}}}
        QPushButton#launchButton[primary="true"] {{background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0,#2786d4,stop:1,#3977db);color:white;border:0;border-radius:22px;padding:12px 22px;font-size:14px;font-weight:800}}
        QPushButton#launchButton[primary="true"]:hover {{background:#4897e8}}
        QPushButton {{background:{card};color:{text};border:1px solid {border};padding:11px 16px;border-radius:12px;font-weight:650;min-height:20px}}
        QPushButton:hover {{background:{surface};border-color:{accent};color:{text}}} QPushButton:pressed {{background:{panel};padding-top:12px}}
        QPushButton:focus {{border:1px solid {accent}}} QPushButton:disabled {{background:{panel};color:{muted};border-color:{border}}}
        QPushButton[primary="true"] {{background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0,{accent},stop:1,#9c55e5);color:white;border:0;padding:13px 18px;font-size:15px;font-weight:750}}
        QPushButton[primary="true"]:hover {{background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0,{accent},stop:1,#ad68ee);color:white}}
        QPushButton#windowControl {{background:transparent;border:0;padding:2px;font-size:17px;min-height:24px}}
        QPushButton#windowControl:hover {{background:{surface};color:{accent}}}
        QPushButton#headerProfile {{background:{surface};border:1px solid {border};border-radius:17px;padding:8px 14px;font-weight:700}}
        QLineEdit,QTextEdit,QComboBox,QSpinBox {{background:{panel};color:{text};border:1px solid {border};border-radius:11px;padding:10px;selection-background-color:{accent}}}
        QLineEdit:focus,QTextEdit:focus,QComboBox:focus,QSpinBox:focus {{border:1px solid {accent}}}
        QLineEdit:disabled,QTextEdit:disabled,QComboBox:disabled,QSpinBox:disabled {{color:{muted};background:{base}}}
        QComboBox::drop-down {{width:28px;border:0;border-left:1px solid {border};border-top-right-radius:10px;border-bottom-right-radius:10px;background:{surface}}}
        QComboBox QAbstractItemView {{background:{panel};color:{text};border:1px solid {border};selection-background-color:{accent};outline:0;padding:4px}}
        QLineEdit {{min-height:20px}} QTextEdit {{padding:12px;line-height:1.4}}
        QGroupBox {{border:1px solid {border};border-radius:14px;margin-top:12px;padding:16px 12px 12px;font-weight:700}}
        QGroupBox::title {{subcontrol-origin:margin;left:12px;padding:0 5px;color:{muted}}}
        QListWidget {{background:{panel};border:1px solid {border};border-radius:13px;padding:6px}}
        QListWidget::item {{padding:10px;border-radius:9px;margin:1px}} QListWidget::item:hover {{background:{surface}}} QListWidget::item:selected {{background:{accent};color:white}}
        QTableWidget,QTableView {{background:{panel};color:{text};alternate-background-color:{surface};gridline-color:{border};border:1px solid {border};border-radius:12px;selection-background-color:{accent}}}
        QHeaderView::section {{background:{surface};color:{muted};border:0;border-bottom:1px solid {border};padding:9px;font-weight:700}}
        QTabWidget::pane {{border:1px solid {border};border-radius:13px;background:{card};top:-1px}}
        QTabBar::tab {{padding:9px 13px;margin:3px 4px;min-width:76px;max-width:155px;min-height:31px;border:1px solid transparent;border-radius:10px;background:{panel};color:{muted};font-weight:650}}
        QTabBar::tab:hover {{background:{surface};color:{text};border-color:{border}}} QTabBar::tab:selected {{background:{accent};color:white;border-color:{accent}}}
        QTabBar QToolButton {{min-width:25px;min-height:25px;margin:2px;padding:0 3px;border:1px solid {border};border-radius:7px;background:{panel};color:{text}}}
        QTabBar QToolButton:hover {{background:{surface};border-color:{accent}}}
        QCheckBox {{spacing:9px;padding:4px 1px}} QCheckBox::indicator {{width:18px;height:18px;border:1px solid {border};border-radius:5px;background:{panel}}}
        QCheckBox::indicator:checked {{background:{accent};border-color:{accent}}}
        QSlider::groove:horizontal {{height:6px;background:{panel};border-radius:3px}} QSlider::handle:horizontal {{background:{accent};width:16px;margin:-5px 0;border-radius:8px}}
        QProgressBar {{background:{panel};color:{text};border:1px solid {border};border-radius:8px;text-align:center;min-height:17px}}
        QProgressBar::chunk {{background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0,{accent},stop:1,#9c55e5);border-radius:7px}}
        QScrollBar:vertical {{width:9px;background:transparent;margin:3px}}
        QScrollBar::handle:vertical {{background:{border};border-radius:4px;min-height:30px}}
        QScrollBar::handle:vertical:hover {{background:{muted}}} QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical {{height:0}}
        QScrollBar:horizontal {{height:9px;background:transparent;margin:3px}}
        QScrollBar::handle:horizontal {{background:{border};border-radius:4px;min-width:30px}}
        QScrollBar::handle:horizontal:hover {{background:{muted}}} QScrollBar::add-line:horizontal,QScrollBar::sub-line:horizontal {{width:0}}
        QMenu {{background:{panel};color:{text};border:1px solid {border};border-radius:10px;padding:5px}}
        QMenu::item {{padding:8px 26px;border-radius:6px}} QMenu::item:selected {{background:{accent};color:white}}
        QToolTip {{background:{panel};color:{text};border:1px solid {border};padding:6px 8px;border-radius:7px}}
        QLabel#colorPreview {{background:{accent};color:white;border-radius:12px;font-weight:700;letter-spacing:1px}}
        QLabel#dropPreview,QLabel#bannerPreview {{background:{panel};border:1px dashed {border};border-radius:12px;padding:12px}}
        """)
        self.accent_preview.setStyleSheet(f"background:{accent};border-radius:8px")
        if hasattr(self,"sidebar_color_preview"):
            preview_text="#20202a" if sidebar_luminance>.45 else "#ffffff"
            self.sidebar_color_preview.setStyleSheet(f"background:{sidebar_color};color:{preview_text};border:1px solid {border};border-radius:12px;font-weight:700")
        self.profile_showcase.name.setText(self.store.get("username"))
        self.profile_showcase.bio.setText(self.store.get("bio"))
        self.profile_short.setText(f"◉   {self.store.get('username')}\n      Creative profile")
        self._update_profile_effect()
    def _color_changed(self,c):
        self.color_preview.setStyleSheet(f"background:{c.name()};color:white;border-radius:12px;font-weight:700"); self.hex_input.blockSignals(True); self.hex_input.setText(c.name()); self.hex_input.blockSignals(False)
        for s,v in zip(self.rgb_inputs,c.getRgb()[:3]): s.blockSignals(True); s.setValue(v); s.blockSignals(False)
    def _hex_changed(self):
        c=QColor(self.hex_input.text().strip())
        if c.isValid(): self.wheel.setColor(c)
        else: self.hex_input.setText(self.wheel.color.name())
    def _rgb_changed(self): self.wheel.setColor(QColor(*(s.value() for s in self.rgb_inputs)))
    def apply_color(self): self.store.set("accent",self.wheel.color.name()); self.apply_theme()
    def reset_color(self): self.wheel.setColor(QColor(DEFAULTS["accent"])); self.apply_color()
    def save_palette(self):
        name,ok=QInputDialogCompat.text(self,"Save palette","Palette name")
        if ok and name.strip(): self.store.save_palette(name.strip(),[self.wheel.color.name()]); self._load_palettes()
    def _load_palettes(self):
        if not hasattr(self,"palette_combo"): return
        self.palette_combo.clear(); self.palette_combo.addItem("Saved palettes…")
        for name,_ in self.store.palettes(): self.palette_combo.addItem(name)
    def load_palette(self):
        name=self.palette_combo.currentText()
        for n,colors in self.store.palettes():
            if n==name:
                vals=json.loads(colors)
                if vals:self.wheel.setColor(QColor(vals[0]))
                return
    def _choose_image(self,key):
        path,_=QFileDialog.getOpenFileName(self,"Choose image or GIF","","Images (*.png *.jpg *.jpeg *.webp *.bmp *.gif)")
        if not path:return
        if not valid_image(path): QMessageBox.warning(self,"Image not supported","Choose a readable image or GIF under 60 megapixels."); return
        dest=ASSETS/(key+Path(path).suffix.lower())
        try: shutil.copy2(path,dest)
        except OSError as e: QMessageBox.warning(self,"Could not save image",str(e)); return
        self.store.set(key,str(dest))
        if key=="background": self.bg_path.setText(str(dest)); self._apply_background()
        else:self._preview_profile()
    def _copy_profile_image_base64(self,key):
        path=self.store.get(key)
        if not path or not Path(path).is_file():
            QMessageBox.information(self,"No profile image",f"Choose a {key} image first."); return
        try:
            data_url=image_file_to_data_url(path)
        except ValueError as exc:
            QMessageBox.warning(self,"Could not encode image",str(exc)); return
        QApplication.clipboard().setText(data_url)
        size_kib=(Path(path).stat().st_size+1023)//1024
        QMessageBox.information(self,"Base64 copied",f"The {key} image data URL ({size_kib:,} KiB before encoding) was copied to the clipboard.")
    def _import_profile_image_base64(self,key):
        dialog=QDialog(self); dialog.setWindowTitle(f"Import {key} from Base64"); dialog.setMinimumSize(680,500)
        layout=QVBoxLayout(dialog)
        note=QLabel("Paste a data URL (data:image/png;base64,…) or plain Base64 image text. Supported formats: PNG, JPEG, WebP, BMP, and GIF. Maximum decoded size: 8 MB.")
        note.setWordWrap(True); layout.addWidget(note)
        editor=QTextEdit(); editor.setAcceptRichText(False); editor.setPlaceholderText("data:image/png;base64,iVBORw0KGgo…"); layout.addWidget(editor,1)
        buttons=QHBoxLayout(); buttons.addStretch()
        cancel=QPushButton("Cancel"); cancel.clicked.connect(dialog.reject); buttons.addWidget(cancel)
        import_button=QPushButton("Import image"); import_button.setProperty("primary",True); import_button.clicked.connect(dialog.accept); buttons.addWidget(import_button)
        layout.addLayout(buttons)
        if dialog.exec()!=QDialog.DialogCode.Accepted:return
        try:
            image_bytes,suffix=image_data_url_to_bytes(editor.toPlainText())
            dest=ASSETS/f"{key}_{uuid.uuid4().hex}{suffix}"
            dest.write_bytes(image_bytes)
        except (ValueError,OSError) as exc:
            QMessageBox.warning(self,"Image import failed",str(exc)); return
        self.store.set(key,str(dest)); self._preview_profile()
        QMessageBox.information(self,"Image imported",f"The {key} image was saved to this Blendy profile.")
    def _preview_profile(self):
        if not hasattr(self,"avatar_lbl"):return
        self.avatar_lbl.setZoom(int(self.store.get("avatar_zoom"))); self.avatar_lbl.setSource(self.store.get("avatar"))
        banner=self.store.get("banner")
        self.banner_lbl.setBanner(banner if banner and valid_image(banner) else "")
        self.profile_short.setText(f"◉   {self.store.get('username')}\n      Creative profile")
    def _avatar_zoom_changed(self,value):
        self.avatar_lbl.setZoom(value); self.store.set("avatar_zoom",value)
    def save_profile(self):
        name=self.username.text().strip()[:40]
        if not name: QMessageBox.warning(self,"Username required","Enter a username before saving."); return
        self.store.set("username",name); self.store.rename_active_profile(name); self.store.set("bio",self.bio.toPlainText()[:400]); self.store.set("profile_effect",self.profile_effect.currentText()); self._preview_profile()
        if hasattr(self,"footer_profile_name"):self.footer_profile_name.setText(name)
        if hasattr(self,"home_profile"):self.home_profile.setText(name)
        if hasattr(self,"hero_profile_label"):self.hero_profile_label.setText(name)
        if hasattr(self,"profile_select"):self.profile_select.setItemText(self.profile_select.currentIndex(),name)
        self._update_profile_effect()
        QMessageBox.information(self,"Profile saved","Your profile has been saved on this device.")
    def _update_profile_effect(self):
        if not hasattr(self,"profile_short"): return
        effect=self.store.get("profile_effect"); color=self.store.get("profile_color")
        if effect=="Pulse" and hasattr(self,"profile_pulse_timer"): self.profile_pulse_timer.start()
        else:
            if hasattr(self,"profile_pulse_timer"): self.profile_pulse_timer.stop()
            self.profile_short.setStyleSheet(f"border:1px solid {color};border-radius:12px;padding:14px" if effect=="Soft glow" else "")
    def _pulse_profile(self):
        self.profile_pulse_on=not self.profile_pulse_on; width=2 if self.profile_pulse_on else 1
        self.profile_short.setStyleSheet(f"border:{width}px solid {self.store.get('profile_color')};border-radius:12px;padding:14px")
    def choose_profile_color(self):
        color=QColorDialog.getColor(QColor(self.store.get("profile_color")),self,"Choose profile color")
        if color.isValid():
            self.store.set("profile_color",color.name()); self.profile_color_btn.setText("Profile color · "+color.name())
    def _apply_background(self):
        path=self.store.get("background")
        old=getattr(self,"background_movie",None)
        if old: old.stop(); self.background_movie=None
        self.background_label.clear()
        if path and valid_image(path):
            if Path(path).suffix.lower()==".gif":
                self.background_movie=QMovie(path); self.background_movie.setScaledSize(self.shell.size()); self.background_label.setMovie(self.background_movie); self.background_movie.start()
            else:self.background_label.setPixmap(QPixmap(path))
        self.background_label.setGeometry(self.shell.rect()); self.background_label.lower()
        current=next((name for name,page in self.pages.items() if page is self.stack.currentWidget()),"Library") if hasattr(self,"stack") else "Library"
        self.background_label.setVisible(bool(path) and current=="Library")
    def resizeEvent(self,event):
        super().resizeEvent(event)
        if hasattr(self,"background_label"):
            self.background_label.setGeometry(self.shell.rect())
            if getattr(self,"background_movie",None): self.background_movie.setScaledSize(self.shell.size())
    def clear_background(self): self.store.set("background",""); self.bg_path.setText("No custom background selected"); self._apply_background()
    def choose_cursor(self):
        path,_=QFileDialog.getOpenFileName(self,"Choose a cursor","","Windows cursors (*.cur *.ani);;Cursor and image files (*.cur *.ani *.png *.bmp *.jpg *.jpeg *.webp)")
        if not path:return
        suffix=Path(path).suffix.lower()
        try:
            if suffix==".ani":load_ani_frames(path)
            else:
                image,hotspot=load_cursor_image(path)
                if image.isNull():raise ValueError("Image data could not be decoded")
        except ValueError as e:
            QMessageBox.warning(self,"Cursor could not be loaded",f"{e}\nChoose a valid .cur or .ani file, or a readable PNG, BMP, JPG, or WebP image."); return
        dest=ASSETS/("cursor"+suffix)
        try:shutil.copy2(path,dest); self._activate_cursor(str(dest))
        except (OSError,ValueError) as e:QMessageBox.warning(self,"Cursor could not be loaded",str(e)); return
        self.store.set("cursor",str(dest)); self.cursor_path.setText(str(dest))
    def _activate_cursor(self,path):
        suffix=Path(path).suffix.lower()
        frames=load_ani_frames(path) if suffix==".ani" else [(*load_cursor_image(path),100)]
        cursors=[]
        for image,hotspot,delay in frames:
            pix=QPixmap.fromImage(image); size=pix.size(); scaled=pix.scaled(32,32,Qt.AspectRatioMode.KeepAspectRatio,Qt.TransformationMode.SmoothTransformation)
            hx=round(hotspot.x()*scaled.width()/max(1,size.width())); hy=round(hotspot.y()*scaled.height()/max(1,size.height()))
            cursors.append((QCursor(scaled,hx,hy),delay))
        if not cursors:raise ValueError("The cursor contains no usable frames")
        self.cursor_timer.stop(); self.cursor_frames=cursors; self.cursor_index=0
        QApplication.restoreOverrideCursor(); QApplication.setOverrideCursor(cursors[0][0])
        if len(cursors)>1:self.cursor_timer.start(cursors[0][1])
    def _advance_cursor(self):
        if len(self.cursor_frames)<2:return
        self.cursor_index=(self.cursor_index+1)%len(self.cursor_frames)
        cursor,delay=self.cursor_frames[self.cursor_index]
        QApplication.restoreOverrideCursor(); QApplication.setOverrideCursor(cursor); self.cursor_timer.start(delay)
    def _restore_cursor(self):
        path=self.store.get("cursor")
        if path and Path(path).is_file():
            try:self._activate_cursor(path)
            except (OSError,ValueError):self.store.set("cursor","")
    def _refresh_blender(self):
        saved=self.store.get("blender_path"); path=blender_executable(saved)
        if path:
            if str(path)!=saved:self.store.set("blender_path",str(path))
            parsed_version=self._version_from_path(str(path))
            if parsed_version and not self.store.get("blender_version"):self.store.set("blender_version",parsed_version)
            if hasattr(self,"install_label"):self.install_label.setText(str(path))
            if hasattr(self,"blender_status"):self.blender_status.setText("Blender is ready to launch.")
            if hasattr(self,"footer_status"):self.footer_status.setText("READY")
        else:
            if saved:self.store.set("blender_path","")
            found=self.detect_blender()
            if found:
                self.store.set("blender_path",str(found)); self.store.set("blender_version",self._version_from_path(str(found)))
                if hasattr(self,"install_label"):self.install_label.setText(str(found))
                if hasattr(self,"blender_status"):self.blender_status.setText("Blender installation detected.")
                if hasattr(self,"footer_status"):self.footer_status.setText("READY")
            else:
                self.store.set("blender_version","")
                if hasattr(self,"install_label"):self.install_label.setText("No Blender installation selected yet.")
                if hasattr(self,"blender_status"):self.blender_status.setText("Find your Blender installation to get started.")
                if hasattr(self,"footer_status"):self.footer_status.setText("NOT SET UP")
        if hasattr(self,"hero_blender_label"):
            active=blender_executable(self.store.get("blender_path"))
            self.hero_blender_label.setText(str(active) if active else "Choose blender.exe to enable launch.")
        if hasattr(self,"version_grid"):self._refresh_library_versions()
    def detect_blender(self):
        found=self.detect_blenders(); return found[-1] if found else None
    def detect_blenders(self):
        candidates=[]
        for root in [Path(os.environ.get("ProgramFiles","C:/Program Files")),Path(os.environ.get("ProgramFiles(x86)","C:/Program Files (x86)"))]:
            candidates += list(root.glob("Blender Foundation/Blender*/blender.exe")) if root.exists() else []
        library=ROOT/"library"
        if library.exists():candidates += list(library.glob("Blender*/blender.exe"))
        which=shutil.which("blender.exe") or shutil.which("blender")
        if which:candidates.append(Path(which))
        return sorted(set(candidates),key=lambda p:str(p).lower())
    def choose_blender(self):
        start=self.store.get("blender_path")
        start=str(Path(start).parent) if start else str(Path(os.environ.get("ProgramFiles","C:/Program Files"))/"Blender Foundation")
        path,_=QFileDialog.getOpenFileName(self,"Find Blender executable",start,"Blender executable (blender.exe);;Executable files (*.exe);;All files (*.*)")
        if not path:return
        candidate=Path(path)
        if candidate.is_file() and candidate.name.lower()=="blender.exe":
            self.store.set("blender_path",str(candidate)); self.store.set("blender_version",self._version_from_path(str(candidate))); self._refresh_blender(); self._populate_blender_installations()
            if self.store.get("blender_auto_update")=="True":self._check_blender_release(automatic=True)
        else: QMessageBox.warning(self,"Select Blender's executable","Choose the main blender.exe file. Do not choose blender-launcher.exe or the downloaded installer.")
    def launch_blender(self,project_path=None):
        self._refresh_blender(); executable=blender_executable(self.store.get("blender_path"))
        if not executable: QMessageBox.information(self,"Blender not found","Choose Blender's main blender.exe from the Blender page first."); return
        path=str(executable)
        try:
            bridge = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "blendy_blender_bridge.py"
            if not bridge.is_file(): raise FileNotFoundError("Blendy's Blender settings bridge is missing.")
            profile = self.store.active_profile_name()
            profile_root=ROOT/"profiles"/self.store.active_profile_id
            for folder in ("config","scripts","datafiles","extensions"): (profile_root/folder).mkdir(parents=True,exist_ok=True)
            env = os.environ.copy()
            # Blender embeds its own Python runtime. Prevent launcher or shell
            # Python overrides from redirecting Blender's module resolution.
            for variable in ("PYTHONHOME", "PYTHONPATH", "PYTHONEXECUTABLE", "PYTHONUSERBASE", "PYTHONPLATLIBDIR"):
                env.pop(variable, None)
            # PyInstaller prepends its extraction directory to PATH so the
            # launcher can load its bundled native libraries. Blender is a
            # separate Python application; inheriting that PATH can make its
            # _ssl.pyd load against the launcher's Python DLL and fail with a
            # python3xx.dll version conflict. Keep Blender's PATH isolated.
            bundle_dir=getattr(sys,"_MEIPASS","")
            if bundle_dir:
                bundle_path=os.path.normcase(os.path.normpath(os.path.abspath(bundle_dir)))
                env["PATH"]=os.pathsep.join(part for part in env.get("PATH","").split(os.pathsep)
                    if os.path.normcase(os.path.normpath(os.path.abspath(part.strip('"') or os.curdir)))!=bundle_path)
            for variable in ("QT_PLUGIN_PATH","QT_QPA_PLATFORM_PLUGIN_PATH"):
                env.pop(variable,None)
            env["BLENDY_DB_PATH"] = str(DB_PATH)
            env["BLENDY_PROFILE_ID"] = self.store.active_profile_id
            env["BLENDY_PROFILE_NAME"] = profile
            env["BLENDY_LAUNCHED"] = "1"
            # The Blender bridge starts motion tracking as a child process of
            # this launcher. The worker then runs outside Blender's embedded
            # Python, avoiding the DLL collisions that broke the Assistant.
            env["BLENDY_LAUNCHER_PATH"] = str(Path(sys.executable).resolve())
            env["BLENDY_LAUNCHER_SOURCE"] = str(Path(__file__).resolve())
            env["BLENDY_LAUNCHER_FROZEN"] = "1" if getattr(sys,"frozen",False) else "0"
            env["BLENDER_USER_CONFIG"]=str(profile_root/"config")
            env["BLENDER_USER_SCRIPTS"]=str(profile_root/"scripts")
            env["BLENDER_USER_DATAFILES"]=str(profile_root/"datafiles")
            env["BLENDER_USER_EXTENSIONS"]=str(profile_root/"extensions")
            launch_args=shlex.split(self.store.get("launch_args") or "")
            if project_path and Path(project_path).is_file():launch_args.append(str(project_path))
            mcp_enabled=self.store.get("mcp_enabled")=="True"
            if self.mcp_manager:self.mcp_manager.stop(); self.mcp_manager=None
            if mcp_enabled:
                rpc_port=reserve_local_port(); rpc_token=secrets.token_urlsafe(32)
                permissions=json.loads(self.store.get("mcp_permissions") or "{}")
                self.mcp_manager=BlendyMCPServer(rpc_port,rpc_token,permissions,self._request_mcp_approval); self.mcp_manager.start()
                env["BLENDY_MCP_RPC_PORT"]=str(rpc_port); env["BLENDY_MCP_RPC_TOKEN"]=rpc_token
                self._refresh_mcp_status()
            else:
                env.pop("BLENDY_MCP_RPC_PORT",None); env.pop("BLENDY_MCP_RPC_TOKEN",None)
                self._refresh_mcp_status()
            proc=subprocess.Popen([path,*launch_args,"--python",str(bridge)],env=env,cwd=str(Path(path).parent))
            self.blender_process=proc
        except Exception as e:
            if self.mcp_manager:self.mcp_manager.stop(); self.mcp_manager=None
            QMessageBox.critical(self,"Could not launch Blender",str(e))
    def apply_blender_theme(self):
        path=self.store.get("blender_path")
        if not path or not Path(path).is_file(): QMessageBox.information(self,"Blender not found","Select a Blender installation on Home first."); return
        config=Path(os.environ.get("APPDATA",Path.home()))/"Blender Foundation"/"Blender"
        versions=sorted([p for p in config.iterdir() if p.is_dir()],reverse=True) if config.exists() else []
        if not versions: QMessageBox.information(self,"Blender settings not found","Run Blender once so its user configuration folder exists."); return
        target=versions[0]/"scripts"/"presets"/"interface_theme"; target.mkdir(parents=True,exist_ok=True); theme=self.blender_theme.currentText()
        if QMessageBox.question(self,"Apply Blender theme",f"Back up existing userpref.blend and install the {theme} preset? Blender will use it after restart.")!=QMessageBox.StandardButton.Yes:return
        userpref=versions[0]/"config"/"userpref.blend"
        if userpref.exists(): shutil.copy2(userpref,userpref.with_suffix(".blend.blendy-backup"))
        content="""import bpy\n\n# Blendy generated theme preset.\nfor theme in bpy.context.preferences.themes:\n    theme.user_interface.wcol_regular.inner = (0.12, 0.12, 0.14) if 'Dark' in %r else (0.78, 0.78, 0.82)\n""" % theme
        (target/f"Blendy_{theme.replace(' ','_')}.py").write_text(content,encoding="utf-8"); self.store.set("blender_theme",theme)
        QMessageBox.information(self,"Preset installed","Preset saved. Select it in Blender Preferences → Themes. Existing user settings were backed up when found.")
    def restore_blender_theme(self):
        path=self.store.get("blender_path")
        if not path: QMessageBox.information(self,"Blender not found","Select a Blender installation first."); return
        config=Path(os.environ.get("APPDATA",Path.home()))/"Blender Foundation"/"Blender"; backups=list(config.glob("*/config/userpref.blend.blendy-backup")) if config.exists() else []
        if not backups: QMessageBox.information(self,"No backup found","Blendy has no original theme backup to restore."); return
        if QMessageBox.question(self,"Restore Blender settings","Restore the latest saved original Blender preferences backup?")!=QMessageBox.StandardButton.Yes:return
        backup=sorted(backups,key=lambda x:x.stat().st_mtime)[-1]; shutil.copy2(backup,backup.with_name("userpref.blend")); QMessageBox.information(self,"Preferences restored","The original Blender preferences backup has been restored.")
    def reset_all(self):
        if QMessageBox.question(self,"Reset Blendy","Restore default launcher preferences? Saved images and palettes remain available.")!=QMessageBox.StandardButton.Yes:return
        for key,value in DEFAULTS.items(): self.store.set(key,value)
        self.apply_theme(); self._refresh_blender(); QMessageBox.information(self,"Settings reset","Default launcher preferences restored.")
    def closeEvent(self,event):
        self._flush_ai_autosave()
        try: QApplication.restoreOverrideCursor()
        except Exception: pass
        if hasattr(self,"cursor_timer"):self.cursor_timer.stop()
        self.mcp_status_timer.stop()
        if hasattr(self,"community_timer"):self.community_timer.stop()
        if self.mcp_manager:self.mcp_manager.stop(); self.mcp_manager=None
        event.accept()


class QInputDialogCompat:
    @staticmethod
    def text(parent,title,label):
        from PySide6.QtWidgets import QInputDialog
        return QInputDialog.getText(parent,title,label)

class BlenderSetupDialog(QDialog):
    """First-run picker for the Blender executable (not the downloaded installer)."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Set up Blendy")
        self.setMinimumWidth(540)
        layout=QVBoxLayout(self)
        heading=QLabel("Connect your Blender installation")
        heading.setStyleSheet("font-size:20px;font-weight:700")
        layout.addWidget(heading)
        layout.addWidget(QLabel("Select blender.exe inside the folder where Blender is installed. The downloaded installer file is not the Blender application."))
        row=QHBoxLayout(); self.path_edit=QLineEdit(); self.path_edit.setPlaceholderText(r"Example: D:\\Program Files\\Blender Foundation\\Blender 5.1\\blender.exe")
        row.addWidget(self.path_edit,1)
        browse=QPushButton("Browse…"); browse.clicked.connect(self.browse); row.addWidget(browse)
        layout.addLayout(row)
        self.status=QLabel("Choose blender.exe to enable Launch Blender."); layout.addWidget(self.status)
        actions=QHBoxLayout(); actions.addStretch(1)
        skip=QPushButton("Set up later"); skip.clicked.connect(self.reject); actions.addWidget(skip)
        self.continue_button=QPushButton("Save and continue"); self.continue_button.setEnabled(False); self.continue_button.clicked.connect(self.accept); actions.addWidget(self.continue_button)
        layout.addLayout(actions)
        self.path_edit.textChanged.connect(self.validate_path)
    def browse(self):
        start=self.path_edit.text().strip() or str(Path.home())
        path,_=QFileDialog.getOpenFileName(self,"Choose Blender executable",start,"Blender executable (blender.exe);;Executable files (*.exe)")
        if path:self.path_edit.setText(path)
    def validate_path(self,value):
        candidate=Path(value.strip().strip('"')) if value.strip() else None
        valid=bool(candidate and candidate.is_file() and candidate.name.lower()=="blender.exe")
        self.continue_button.setEnabled(valid)
        self.status.setText("Blender executable found." if valid else "Choose the main blender.exe (not blender-launcher.exe or the installer download).")
    def blender_path(self):return self.path_edit.text().strip().strip('"')

def main():
    if "--blendy-mocap-worker" in sys.argv:
        # Imported only by the standalone worker process, never by Blender.
        from blendy_mocap import main as mocap_worker_main
        return mocap_worker_main(sys.argv[1:])
    app=QApplication(sys.argv); app.setApplicationName(APP_NAME); app.setFont(QFont("Segoe UI",10))
    icon_path=Path(getattr(sys,"_MEIPASS",Path(__file__).resolve().parent))/"BlendyLauncher.ico"
    if icon_path.is_file():app.setWindowIcon(QIcon(str(icon_path)))
    splash_pix=QPixmap(500,210); splash_pix.fill(QColor("#11151d")); painter=QPainter(splash_pix); painter.setRenderHint(QPainter.RenderHint.Antialiasing); painter.fillRect(QRectF(0,0,500,210),QColor("#11151d")); painter.fillRect(QRectF(0,0,5,210),QColor("#438be8")); painter.setPen(QColor("#438be8")); painter.setFont(QFont("Segoe UI",25,QFont.Weight.Bold)); painter.drawText(42,82,"BLENDY"); painter.setPen(QColor("#d7dce7")); painter.setFont(QFont("Segoe UI",12)); painter.drawText(44,112,"Just like Bendy but with a L"); painter.drawText(44,132,"that means Blender Connection"); painter.end()
    splash=QSplashScreen(splash_pix); splash.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint,True)
    splash_loading=QLabel("STARTING YOUR BLENDER WORKSPACE",splash); splash_loading.setGeometry(44,151,412,17); splash_loading.setStyleSheet("color:#9aa7bc;font-family:'Segoe UI';font-size:9px;font-weight:700;letter-spacing:1px;background:transparent")
    splash_progress=QProgressBar(splash); splash_progress.setObjectName("startupProgress"); splash_progress.setRange(0,0); splash_progress.setTextVisible(False); splash_progress.setGeometry(44,177,412,7); splash_progress.setStyleSheet("QProgressBar#startupProgress{background:#252b37;border:0;border-radius:4px}QProgressBar#startupProgress::chunk{background:#438be8;border-radius:4px}")
    splash.show(); splash_loading.show(); splash_progress.show(); app.processEvents()
    window=BlendyWindow(); window.show()
    def setup_if_needed():
        splash.close()
        configured=window.store.get("blender_path")
        if configured and Path(configured).is_file():return
        dialog=BlenderSetupDialog(window)
        if dialog.exec()==QDialog.DialogCode.Accepted:
            window.store.set("blender_path",dialog.blender_path()); window._refresh_blender()
            if hasattr(window,"_populate_blender_installations"):window._populate_blender_installations()
    QTimer.singleShot(500,setup_if_needed); return app.exec()

if __name__=="__main__": raise SystemExit(main())
