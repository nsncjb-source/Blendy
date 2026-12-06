"""Safe image file and Base64 data-URL helpers used by Blendy profiles."""

from __future__ import annotations

import base64
import binascii
import re
from pathlib import Path

from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QImageReader


MAX_PROFILE_IMAGE_BYTES = 8 * 1024 * 1024
_IMAGE_FORMATS = {
    "bmp": (".bmp", "image/bmp"),
    "gif": (".gif", "image/gif"),
    "jpeg": (".jpg", "image/jpeg"),
    "jpg": (".jpg", "image/jpeg"),
    "png": (".png", "image/png"),
    "webp": (".webp", "image/webp"),
}
_DATA_URL = re.compile(r"^data:(image/[a-z0-9.+-]+);base64,(.*)$", re.IGNORECASE | re.DOTALL)


def _inspect_image(data: bytes) -> tuple[str, str]:
    """Return the detected extension and MIME type, rejecting unsafe/unknown images."""
    if not data or len(data) > MAX_PROFILE_IMAGE_BYTES:
        raise ValueError("Image data is empty or larger than the 8 MB limit.")

    buffer = QBuffer()
    buffer.setData(data)
    if not buffer.open(QIODevice.OpenModeFlag.ReadOnly):
        raise ValueError("Image data could not be opened.")

    reader = QImageReader(buffer)
    reader.setDecideFormatFromContent(True)
    if not reader.canRead():
        raise ValueError("The Base64 data is not a supported, readable image.")

    size = reader.size()
    if (not size.isValid() or size.width() <= 0 or size.height() <= 0
            or size.width() > 12000 or size.height() > 12000
            or size.width() * size.height() > 60_000_000):
        raise ValueError("Image dimensions are invalid or exceed 60 megapixels.")

    image_format = bytes(reader.format()).decode("ascii", "ignore").lower()
    detected = _IMAGE_FORMATS.get(image_format)
    if not detected:
        raise ValueError("Use a PNG, JPEG, WebP, BMP, or GIF image.")
    return detected


def image_file_to_data_url(path: str | Path) -> str:
    """Encode a supported local image as a MIME-checked Base64 data URL."""
    image_path = Path(path)
    try:
        size = image_path.stat().st_size
    except OSError as exc:
        raise ValueError("The selected image file could not be read.") from exc
    if size <= 0 or size > MAX_PROFILE_IMAGE_BYTES:
        raise ValueError("Profile images must be between 1 byte and 8 MB to encode.")

    try:
        data = image_path.read_bytes()
    except OSError as exc:
        raise ValueError("The selected image file could not be read.") from exc
    _suffix, mime_type = _inspect_image(data)
    return f"data:{mime_type};base64,{base64.b64encode(data).decode('ascii')}"


def image_data_url_to_bytes(value: str) -> tuple[bytes, str]:
    """Decode a data URL or plain Base64 image string and return bytes + safe suffix."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Paste a Base64 image or data URL first.")

    text = value.strip()
    declared_mime = None
    match = _DATA_URL.fullmatch(text)
    if text[:5].lower() == "data:":
        if not match:
            raise ValueError("Use a data URL like data:image/png;base64,...")
        declared_mime = match.group(1).lower()
        encoded = match.group(2)
    else:
        encoded = text

    # Allow wrapped Base64 copied from a text editor, while retaining strict
    # alphabet/padding validation after whitespace is removed.
    encoded = "".join(encoded.split())
    max_encoded_chars = ((MAX_PROFILE_IMAGE_BYTES + 2) // 3) * 4
    if not encoded or len(encoded) > max_encoded_chars:
        raise ValueError("Base64 image data must be no larger than 8 MB when decoded.")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("The pasted text is not valid Base64.") from exc

    suffix, mime_type = _inspect_image(data)
    if declared_mime and declared_mime != mime_type:
        # Accept the common image/jpg alias, but don't trust a mismatched MIME.
        if not (declared_mime == "image/jpg" and mime_type == "image/jpeg"):
            raise ValueError("The data URL image type does not match the actual image data.")
    return data, suffix
