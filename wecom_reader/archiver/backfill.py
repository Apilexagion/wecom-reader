"""Backfill originals that arrived in WeCom Cache *after* initial archival.

WeCom downloads some attachments lazily (e.g. tapped-to-view images, or files
that finish syncing later). The collector dedups by ``record_id`` and skips
already-archived rows, so a record once written with ``available=false`` would
never pick up its original even after the file appears in Cache.

This module scans existing ``available=false`` records in the full archive,
matches them against Cache strictly by size + md5, and when found:
  * copies the original into the full archive's attachments/
  * refreshes ``media`` via media.inspect() and ``traceability.source_cache_rel``
  * resets ``parsed_content.status`` to ``pending`` so the strict content-based
    AI analyzer re-runs on the now-available original
  * resets the manifest ``analysis_status`` to ``pending`` and rebuilds index

Only the full archive is modified (incremental sets are immutable snapshots).
"""

import glob
import hashlib
import json
import os
from collections import defaultdict
from typing import Any

from . import collector, config, media, store


def _md5_file(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _cache_size_index(media_dir: str | None) -> dict[int, list[tuple[str, str]]]:
    """Map file size -> [(cache_rel_path, full_path)] for all Cache files."""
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


def _find_original(rec: dict, size_idx: dict[int, list[tuple[str, str]]],
                   media_dir: str):
    """Return (src_full_path, cache_rel_path) if a strict size+md5 match exists."""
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


def backfill_missing(media_dir: str | None = None,
                     archive_root: str | None = None,
                     remove_failed_results: bool = True) -> dict[str, Any]:
    """Backfill available=false records whose original is now in Cache."""
    root = store.ensure_root(archive_root)
    full_dir = store.ensure_archive_set(config.full_archive_dir(root))
    cache_dir = media_dir or os.environ.get("WECOM_MEDIA_DIR") or os.environ.get("WECOM_MEDIA_ROOT")
    size_idx = _cache_size_index(cache_dir)

    rec_paths = glob.glob(os.path.join(full_dir, "records", "*", "*.json"))
    candidates: list[tuple[str, dict, str, str]] = []
    for rp in rec_paths:
        try:
            rec = json.load(open(rp, encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if rec.get("media", {}).get("available") is not False:
            continue
        found = _find_original(rec, size_idx, cache_dir)
        if found:
            candidates.append((rp, rec, found[0], found[1]))

    backfilled_ids: list[str] = []
    for rp, rec, src, cache_rel in candidates:
        rid = rec["record_id"]
        t = rec["traceability"]
        m = rec["media"]
        rel = t.get("original_attachment_rel")
        if not rel:
            continue
        if not store.copy_original(src, full_dir, rel):
            continue
        new_media = media.inspect(
            src, m.get("kind", "file"),
            t.get("original_name") or os.path.basename(rel.split("__", 1)[-1]),
            int(t.get("original_size") or m.get("size_bytes") or 0),
            (m.get("md5") or t.get("original_md5") or "").lower(),
            voice_transcript=m.get("voice_transcript_wecom", ""),
        )
        rec["media"] = new_media
        t["source_cache_rel"] = cache_rel
        rec["parsed_content"] = {
            "status": "pending",
            "media_content": "",
            "transcript": "",
            "semantic_summary": "",
            "analyzer": "",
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
    }


def _drop_failed_results(rids: set[str]) -> None:
    """Remove stale ai-media-failed blocks so ai_media_analyze.py re-analyzes."""
    # backfill.py lives at <repo>/wecom_reader/archiver/backfill.py
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    proj = os.path.dirname(repo)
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
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    from . import config as _cfg
    res = backfill_missing(media_dir=os.environ.get("WECOM_MEDIA_DIR")
                           or os.environ.get("WECOM_MEDIA_ROOT"),
                           archive_root=_cfg.archive_root())
    print(json.dumps({k: v for k, v in res.items() if k != "record_ids"}, ensure_ascii=False))
    if res["record_ids"]:
        print("backfilled ids:", ", ".join(res["record_ids"]))
