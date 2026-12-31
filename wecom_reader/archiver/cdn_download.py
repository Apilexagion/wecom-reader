"""Download WeCom/WeChat interop (content_type=101) originals from CDN.

Messages originating from personal WeChat (or interop) carry an ``imunion``
``tpdownloadmedia`` URL in ``file_table4.server_id`` plus ``auth_key`` and
``aes_key`` inside ``info_extension``. The CDN requires the ``authkey`` HTTP
header (no user login cookie needed) and returns AES-128-ECB + PKCS#7 encrypted
bytes in <=512 KiB ``206 Partial Content`` chunks.

Protocol reference: wechat-protocol/tp_media.rs (WeCom encrypted HTTP media).
No plaintext content is guessed; the downloaded bytes are the real original.
"""

import hashlib
import re
import urllib.error
import urllib.request
from typing import Any

CHUNK = 512 * 1024
UA = "MicroMessenger Client"
URL_RE = re.compile(rb"https://imunion\.weixin\.qq\.com/cgi-bin/mmae-bin/tpdownloadmedia\?param=[A-Za-z0-9_]+")
AUTH_RE = re.compile(rb"v1_[0-9a-f]{64,}")
AES_RE = re.compile(rb"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")


def _aes():
    try:
        from Cryptodome.Cipher import AES
    except ImportError:
        from Crypto.Cipher import AES
    return AES


def parse_cdn_credentials(info_extension: bytes, server_id: str) -> dict[str, str] | None:
    """Extract (url, auth_key, aes_key) from file_table4 row fields.

    ``server_id`` carries the full-quality original URL; URLs embedded in
    ``info_extension`` are typically thumbnails. Prefer ``server_id``.
    """
    blob = info_extension or b""
    url = server_id if (server_id or "").startswith("https://imunion.weixin.qq.com/") else None
    if not url:
        found = URL_RE.findall(blob)
        if not found:
            return None
        url = found[0].decode()
    auths = [a.decode() for a in AUTH_RE.findall(blob)]
    aes = [a.decode() for a in AES_RE.findall(blob)]
    if not auths or not aes:
        return None
    # The shorter v1_ string is the auth_key (tpauthkey); first 32-hex is aes_key.
    return {"url": url, "auth_key": min(auths, key=len), "aes_key": aes[0]}


def _fetch_chunk(url: str, headers: dict, start: int, end: int):
    h = dict(headers, Range=f"bytes={start}-{end}")
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=45) as r:
        return r.read(), r.headers.get("Content-Range", "")


def download_cdn(creds: dict[str, str], expect_md5: str = "") -> dict[str, Any]:
    """Fetch + AES-128-ECB decrypt the full original. Returns {data, md5, ok}."""
    AES = _aes()
    key = bytes.fromhex(creds["aes_key"])
    headers = {"authkey": creds["auth_key"], "User-Agent": UA}
    first, cr = _fetch_chunk(creds["url"], headers, 0, CHUNK - 1)
    total = int(cr.split("/")[-1]) if "/" in cr else len(first)
    plain = bytearray()
    cipher = first
    pos = 0
    while cipher:
        n = len(cipher) // 16 * 16
        plain += AES.new(key, AES.MODE_ECB).decrypt(cipher[:n])
        pos += len(cipher)
        if pos >= total:
            break
        end = min(pos + CHUNK - 1, total - 1)
        cipher, _ = _fetch_chunk(creds["url"], headers, pos, end)
        if not cipher:
            break
    pad = plain[-1] if plain else 0
    if 1 <= pad <= 16:
        del plain[-pad:]
    data = bytes(plain)
    md5 = hashlib.md5(data).hexdigest()
    return {"data": data, "md5": md5, "ok": (not expect_md5) or md5 == expect_md5.lower()}
