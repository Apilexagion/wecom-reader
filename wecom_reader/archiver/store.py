"""Archive directory layout, manifest ledger (dedup), and traceability index."""

import json
import os
import shutil
import threading
from typing import Any, Iterable

from . import config

_WRITE_LOCK = threading.Lock()

RECORDS_DIR = "records"
ATTACHMENTS_DIR = "attachments"
MANIFEST_FILE = "manifest.jsonl"
INDEX_FILE = "index.json"
PENDING_FILE = "pending_analysis.json"


def ensure_root(root: str | None = None) -> str:
    """Create archive root (SMB) if missing. Returns absolute root path."""
    target = os.path.abspath(root or config.archive_root())
    os.makedirs(target, exist_ok=True)
    return target


def ensure_archive_set(path: str) -> str:
    """Create a full or incremental archive set directory."""
    os.makedirs(os.path.join(path, RECORDS_DIR), exist_ok=True)
    os.makedirs(os.path.join(path, ATTACHMENTS_DIR), exist_ok=True)
    return path


def _replace(tmp: str, path: str, tries: int = 6) -> None:
    """os.replace with retries: SMB shares transiently raise WinError 5/32."""
    import time
    last = None
    for i in range(tries):
        try:
            os.replace(tmp, path)
            return
        except OSError as exc:
            last = exc
            time.sleep(0.3 * (i + 1))
    raise last  # type: ignore[misc]


def _atomic_write_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    _replace(tmp, path)


def atomic_write(path: str, data: Any) -> None:
    """Thread-safe JSON write."""
    with _WRITE_LOCK:
        _atomic_write_json(path, data)


def _read_text(path: str, tries: int = 6) -> str:
    """Read a text file with retries: SMB shares transiently deny access."""
    import time
    last = None
    for i in range(tries):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
        except OSError as exc:
            last = exc
            time.sleep(0.3 * (i + 1))
    raise last  # type: ignore[misc]


def read_manifest(archive_set: str) -> dict[str, dict]:
    """Return {record_id: manifest_entry} from an archive set."""
    path = os.path.join(archive_set, MANIFEST_FILE)
    out: dict[str, dict] = {}
    if not os.path.isfile(path):
        return out
    for line in _read_text(path).splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
            rid = entry.get("record_id")
            if rid:
                out[rid] = entry
        except json.JSONDecodeError:
            continue
    return out


def append_manifest(archive_set: str, entries: Iterable[dict]) -> None:
    """Append manifest lines (dedup by record_id already ensured by caller)."""
    path = os.path.join(archive_set, MANIFEST_FILE)
    os.makedirs(archive_set, exist_ok=True)
    with _WRITE_LOCK:
        with open(path, "a", encoding="utf-8") as f:
            for entry in entries:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def update_manifest_status(archive_set: str, record_id: str, status: str) -> None:
    """Rewrite manifest.jsonl changing one entry's analysis_status."""
    path = os.path.join(archive_set, MANIFEST_FILE)
    if not os.path.isfile(path):
        return
    with _WRITE_LOCK:
        with open(path, "r", encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip()]
        out = []
        for ln in lines:
            try:
                entry = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if entry.get("record_id") == record_id:
                entry["analysis_status"] = status
            out.append(json.dumps(entry, ensure_ascii=False))
        tmp = f"{path}.tmp-{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
        _replace(tmp, path)


def batch_update_manifest_status(archive_set: str, record_ids: Iterable[str], status: str) -> None:
    """Rewrite manifest.jsonl once, updating status for many records."""
    ids = set(record_ids)
    if not ids:
        return
    path = os.path.join(archive_set, MANIFEST_FILE)
    if not os.path.isfile(path):
        return
    with _WRITE_LOCK:
        lines = [ln.strip() for ln in _read_text(path).splitlines() if ln.strip()]
        out = []
        for ln in lines:
            try:
                entry = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if entry.get("record_id") in ids:
                entry["analysis_status"] = status
            out.append(json.dumps(entry, ensure_ascii=False))
        tmp = f"{path}.tmp-{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
        _replace(tmp, path)


def rebuild_index(archive_set: str) -> dict:
    """Rebuild index.json from manifest entries: by_project / by_message / by_md5."""
    manifest = read_manifest(archive_set)
    idx: dict[str, Any] = {
        "archive_set": os.path.basename(archive_set),
        "updated_at": config.now_iso(),
        "total_records": len(manifest),
        "by_project": {},
        "by_message": {},
        "by_md5": {},
    }
    for rid, entry in manifest.items():
        proj = entry.get("project_name") or "unknown_project"
        mid = str(entry.get("message_id") or "")
        md5 = entry.get("md5") or ""
        idx["by_project"].setdefault(proj, []).append(rid)
        if mid:
            idx["by_message"].setdefault(mid, []).append(rid)
        if md5:
            idx["by_md5"].setdefault(md5, []).append(rid)
    atomic_write(os.path.join(archive_set, INDEX_FILE), idx)
    return idx


def record_path(archive_set: str, project_slug: str, record_id: str) -> str:
    return os.path.join(archive_set, RECORDS_DIR, project_slug, f"{record_id}.json")


def attachment_rel_path(project_slug: str, record_id: str, safe_name: str) -> str:
    """Relative path stored inside record & manifest (portable across full/incremental)."""
    return f"{ATTACHMENTS_DIR}/{project_slug}/{record_id}__{safe_name}"


def copy_original(src: str, archive_set: str, rel_path: str) -> bool:
    """Copy original attachment into archive set. Returns True on success."""
    dst = os.path.join(archive_set, *rel_path.split("/"))
    if os.path.isfile(dst) and os.path.getsize(dst) == os.path.getsize(src):
        return True
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = f"{dst}.tmp-{os.getpid()}"
    try:
        shutil.copy2(src, tmp)
        _replace(tmp, dst)
        return True
    except OSError:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        return False


def write_pending(root: str, batch_id: str, record_ids: list[str], extra: dict | None = None) -> str:
    """Write pending-analysis manifest for the semantic stage (WorkBuddy)."""
    payload = {
        "batch_id": batch_id,
        "created_at": config.now_iso(),
        "count": len(record_ids),
        "record_ids": record_ids,
        **(extra or {}),
    }
    path = os.path.join(root, PENDING_FILE)
    atomic_write(path, payload)
    return path


def read_pending(root: str) -> dict | None:
    path = os.path.join(root, PENDING_FILE)
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def status(root: str) -> dict:
    """Summarize archive sets, record counts, and analysis progress."""
    out: dict[str, Any] = {
        "archive_root": root,
        "exists": os.path.isdir(root),
        "sets": [],
        "pending": read_pending(root),
    }
    if not os.path.isdir(root):
        return out
    for name in sorted(os.listdir(root)):
        p = os.path.join(root, name)
        if os.path.isdir(p) and os.path.isfile(os.path.join(p, MANIFEST_FILE)):
            man = read_manifest(p)
            done = sum(1 for e in man.values() if e.get("analysis_status") == "done")
            out["sets"].append({
                "name": name,
                "total_records": len(man),
                "analyzed": done,
                "pending": len(man) - done,
            })
    return out
