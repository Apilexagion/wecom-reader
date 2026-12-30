"""Phase 2 (semantic): merge WorkBuddy/cloud-model analysis into archived records.

The analysis payload is a JSON object mapping record_id -> analysis block:
{
  "<record_id>": {
    "media_content": "...",          # 文件内容/画面描述/语音转写与语义
    "transcript": "...",             # 语音转写（若有）
    "semantic_summary": "...",       # 语义内容概括
    "context_summary": "...",        # 结合前后文的会话摘要
    "business_category": "...",      # 业务分类（预设之一）
    "free_tags": ["..."],            # 自由标签
    "flow_stage": "...",             # 流程节点/进度判断
    "doc_slot": "...",               # 文档版本归类（如 平面图第一版）
    "rationale": "..."               # 判断依据
  }
}
"""

import json
import os
from typing import Any

from . import config, store


def _iter_archive_sets(root: str) -> list[str]:
    out = []
    if not os.path.isdir(root):
        return out
    for name in sorted(os.listdir(root)):
        p = os.path.join(root, name)
        if os.path.isdir(p) and os.path.isfile(os.path.join(p, store.MANIFEST_FILE)):
            out.append(p)
    return out


def apply_analysis(analysis: dict[str, Any], archive_root: str | None = None,
                   clear_pending: bool = True) -> dict[str, Any]:
    """Merge analysis results into matching records across all archive sets."""
    root = os.path.abspath(archive_root or config.archive_root())
    sets = _iter_archive_sets(root)
    updated = 0
    missing: list[str] = []
    now = config.now_iso()

    # Read every manifest once (SMB round-trips are expensive) and index by rid.
    rid_to_locations: dict[str, list[tuple[str, str]]] = {}
    for aset in sets:
        for rid, entry in store.read_manifest(aset).items():
            rid_to_locations.setdefault(rid, []).append((aset, entry.get("project_slug", "")))

    changed_ids_by_set: dict[str, list[str]] = {aset: [] for aset in sets}
    for rid, block in analysis.items():
        if rid not in rid_to_locations:
            missing.append(rid)
            continue
        category = block.get("business_category", "")
        if category and category not in config.BUSINESS_CATEGORIES:
            # Still allow free-form category, but prefer taxonomy.
            pass
        hit = False
        for aset, slug in rid_to_locations[rid]:
            rp = store.record_path(aset, slug, rid)
            if not os.path.isfile(rp):
                continue
            with open(rp, "r", encoding="utf-8") as f:
                rec = json.load(f)
            rec["parsed_content"].update({
                "status": "done",
                "media_content": block.get("media_content", ""),
                "transcript": block.get("transcript", rec["parsed_content"].get("transcript", "")),
                "semantic_summary": block.get("semantic_summary", ""),
                "analyzer": block.get("analyzer", "WorkBuddy"),
            })
            rec["context"]["summary"] = block.get("context_summary", "")
            rec["judgment"].update({
                "status": "done",
                "business_category": category,
                "free_tags": block.get("free_tags", []),
                "flow_stage": block.get("flow_stage", ""),
                "doc_slot": block.get("doc_slot", ""),
                "rationale": block.get("rationale", ""),
            })
            rec["meta"]["analyzed_at"] = now
            store.atomic_write(rp, rec)
            changed_ids_by_set[aset].append(rid)
            hit = True
        if hit:
            updated += 1

    # Rewrite each manifest once instead of once per record.
    for aset, ids in changed_ids_by_set.items():
        if ids:
            store.batch_update_manifest_status(aset, ids, "done")

    for aset in sets:
        store.rebuild_index(aset)

    if clear_pending and updated:
        pending_path = os.path.join(root, store.PENDING_FILE)
        if os.path.isfile(pending_path):
            with open(pending_path, "r", encoding="utf-8") as f:
                pending = json.load(f)
            remain = [r for r in pending.get("record_ids", []) if r not in analysis]
            pending["record_ids"] = remain
            pending["count"] = len(remain)
            store.atomic_write(pending_path, pending)

    return {"updated": updated, "missing_ids": missing, "archive_root": root}


def apply_file(analysis_path: str, archive_root: str | None = None) -> dict[str, Any]:
    with open(analysis_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict) and "analysis" in data:
        data = data["analysis"]
    return apply_analysis(data, archive_root=archive_root)
