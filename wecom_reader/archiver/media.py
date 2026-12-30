"""Deterministic media inspection: kind, dimensions, text extraction, transcripts.

Heavy semantic work (vision captions, ASR, judgment labels) is intentionally
left to the WorkBuddy/cloud-model stage; this module only extracts facts that
can be derived reliably without a model.
"""

import hashlib
import json
import os
import re
import struct
import zipfile
from typing import Any

MIME_BY_EXT = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".mp4": "video/mp4", ".mov": "video/quicktime", ".avi": "video/x-msvideo",
    ".mkv": "video/x-matroska", ".webm": "video/webm",
    ".silk": "audio/silk", ".wav": "audio/wav", ".amr": "audio/amr",
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
    ".pdf": "application/pdf", ".dwg": "application/acad",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".csv": "text/csv", ".txt": "text/plain", ".json": "application/json",
}

TEXT_EXTS = {".txt", ".csv", ".json", ".md", ".xml", ".log", ".ini", ".yaml", ".yml"}


def media_kind(message_type: int, name: str) -> str:
    n = (name or "").casefold()
    if message_type == 3 or n.endswith((".mp4", ".mov", ".avi", ".mkv", ".webm")):
        return "video"
    if message_type == 2 or n.endswith((".silk", ".wav", ".amr", ".mp3", ".m4a")):
        return "voice"
    if message_type == 1 or n.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")):
        return "image"
    return "file"


def file_hash(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def image_size(path: str) -> tuple[int, int] | None:
    """Read image dimensions from headers without external deps."""
    try:
        with open(path, "rb") as f:
            head = f.read(64)
        if head.startswith(b"\x89PNG\r\n\x1a\n") and len(head) >= 24:
            w, h = struct.unpack(">II", head[16:24])
            return (w, h)
        if head.startswith(b"\xff\xd8"):
            with open(path, "rb") as f:
                data = f.read(65536)
            i = 2
            while i < len(data) - 9:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                if marker == 0xD9 or marker == 0xDA:
                    break
                seglen = struct.unpack(">H", data[i + 2:i + 4])[0]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                              0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h, w = struct.unpack(">HH", data[i + 5:i + 9])
                    return (w, h)
                i += 2 + seglen
        if head.startswith((b"GIF87a", b"GIF89a")) and len(head) >= 10:
            w, h = struct.unpack("<HH", head[6:10])
            return (w, h)
        if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            with open(path, "rb") as f:
                d = f.read(64)
            if d[12:16] == b"VP8X" and len(d) >= 30:
                w = int.from_bytes(d[24:27], "little") + 1
                h = int.from_bytes(d[27:30], "little") + 1
                return (w, h)
            if d[12:16] == b"VP8 " and len(d) >= 30:
                w, h = struct.unpack("<HH", d[26:30])
                return (w & 0x3FFF, h & 0x3FFF)
    except OSError:
        pass
    return None


def _extract_text_file(path: str, limit: int = 8000) -> str:
    try:
        with open(path, "rb") as f:
            raw = f.read(limit)
        for enc in ("utf-8", "gb18030", "utf-16"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="ignore")
    except OSError:
        return ""


def _extract_office_text(path: str, limit: int = 8000) -> str:
    """Best-effort text extraction from OOXML (xlsx/docx) via zipfile+xml."""
    ext = os.path.splitext(path)[1].lower()
    if ext not in (".xlsx", ".docx"):
        return ""
    try:
        parts: list[str] = []
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            if ext == ".xlsx":
                # shared strings
                shared: list[str] = []
                if "xl/sharedStrings.xml" in names:
                    s = zf.read("xl/sharedStrings.xml").decode("utf-8", errors="ignore")
                    shared = re.findall(r"<t[^>]*>(.*?)</t>", s, re.S)
                    shared = [re.sub(r"<[^>]+>", "", x) for x in shared]
                for n in names:
                    if re.match(r"xl/worksheets/sheet\d+\.xml$", n):
                        s = zf.read(n).decode("utf-8", errors="ignore")
                        for v in re.findall(r"<v>(\d+)</v>", s):
                            idx = int(v)
                            if idx < len(shared):
                                parts.append(shared[idx])
                        parts.extend(re.findall(r"<t[^>]*>(.*?)</t>", s, re.S))
            else:
                s = zf.read("word/document.xml").decode("utf-8", errors="ignore")
                parts = re.findall(r"<w:t[^>]*>(.*?)</w:t>", s, re.S)
        text = " ".join(re.sub(r"<[^>]+>", "", p).strip() for p in parts if p.strip())
        return text[:limit]
    except (OSError, zipfile.BadZipFile, KeyError):
        return ""


def inspect(path: str | None, kind: str, name: str, size: int, md5: str,
            voice_transcript: str = "") -> dict[str, Any]:
    """Return deterministic inspection dict for one attachment."""
    ext = os.path.splitext(name or "")[1].lower()
    info: dict[str, Any] = {
        "kind": kind,
        "extension": ext,
        "mime": MIME_BY_EXT.get(ext, ""),
        "size_bytes": int(size or 0),
        "md5": md5 or "",
        "available": bool(path and os.path.isfile(path)),
        "width": None,
        "height": None,
        "text_excerpt": "",
        "voice_transcript_wecom": voice_transcript or "",
        "deterministic_note": "",
    }
    if not info["available"]:
        info["deterministic_note"] = "original attachment not present locally"
        return info

    if kind == "image":
        dims = image_size(path)
        if dims:
            info["width"], info["height"] = dims

    if kind == "file":
        if ext in TEXT_EXTS:
            info["text_excerpt"] = _extract_text_file(path)
        elif ext in (".xlsx", ".docx"):
            info["text_excerpt"] = _extract_office_text(path)

    if kind == "voice":
        # SILK/WAV duration can be derived from header when wav; leave to ASR stage otherwise.
        if ext == ".wav":
            try:
                import wave
                with wave.open(path, "rb") as w:
                    info["duration_sec"] = round(w.getnframes() / max(w.getframerate(), 1), 2)
            except Exception:
                pass
    return info
