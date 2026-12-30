"""Auto-summary engine for newly arrived incremental attachment records.

Designed to run automatically on every increment (no cloud model needed for the
basic pass): derives a readable summary from deterministic media facts + message
context + available transcripts/text. Deep vision/semantic analysis remains a
manual, WorkBuddy-driven operation triggered by the user.
"""

import json
import os
from collections import Counter

from . import config, store

KIND_CN = {"image": "图片", "file": "文件", "video": "视频", "voice": "语音"}


def summarize_record(rec: dict) -> dict:
    """Return an analysis block for one record (auto mode)."""
    m = rec["media"]
    kind = m["kind"]
    t = rec["traceability"]
    name = t.get("original_name") or ""
    ctx = rec["context"]
    before_texts = [c["text"] for c in ctx.get("before", []) if c.get("text") and not c["text"].startswith("[")]
    after_texts = [c["text"] for c in ctx.get("after", []) if c.get("text") and not c["text"].startswith("[")]
    near = "；".join((before_texts[-2:] + after_texts[:2]))[:220]

    # Media content from deterministic facts
    if not m["available"]:
        media_content = f"{KIND_CN.get(kind, kind)}附件（本机缓存中不存在，仅保留元信息与追溯关联）"
    elif kind == "voice":
        tr = m.get("voice_transcript_wecom", "")
        media_content = ("语音转写：" + tr) if tr else f"语音消息（{m['size_bytes']} 字节，待转写）"
    elif kind == "file":
        ex = m.get("text_excerpt", "")
        media_content = (f"文件内容节选：{ex[:400]}") if ex else f"文件 {name or '未命名'}（{m.get('extension') or '无扩展名'}，{m['size_bytes']} 字节）"
    elif kind == "video":
        media_content = f"视频 {name or 'mp4'}（{m['size_bytes']} 字节，画面待识别）"
    else:
        dim = f"{m.get('width') or '?'}×{m.get('height') or '?'}"
        media_content = f"图片 {name or '未命名'}（{dim}，画面待识别）"

    summary = f"{t.get('sender', '')} 在「{t.get('project_name', '')}」发送{KIND_CN.get(kind, kind)}"
    if name:
        summary += f"「{name}」"
    if m.get("voice_transcript_wecom"):
        summary += f"：{m['voice_transcript_wecom'][:120]}"
    elif m.get("text_excerpt"):
        summary += f"：{m['text_excerpt'][:100].replace(chr(10), ' ')}"
    else:
        summary += "。"

    ctx_summary = f"项目「{t.get('project_name', '')}」；前后文：{near}" if near else f"项目「{t.get('project_name', '')}」，无可读文本前后文。"

    return {
        "media_content": media_content,
        "transcript": m.get("voice_transcript_wecom", ""),
        "semantic_summary": summary,
        "context_summary": ctx_summary,
        "business_category": "",  # reserved for manual/deep AI analysis
        "free_tags": [],
        "flow_stage": "",
        "doc_slot": "",
        "rationale": "增量自动摘要（确定性解析+上下文），深度AI识别待手动触发",
        "analyzer": "auto-summary",
    }


def auto_summarize_pending(archive_root: str | None = None) -> dict:
    """Apply auto-summary to all pending records in full archive.

    Batched for SMB safety: manifests are read once, statuses updated once
    per archive set (per-record rewrites caused PermissionError storms).
    """
    root = os.path.abspath(archive_root or config.archive_root())
    full = config.full_archive_dir(root)
    sets = [os.path.join(root, n) for n in os.listdir(root)
            if os.path.isdir(os.path.join(root, n)) and os.path.isfile(os.path.join(root, n, store.MANIFEST_FILE))]
    full_man = store.read_manifest(full)
    set_mans = {s: (full_man if s == full else store.read_manifest(s)) for s in sets}
    updated = 0
    status_updates = {s: [] for s in sets}
    for rid, entry in full_man.items():
        if entry.get("analysis_status") == "done":
            continue
        rp = store.record_path(full, entry.get("project_slug", ""), rid)
        if not os.path.isfile(rp):
            continue
        rec = json.load(open(rp, encoding="utf-8"))
        blk = summarize_record(rec)
        rec["parsed_content"].update({
            "status": "auto",
            "media_content": blk["media_content"],
            "transcript": blk["transcript"],
            "semantic_summary": blk["semantic_summary"],
            "analyzer": blk["analyzer"],
        })
        rec["context"]["summary"] = blk["context_summary"]
        rec["judgment"]["rationale"] = blk["rationale"]
        rec["meta"]["analyzed_at"] = config.now_iso()
        # mirror to every set containing this rid
        for aset in sets:
            ip = store.record_path(aset, entry.get("project_slug", ""), rid)
            if os.path.isfile(ip):
                store.atomic_write(ip, rec)
        for aset in sets:
            if rid in set_mans[aset]:
                status_updates[aset].append(rid)
        updated += 1
    for aset in sets:
        if status_updates[aset]:
            store.batch_update_manifest_status(aset, status_updates[aset], "auto")
        store.rebuild_index(aset)
    return {"auto_summarized": updated}
