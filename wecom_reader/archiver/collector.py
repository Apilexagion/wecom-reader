"""Phase 1 (deterministic): collect attachment records + context, dedup, archive.

Source of truth is the host-decrypted SQLite set. Docker cannot read WXWork
process memory, so this runs on the Windows host alongside the watch daemon.
"""

import hashlib
import json
import os
import re
import sqlite3
from collections import defaultdict
from datetime import datetime
from typing import Any

from ..db.contact import build_user_map
from ..db.message import _parse_content
from . import config, media, store


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _safe_name(name: str, fallback: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", os.path.basename(str(name or "").replace("\\", "/")))
    cleaned = cleaned.strip(" .")[:120] or fallback
    return cleaned


_HEX_RUN = re.compile(r"[0-9a-fA-F]{24,}")


def _clean_text(text: str, content_type: int | None = None) -> str:
    """Drop protobuf/hex residue from content so context stays readable."""
    s = str(text or "").strip()
    s = _HEX_RUN.sub("", s)
    s = re.sub(r"\n{2,}", "\n", s).strip()
    # If almost nothing readable remains, use a type-based placeholder.
    readable = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff" or ch.isalpha())
    if readable < 4:
        placeholders = {16: "[语音消息]", 14: "[图片]", 15: "[图片/文件]",
                        22: "[视频]", 36: "[合并转发]", 101: "[应用消息]"}
        return placeholders.get(content_type, "[媒体/二进制消息]")
    return s


def _media_index(media_dir: str | None) -> dict[str, dict[str, list[dict]]]:
    """Index cache files by size / name / stem (mirrors reader._ensure_media_index)."""
    idx: dict[str, dict[str, list[dict]]] = {"size": {}, "name": {}, "stem": {}}
    if not media_dir or not os.path.isdir(media_dir):
        return idx
    for root, _, files in os.walk(media_dir):
        for name in files:
            full = os.path.join(root, name)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            rel = os.path.relpath(full, media_dir).replace(os.sep, "/")
            top = rel.split("/", 1)[0].casefold()
            item = {"path": rel, "name": name.casefold(), "size": size, "top": top, "_full": full}
            idx["size"].setdefault(size, []).append(item)
            idx["name"].setdefault(item["name"], []).append(item)
            idx["stem"].setdefault(os.path.splitext(item["name"])[0], []).append(item)
    return idx


def _resolve_cache(row: sqlite3.Row, kind: str, idx: dict) -> str | None:
    """Locate a cache file by exact size/name, preferring the matching kind dir.

    WeCom sometimes stores an image under Cache/File (or vice versa), so a
    strict ``top == kind_dir`` filter can miss real originals. When the row
    carries an md5, verify candidates by hash to avoid mis-pairing files of
    identical size. Returns a Cache-relative path or None.
    """
    kind_dir = {"image": "image", "video": "video", "voice": "voice", "file": "file"}[kind]
    target = int(row["size"] or 0)
    md5 = (row["md5"] or "").lower()

    cands = list(idx["size"].get(target, []))
    if not cands and row["name"]:
        cands = list(idx["name"].get((row["name"] or "").casefold(), []))
    if not cands and row["name"]:
        cands = list(idx["stem"].get(os.path.splitext((row["name"] or "").casefold())[0], []))
    if not cands:
        return None

    # Prefer same-kind dir, then exact size, then smaller size delta.
    cands.sort(key=lambda i: (i["top"] != kind_dir, abs(i["size"] - target)))
    if md5:
        for item in cands:
            if item["size"] != target:
                continue
            try:
                if media.file_hash(item["_full"]) == md5:
                    return item["path"]
            except OSError:
                continue
        # md5 present but no exact-size candidate matched -> do not guess by name
        return None
    return cands[0]["path"]


def _archive_candidate(media_archive_dir: str, row: sqlite3.Row, kind: str) -> str | None:
    """Locate an already-synced copy in reader's media_archive."""
    cid = str(row["conversation_id"] or "")
    conv_key = hashlib.sha1(cid.encode("utf-8")).hexdigest()[:16]
    fallback = {"image": "image.jpg", "video": "video.mp4", "voice": "voice.silk", "file": "attachment.bin"}[kind]
    sname = _safe_name(row["name"], fallback)
    rel = os.path.join(conv_key, f"{int(row['message_id'])}_{int(row['file_index'])}_{sname}")
    full = os.path.join(media_archive_dir, *rel.split("/"))
    return full if os.path.isfile(full) else None


def _record_id(row: sqlite3.Row) -> str:
    key = "|".join([
        str(row["conversation_id"] or ""),
        str(row["message_id"]),
        str(row["file_index"]),
        (row["md5"] or "").lower(),
        str(row["size"] or 0),
    ])
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


def _load_messages(mdb: str) -> dict[int, dict]:
    conn = _connect(mdb)
    out: dict[int, dict] = {}
    try:
        for r in conn.execute(
            "SELECT message_id, server_id, sequence, sender_id, conversation_id, "
            "content_type, send_time, content FROM message_table"
        ):
            out[int(r["message_id"])] = {
                "message_id": int(r["message_id"]),
                "server_id": r["server_id"],
                "sequence": r["sequence"],
                "sender_id": r["sender_id"],
                "conversation_id": r["conversation_id"],
                "content_type": r["content_type"],
                "send_time": r["send_time"],
                "text": _clean_text(_parse_content(r["content"]), r["content_type"]),
            }
    finally:
        conn.close()
    return out


def _load_conversations(sdb: str) -> dict[str, str]:
    conn = _connect(sdb)
    out: dict[str, str] = {}
    try:
        for r in conn.execute("SELECT id, name FROM conversation_table"):
            out[str(r["id"])] = r["name"] or ""
    finally:
        conn.close()
    return out


def _load_voice2text(mdb: str) -> dict[int, str]:
    """Map WeCom's built-in voice transcript to message_table.message_id.

    msg_voice2text.message_id actually stores message_table.server_id.
    """
    conn = _connect(mdb)
    out: dict[int, str] = {}
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='msg_voice2text'").fetchone():
            return out
        server_to_mid = {
            int(r["server_id"]): int(r["message_id"])
            for r in conn.execute("SELECT message_id, server_id FROM message_table")
            if r["server_id"] is not None
        }
        for r in conn.execute("SELECT message_id, text FROM msg_voice2text"):
            if r["text"]:
                sid = int(r["message_id"])
                out[server_to_mid.get(sid, sid)] = r["text"]
    finally:
        conn.close()
    return out


def _context_window(messages: list[dict], target_id: int, window: int,
                    user_map: dict[int, str]) -> dict[str, Any]:
    """Surrounding messages in the same conversation, ordered by send_time/sequence."""
    target = next((m for m in messages if m["message_id"] == target_id), None)
    if not target:
        return {"window": window, "before": [], "after": [], "summary": ""}
    cid = target["conversation_id"]
    same = [m for m in messages if m["conversation_id"] == cid]
    same.sort(key=lambda m: (m["send_time"] or 0, m["sequence"] or 0, m["message_id"]))
    pos = next((i for i, m in enumerate(same) if m["message_id"] == target_id), None)
    if pos is None:
        return {"window": window, "before": [], "after": [], "summary": ""}

    def fmt(m):
        return {
            "message_id": m["message_id"],
            "sender_id": m["sender_id"],
            "sender": user_map.get(int(m["sender_id"] or 0), str(m["sender_id"] or "")),
            "send_time": m["send_time"],
            "send_time_iso": config.ts_to_iso(m["send_time"]),
            "content_type": m["content_type"],
            "text": (m["text"] or "")[:500],
        }

    before = [fmt(m) for m in same[max(0, pos - window):pos]]
    after = [fmt(m) for m in same[pos + 1:pos + 1 + window]]
    return {"window": window, "before": before, "after": after, "summary": ""}


def refresh_transcripts(decrypted_dir: str, archive_root: str | None = None) -> dict:
    """Backfill WeCom voice transcripts into already-archived records."""
    root = os.path.abspath(archive_root or config.archive_root())
    full_dir = config.full_archive_dir(root)
    voice2text = _load_voice2text(os.path.join(decrypted_dir, "message.db"))
    updated = 0
    for rid, entry in store.read_manifest(full_dir).items():
        if entry.get("kind") != "voice":
            continue
        mid = int(entry.get("message_id") or 0)
        text = voice2text.get(mid, "")
        if not text:
            continue
        rp = store.record_path(full_dir, entry.get("project_slug", ""), rid)
        if not os.path.isfile(rp):
            continue
        with open(rp, "r", encoding="utf-8") as f:
            rec = json.load(f)
        rec["media"]["voice_transcript_wecom"] = text
        if rec["parsed_content"]["status"] != "done":
            rec["parsed_content"]["transcript"] = text
        store.atomic_write(rp, rec)
        # Mirror to all incremental sets
        for name in os.listdir(root):
            p = os.path.join(root, name)
            if name == config.FULL_ARCHIVE_NAME or not os.path.isdir(p):
                continue
            ip = store.record_path(p, entry.get("project_slug", ""), rid)
            if os.path.isfile(ip):
                store.atomic_write(ip, rec)
        updated += 1
    return {"voice_transcripts_backfilled": updated, "total_voice_in_db": len(voice2text)}


def collect(
    decrypted_dir: str,
    media_dir: str | None = None,
    media_archive_dir: str | None = None,
    archive_root: str | None = None,
    context_window: int = 5,
    max_records: int | None = None,
) -> dict[str, Any]:
    """Collect new attachment records into full + incremental archive sets.

    Returns a summary dict with counts, time1/time2, and pending batch id.
    """
    root = store.ensure_root(archive_root)
    full_dir = store.ensure_archive_set(config.full_archive_dir(root))
    full_manifest = store.read_manifest(full_dir)

    mdb = os.path.join(decrypted_dir, "message.db")
    fdb = os.path.join(decrypted_dir, "file.db")
    sdb = os.path.join(decrypted_dir, "session.db")
    udb = os.path.join(decrypted_dir, "user.db")
    for p in (mdb, fdb, sdb):
        if not os.path.isfile(p):
            raise FileNotFoundError(f"decrypted database missing: {p}")

    messages = _load_messages(mdb)
    by_conv: dict[str, list[dict]] = defaultdict(list)
    for m in messages.values():
        by_conv[str(m["conversation_id"] or "")].append(m)
    conv_names = _load_conversations(sdb)
    user_map = build_user_map(udb) if os.path.isfile(udb) else {}
    voice2text = _load_voice2text(mdb)
    cache_idx = _media_index(media_dir)

    # Read all file rows.
    fconn = _connect(fdb)
    try:
        rows = list(fconn.execute("SELECT * FROM file_table4 ORDER BY message_id, file_index"))
    finally:
        fconn.close()

    new_records: list[tuple[dict, dict, str, str | None]] = []
    for row in rows:
        rid = _record_id(row)
        if rid in full_manifest:
            continue  # already archived -> excluded from incremental
        mid = int(row["message_id"])
        msg = messages.get(mid)
        if not msg:
            continue
        kind = media.media_kind(int(row["message_type"] or 0), row["name"] or "")
        cid = str(row["conversation_id"] or msg["conversation_id"] or "")
        project = conv_names.get(cid) or f"会话 {cid[:16]}"
        slug = config.safe_slug(project)

        # Locate original file: reader media_archive first, then Cache.
        src = _archive_candidate(media_archive_dir, row, kind) if media_archive_dir else None
        source_cache_rel = None
        if not src:
            source_cache_rel = _resolve_cache(row, kind, cache_idx)
            if source_cache_rel and media_dir:
                src = os.path.join(media_dir, *source_cache_rel.split("/"))
        fallback = {"image": "image.jpg", "video": "video.mp4", "voice": "voice.silk", "file": "attachment.bin"}[kind]
        sname = _safe_name(row["name"], fallback)
        att_rel = store.attachment_rel_path(slug, rid, sname)

        md5 = (row["md5"] or "").lower()
        if src and os.path.isfile(src):
            if not md5:
                md5 = media.file_hash(src)
            info = media.inspect(
                src, kind, row["name"] or sname, row["size"] or 0, md5,
                voice_transcript=voice2text.get(mid, ""),
            )
        else:
            info = media.inspect(
                None, kind, row["name"] or sname, row["size"] or 0, md5,
                voice_transcript=voice2text.get(mid, ""),
            )

        ctx = _context_window(by_conv.get(cid, []), mid, context_window, user_map)
        sender_id = int(msg["sender_id"] or 0)
        record = {
            "record_id": rid,
            "schema_version": config.SCHEMA_VERSION,
            "traceability": {
                "message_id": mid,
                "server_id": msg["server_id"],
                "sequence": msg["sequence"],
                "conversation_id": cid,
                "project_name": project,
                "project_slug": slug,
                "sender_id": sender_id,
                "sender": user_map.get(sender_id, str(sender_id) if sender_id else ""),
                "send_time": msg["send_time"],
                "send_time_iso": config.ts_to_iso(msg["send_time"]),
                "message_content_type": msg["content_type"],
                "message_text": (msg["text"] or "")[:2000],
                "file_index": row["file_index"],
                "file_message_type": row["message_type"],
                "original_name": row["name"] or "",
                "original_md5": md5,
                "original_size": row["size"] or 0,
                "original_attachment_rel": att_rel,
                "source_cache_rel": source_cache_rel or "",
                "source_archive_rel": os.path.relpath(src, media_archive_dir).replace(os.sep, "/")
                    if (src and media_archive_dir and os.path.isfile(src)) else "",
            },
            "media": info,
            "parsed_content": {
                "status": "pending",
                "media_content": "",
                "transcript": voice2text.get(mid, ""),
                "semantic_summary": "",
                "analyzer": "",
            },
            "context": ctx,
            "judgment": {
                "status": "pending",
                "business_category": "",
                "free_tags": [],
                "flow_stage": "",
                "doc_slot": "",
                "rationale": "",
            },
            "meta": {
                "collected_at": config.now_iso(),
                "analyzed_at": "",
                "source_db": "wxwork_decrypted",
            },
        }
        manifest_entry = {
            "record_id": rid,
            "message_id": mid,
            "conversation_id": cid,
            "project_name": project,
            "project_slug": slug,
            "send_time": msg["send_time"],
            "send_time_iso": config.ts_to_iso(msg["send_time"]),
            "file_index": row["file_index"],
            "kind": kind,
            "md5": md5,
            "original_name": row["name"] or "",
            "original_attachment_rel": att_rel,
            "analysis_status": "pending",
            "collected_at": record["meta"]["collected_at"],
        }
        new_records.append((record, manifest_entry, slug, src))
        if max_records and len(new_records) >= max_records:
            break

    if not new_records:
        return {
            "new_records": 0,
            "total_archived": len(full_manifest),
            "incremental_dir": None,
            "time1": None,
            "time2": None,
            "pending_batch": None,
        }

    # Determine incremental time window from collected records' send_time.
    times = [int(r["traceability"]["send_time"] or 0) for r, *_ in new_records]
    times = [t for t in times if t > 0]
    t1 = datetime.fromtimestamp(min(times), config.CST) if times else datetime.now(config.CST)
    t2 = datetime.fromtimestamp(max(times), config.CST) if times else datetime.now(config.CST)
    inc_name = config.incremental_dir_name(t1, t2)
    inc_dir = store.ensure_archive_set(os.path.join(root, inc_name))

    # Write records + originals to BOTH full and incremental sets.
    full_entries: list[dict] = []
    inc_entries: list[dict] = []
    for record, mentry, slug, src in new_records:
        rid = record["record_id"]
        if src and os.path.isfile(src):
            store.copy_original(src, full_dir, record["traceability"]["original_attachment_rel"])
            store.copy_original(src, inc_dir, record["traceability"]["original_attachment_rel"])
        rp = store.record_path(full_dir, slug, rid)
        ip = store.record_path(inc_dir, slug, rid)
        store.atomic_write(rp, record)
        store.atomic_write(ip, record)
        full_entries.append(mentry)
        inc_entries.append(mentry)

    store.append_manifest(full_dir, full_entries)
    store.append_manifest(inc_dir, inc_entries)
    store.rebuild_index(full_dir)
    store.rebuild_index(inc_dir)

    batch_id = f"{t1:%Y%m%d_%H%M%S}_to_{t2:%Y%m%d_%H%M%S}"
    store.write_pending(
        root, batch_id, [r["record_id"] for r, *_ in new_records],
        extra={"incremental_dir": inc_name, "full_dir": config.FULL_ARCHIVE_NAME},
    )
    return {
        "new_records": len(new_records),
        "total_archived": len(full_manifest) + len(new_records),
        "incremental_dir": inc_name,
        "time1": t1.isoformat(timespec="seconds"),
        "time2": t2.isoformat(timespec="seconds"),
        "pending_batch": batch_id,
        "archive_root": root,
    }
