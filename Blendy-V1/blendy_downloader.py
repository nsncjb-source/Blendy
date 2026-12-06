"""Safe background download and installation of official Windows Blender ZIPs."""
from __future__ import annotations

import hashlib
from html.parser import HTMLParser
import json
import os
import re
import shutil
import stat
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path

from PySide6.QtCore import QThread, Signal

RELEASES_URL = "https://download.blender.org/release/"
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 8 * 1024 * 1024 * 1024
MAX_EXTRACTED_BYTES = 12 * 1024 * 1024 * 1024
MAX_ARCHIVE_ITEMS = 100_000


def _official_blender_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(str(url or ""))
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and (host == "blender.org" or host.endswith(".blender.org")) and not parsed.username and not parsed.password


class _BlenderRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _official_blender_url(newurl):
            raise urllib.error.URLError("Blender download redirected outside the official blender.org domain")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _release_records(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("releases", "data", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    raise ValueError("The official Blender release list had an unexpected format.")


def _version_key(value):
    numbers = re.findall(r"\d+", str(value or ""))
    return tuple(int(part) for part in numbers[:4]) or (0,)


class _DirectoryLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)


def _read_official_listing(url, max_bytes=2 * 1024 * 1024):
    request = urllib.request.Request(url, headers={"User-Agent": "BlendyLauncher/1.0", "Accept": "text/html"})
    opener = urllib.request.build_opener(_BlenderRedirectHandler())
    with opener.open(request, timeout=30) as response:
        if not _official_blender_url(response.geturl()):
            raise ValueError("Blender's release list redirected outside blender.org.")
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("Blender's release list was larger than expected.")
    parser = _DirectoryLinks()
    parser.feed(data.decode("utf-8", "replace"))
    return parser.links


def _latest_windows_release():
    try:
        folders = []
        for href in _read_official_listing(RELEASES_URL):
            folder = urllib.parse.unquote(href)
            match = re.fullmatch(r"Blender((?:\d+\.)*\d+)/", folder, re.IGNORECASE)
            if match:
                folders.append(( _version_key(match.group(1)), folder, match.group(1) ))
        if not folders:
            raise ValueError("No stable Blender release folders were listed.")
        ordered_folders = sorted(folders, key=lambda item: item[0], reverse=True)
    except (OSError, urllib.error.URLError) as exc:
        raise RuntimeError(f"Could not reach Blender's official releases: {exc}") from None
    for _folder_version, folder, major_minor in ordered_folders:
        folder_url = urllib.parse.urljoin(RELEASES_URL, urllib.parse.quote(folder, safe="/"))
        try:
            links = _read_official_listing(folder_url)
        except (OSError, urllib.error.URLError):
            continue
        candidates = []
        for href in links:
            filename = urllib.parse.unquote(href)
            match = re.fullmatch(r"blender-(\d+(?:\.\d+){1,3})-windows-x64\.zip", filename, re.IGNORECASE)
            if not match:
                continue
            version = match.group(1)
            if _version_key(version)[:2] != _version_key(major_minor)[:2]:
                continue
            url = urllib.parse.urljoin(folder_url, urllib.parse.quote(filename, safe="-._"))
            if _official_blender_url(url):
                candidates.append((_version_key(version), {"version": version, "url": url, "checksum": ""}))
        if candidates:
            return max(candidates, key=lambda item: item[0])[1]
    raise ValueError("No stable Windows x64 ZIP was found in the official Blender release folders.")


def latest_windows_release():
    return _latest_windows_release()


def _safe_extract(archive_path: Path, destination: Path, progress_callback):
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    with zipfile.ZipFile(archive_path) as archive:
        members = archive.infolist()
        if len(members) > MAX_ARCHIVE_ITEMS:
            raise ValueError("The Blender archive contains too many files to extract safely.")
        total_size = sum(max(0, item.file_size) for item in members)
        if total_size > MAX_EXTRACTED_BYTES:
            raise ValueError("The extracted Blender files would exceed the 12 GB safety limit.")
        written = 0
        for index, item in enumerate(members):
            name = item.filename.replace("\\", "/")
            relative = Path(name)
            if not name or relative.is_absolute() or any(part in ("..", "") for part in relative.parts) or (relative.parts and ":" in relative.parts[0]):
                raise ValueError("The Blender archive contains an unsafe file path.")
            unix_mode = (item.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(unix_mode):
                raise ValueError("The Blender archive contains a symbolic link; extraction was stopped.")
            target = (destination / relative).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                raise ValueError("The Blender archive tried to write outside its install folder.") from None
            if item.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(item, "r") as source, open(target, "wb") as output:
                while True:
                    block = source.read(1024 * 1024)
                    if not block:
                        break
                    output.write(block)
                    written += len(block)
                    if written > MAX_EXTRACTED_BYTES:
                        raise ValueError("The extracted Blender files exceeded the 12 GB safety limit.")
            if index % 20 == 0:
                percent = 15 + int(70 * written / max(1, total_size))
                progress_callback(percent, "Extracting Blender…")


class BlenderInstallWorker(QThread):
    """Fetch the newest stable release, download, verify, extract, and add Blendy files."""
    progress = Signal(int, str)
    succeeded = Signal(str, str)
    failed = Signal(str)

    def __init__(self, library_root, bridge_source, ai_source, release=None, parent=None):
        super().__init__(parent)
        self.library_root = Path(library_root)
        self.bridge_source = Path(bridge_source)
        self.ai_source = Path(ai_source)
        self.release = release

    def _download(self, release, target):
        url = release["url"]
        if not _official_blender_url(url):
            raise ValueError("The Blender download URL is not on the official blender.org domain.")
        opener = urllib.request.build_opener(_BlenderRedirectHandler())
        request = urllib.request.Request(url, headers={"User-Agent": "BlendyLauncher/1.0", "Accept": "application/zip"})
        digest = hashlib.sha256()
        downloaded = 0
        try:
            with opener.open(request, timeout=60) as response:
                if not _official_blender_url(response.geturl()):
                    raise ValueError("The download redirected outside blender.org.")
                try:
                    declared_size = int(response.headers.get("Content-Length", "0"))
                except ValueError:
                    declared_size = 0
                if declared_size > MAX_DOWNLOAD_BYTES:
                    raise ValueError("The Blender download is larger than Blendy's 8 GB safety limit.")
                with open(target, "wb") as output:
                    while True:
                        block = response.read(1024 * 1024)
                        if not block:
                            break
                        downloaded += len(block)
                        if downloaded > MAX_DOWNLOAD_BYTES:
                            raise ValueError("The Blender download exceeded Blendy's 8 GB safety limit.")
                        digest.update(block)
                        output.write(block)
                        percent = min(14, int(14 * downloaded / declared_size)) if declared_size else 0
                        self.progress.emit(percent, "Downloading Blender…")
        except (OSError, urllib.error.URLError) as exc:
            raise RuntimeError(f"Blender download failed: {exc}") from None
        if downloaded < 1024 or not zipfile.is_zipfile(target):
            raise ValueError("The official Blender download was incomplete or was not a ZIP archive.")
        expected = release.get("checksum", "")
        if re.fullmatch(r"[0-9a-fA-F]{64}", expected) and digest.hexdigest().lower() != expected.lower():
            raise ValueError("The Blender archive checksum did not match Blender's release record.")

    def run(self):
        staging = None
        try:
            self.library_root.mkdir(parents=True, exist_ok=True)
            staging = self.library_root / (".blendy-staging-" + uuid.uuid4().hex)
            staging.mkdir()
            self.progress.emit(0, "Checking Blender's official releases…")
            release = self.release or _latest_windows_release()
            archive = staging / "blender.zip"
            self._download(release, archive)
            extract = staging / "extracted"
            _safe_extract(archive, extract, self.progress.emit)
            matches = list(extract.rglob("blender.exe"))
            if len(matches) != 1:
                raise ValueError("The archive did not contain exactly one blender.exe.")
            blender_root = matches[0].parent
            version_parts = release["version"].split(".")
            scripts_version = ".".join(version_parts[:2])
            scripts_root = blender_root / scripts_version / "scripts"
            if not scripts_root.is_dir():
                possible = [folder / "scripts" for folder in blender_root.iterdir()
                            if folder.is_dir() and re.fullmatch(r"\d+\.\d+", folder.name)
                            and (folder / "scripts").is_dir()]
                if len(possible) != 1:
                    raise ValueError("Blender's version-specific scripts folder was not found in the ZIP archive.")
                scripts_root = possible[0]
            addons = scripts_root / "addons"
            addons.mkdir(parents=True, exist_ok=True)
            if not self.bridge_source.is_file() or not self.ai_source.is_file():
                raise FileNotFoundError("Blendy's Blender add-on files are missing from this launcher build.")
            shutil.copy2(self.bridge_source, addons / "blendy_launcher.py")
            shutil.copy2(self.ai_source, addons / "blendy_ai.py")
            version = re.sub(r"[^A-Za-z0-9 ._-]", "", release["version"]).strip()[:40] or "Latest"
            final = self.library_root / f"Blender {version}"
            suffix = 2
            while final.exists():
                final = self.library_root / f"Blender {version} ({suffix})"
                suffix += 1
            self.progress.emit(94, "Adding Blendy support files…")
            shutil.move(str(blender_root), str(final))
            exe_path = final / "blender.exe"
            if not exe_path.is_file():
                raise FileNotFoundError("Blender's executable was missing after installation.")
            self.progress.emit(100, "Blender is ready")
            self.succeeded.emit(str(exe_path), release["version"])
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            if staging and staging.exists():
                shutil.rmtree(staging, ignore_errors=True)


class BlenderReleaseCheckWorker(QThread):
    succeeded = Signal(object)
    failed = Signal(str)

    def run(self):
        try:
            self.succeeded.emit(_latest_windows_release())
        except Exception as exc:
            self.failed.emit(str(exc))


class NewsFeedWorker(QThread):
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, url, parent=None):
        super().__init__(parent)
        self.url = str(url or "").strip()

    def run(self):
        parsed = urllib.parse.urlsplit(self.url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            self.failed.emit("Enter a public HTTPS URL that returns a JSON news list.")
            return
        request = urllib.request.Request(self.url, headers={"User-Agent": "BlendyLauncher/1.0", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                if response.geturl().split(":", 1)[0].lower() != "https":
                    raise ValueError("The news feed redirected to a non-HTTPS address.")
                data = response.read(2 * 1024 * 1024 + 1)
            if len(data) > 2 * 1024 * 1024:
                raise ValueError("The news feed is larger than the 2 MB limit.")
            payload = json.loads(data.decode("utf-8"))
            rows = payload if isinstance(payload, list) else next((payload.get(k) for k in ("items", "news", "announcements", "results") if isinstance(payload.get(k), list)), None) if isinstance(payload, dict) else None
            if not isinstance(rows, list):
                raise ValueError("The JSON must be a list or contain an items/news/announcements list.")
            items = []
            for row in rows[:50]:
                if not isinstance(row, dict):
                    continue
                title = str(row.get("title") or row.get("name") or "").strip()[:160]
                summary = str(row.get("summary") or row.get("description") or row.get("body") or "").strip()[:1500]
                published = str(row.get("published_at") or row.get("date") or "").strip()[:80]
                link = str(row.get("url") or row.get("link") or "").strip()[:1000]
                link_parsed = urllib.parse.urlsplit(link)
                if link and (link_parsed.scheme != "https" or not link_parsed.hostname):
                    link = ""
                if title:
                    items.append({"title": title, "summary": summary, "published": published, "url": link})
            self.succeeded.emit(items)
        except (OSError, urllib.error.URLError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            self.failed.emit(f"News feed could not be loaded: {exc}")
