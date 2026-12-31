"""Backfill originals missing from WeCom Cache at initial archival time.

Two recovery paths, both producing the real original (never guessed):
  1. Cache: WeCom downloads some attachments lazily, so the file may appear in
     Cache after the record was archived with ``available=false``. Matched
     strictly by size + md5.
  2. CDN: WeChat/WeCom interop messages (content_type=101) carry an ``imunion``
     ``tpdownloadmedia`` URL + ``auth_key`` + ``aes_key`` in ``file.db``. The
     original can be fetched and AES-128-ECB decrypted directly (see
     cdn_download.py), with no manual click and no login cookie required.

On success the original is copied into the full archive's attachments/,
``media`` is refreshed via media.inspect(), ``parsed_content``/manifest status
reset to ``pending`` so the strict content-based AI analyzer re-runs, and any
stale ai-media-failed result block is removed. Incremental sets are immutable.
"""

import glob
import hashlib
import json
import os
import sqlite3
import tempfile
from collections import defaultdict
from typing import Any

from . import cdn_download, collector, config, media, store

# Recognised magic headers used to validate a CDN download when its md5 differs
# from the value recorded in file_table4 (WeCom may serve a different encoding).
_MAGIC = (
    b"\xff\xd8\xff",        # JPEG
    b"\x89PNG\r\n\x1a\n",   # PNG
    b"GIF87a", b"GIF89a",   # GIF
    b"RIFF",                # WEBP / WAV
    b"%PDF",                # PDF
    b"PK\x03\x04",          # ZIP / OOXML
    b"\x1a\x45\xdf\xa3",    # WebM / MKV
    b"ftyp",                # MP4 (offset 4)
)


def _md5_file(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _cache_size_index(media_dir: str | None) -> dict[int, list[tuple[str, str]]]:
    idx: dict[int, list[tuple[str, str]]] = defaultdict(list)
    if not media_dir or not os.path.isdir(media_dir):
        return idx
    for root, _, files in os.walk(media_dir):
        for name in files:
            full = os.path.join(root, name)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            idx[size].append((os.path.relpath(full, media_dir).replace(os.sep, "/"), full))
    return idx


def _file_db_index(decrypted_dir: str) -> dict[tuple[int, int], tuple[str, bytes]]:
    """Map (message_id, file_index) -> (server_id, info_extension)."""
    path = os.path.join(decrypted_dir, "file.db")
    out: dict[tuple[int, int], tuple[str, bytes]] = {}
    if not os.path.isfile(path):
        return out
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        for r in conn.execute(
            "SELECT message_id, file_index, server_id, info_extension FROM file_table4"
        ):
            out[(int(r[0] or 0), int(r[1] or 0))] = (r[2] or "", r[3] or b"")
        conn.close()
    except sqlite3.Error:
        pass
    return out


def _plausible(data: bytes, expect_size: int, expect_md5: str) -> bool:
    """Accept a CDN download as a genuine original.

    WeCom CDN may serve the full-resolution original while ``file_table4``
    records a compressed/thumbnail size+md5, so exact hash/size match is not
    required. A valid file magic header proves the decrypted bytes are a real
    media file (not garbage from a wrong key).
    """
    if expect_md5 and hashlib.md5(data).hexdigest() == expect_md5.lower():
        return True
    if not data or len(data) < 16:
        return False
    head = data[:16]
    return any(head.startswith(m) or m in head for m in _MAGIC)


def _find_in_cache(rec: dict, size_idx: dict[int, list[tuple[str, str]]]):
    m = rec.get("media", {})
    t = rec.get("traceability", {})
    size = int(m.get("size_bytes") or t.get("original_size") or 0)
    md5 = (m.get("md5") or t.get("original_md5") or "").lower()
    if not size or not md5:
        return None
    for cache_rel, full in size_idx.get(size, []):
        try:
            if _md5_file(full) == md5:
                return full, cache_rel
        except OSError:
            continue
    return None


def _download_from_cdn(rec: dict, fdb_idx: dict) -> tuple[bytes, str] | None:
    t = rec.get("traceability", {})
    mid = int(t.get("message_id") or 0)
    fi = int(t.get("file_index") or 0)
    row = fdb_idx.get((mid, fi))
    if not row:
        return None
    creds = cdn_download.parse_cdn_credentials(row[1], row[0])
    if not creds:
        return None
    expect_md5 = (rec.get("media", {}).get("md5") or t.get("original_md5") or "").lower()
    expect_size = int(t.get("original_size") or rec.get("media", {}).get("size_bytes") or 0)
    try:
        res = cdn_download.download_cdn(creds, expect_md5)
    except Exception:  # noqa: BLE001 - network/CDN failures are non-fatal
        return None
    data = res["data"]
    if not _plausible(data, expect_size, expect_md5):
        return None
    return data, "cdn:tpdownloadmedia"


def backfill_missing(media_dir: str | None = None,
                     archive_root: str | None = None,
                     decrypted_dir: str | None = None,
                     remove_failed_results: bool = True,
                     use_cdn: bool = True) -> dict[str, Any]:
    """Backfill available=false records from Cache and/or CDN."""
    root = store.ensure_root(archive_root)
    full_dir = store.ensure_archive_set(config.full_archive_dir(root))
    cache_dir = media_dir or os.environ.get("WECOM_MEDIA_DIR") or os.environ.get("WECOM_MEDIA_ROOT")
    size_idx = _cache_size_index(cache_dir)
    dec_dir = decrypted_dir or os.path.join(ROOT, "wxwork_decrypted")
    fdb_idx = _file_db_index(dec_dir) if use_cdn else {}

    rec_paths = glob.glob(os.path.join(full_dir, "records", "*", "*.json"))
    # (rp, rec, source_kind, cache_rel_or_bytes)
    candidates: list[tuple] = []
    for rp in rec_paths:
        try:
            rec = json.load(open(rp, encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if rec.get("media", {}).get("available") is not False:
            continue
        found = _find_in_cache(rec, size_idx)
        if found:
            candidates.append((rp, rec, "cache", found))
            continue
        if use_cdn:
            cdn = _download_from_cdn(rec, fdb_idx)
            if cdn:
                candidates.append((rp, rec, "cdn", cdn))

    backfilled_ids: list[str] = []
    for rp, rec, kind, payload in candidates:
        rid = rec["record_id"]
        t = rec["traceability"]
        m = rec["media"]
        rel = t.get("original_attachment_rel")
        if not rel:
            continue
        if kind == "cache":
            src, cache_rel = payload
            if not store.copy_original(src, full_dir, rel):
                continue
            actual_md5 = (m.get("md5") or t.get("original_md5") or "").lower()
        else:
            data, cache_rel = payload
            dst = os.path.join(full_dir, *rel.split("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            tmp = f"{dst}.tmp-{os.getpid()}"
            try:
                with open(tmp, "wb") as f:
                    f.write(data)
                store._replace(tmp, dst)
            except OSError:
                if os.path.exists(tmp):
                    os.remove(tmp)
                continue
            actual_md5 = hashlib.md5(data).hexdigest()
        name = t.get("original_name") or os.path.basename(rel.split("__", 1)[-1])
        new_media = media.inspect(
            os.path.join(full_dir, *rel.split("/")), m.get("kind", "file"),
            name, os.path.getsize(os.path.join(full_dir, *rel.split("/"))),
            actual_md5, voice_transcript=m.get("voice_transcript_wecom", ""),
        )
        rec["media"] = new_media
        t["source_cache_rel"] = cache_rel
        t["original_md5"] = actual_md5
        rec["parsed_content"] = {
            "status": "pending", "media_content": "", "transcript": "",
            "semantic_summary": "", "analyzer": "",
        }
        store.atomic_write(rp, rec)
        backfilled_ids.append(rid)

    if backfilled_ids:
        store.batch_update_manifest_status(full_dir, backfilled_ids, "pending")
        store.rebuild_index(full_dir)
        if remove_failed_results:
            _drop_failed_results(set(backfilled_ids))

    return {
        "backfilled": len(backfilled_ids),
        "record_ids": backfilled_ids,
        "cache_files_scanned": sum(len(v) for v in size_idx.values()),
        "cdn_rows": len(fdb_idx),
    }


ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _drop_failed_results(rids: set[str]) -> None:
    """Remove stale ai-media-failed blocks so ai_media_analyze.py re-analyzes."""
    proj = os.path.dirname(ROOT)
    result_file = os.path.join(proj, "_analysis_work", "ai_media_results_20261228.jsonl")
    if not os.path.isfile(result_file):
        return
    lines = []
    changed = False
    for line in open(result_file, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            lines.append(line)
            continue
        if obj.get("rid") in rids:
            changed = True
            continue
        lines.append(line)
    if changed:
        tmp = result_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, result_file)


if __name__ == "__main__":
    from . import config as _cfg
    res = backfill_missing(
        media_dir=os.environ.get("WECOM_MEDIA_DIR") or os.environ.get("WECOM_MEDIA_ROOT"),
        archive_root=_cfg.archive_root(),
    )
    print(json.dumps({k: v for k, v in res.items() if k != "record_ids"}, ensure_ascii=False))
    if res["record_ids"]:
        print("backfilled ids:", ", ".join(res["record_ids"]))
