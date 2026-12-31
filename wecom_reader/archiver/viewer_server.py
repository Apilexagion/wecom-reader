"""Enhanced interactive chat viewer with per-media AI recognition summaries.

Runs on the Windows host (can read decrypted DB + archive records + trigger
manual analysis). Standalone Flask app on host port 18770 — as of 2026-12-28
this is the *only* viewer port; the old 18765 Docker viewer is retired.
"""
import json
import os
import sqlite3
import sys
import threading
import time
import concurrent.futures
from datetime import datetime

from flask import Flask, Response, jsonify, request, send_file

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from wecom_reader.archiver import collector, config, store, summarize
from wecom_reader.reader import WeComReader

app = Flask(__name__)
DB_DIR = os.environ.get("WXWORK_DB_DIR") or os.path.expanduser("~/Documents/WXWork/Data")
MEDIA_DIR = os.environ.get("WECOM_MEDIA_DIR") or os.path.expanduser("~/Documents/WXWork/Cache")
DECRYPTED = os.path.join(ROOT, "wxwork_decrypted")
MEDIA_ARCHIVE = os.path.join(ROOT, "media_archive")

reader = WeComReader(db_dir=DB_DIR, decrypted_dir=DECRYPTED,
                     media_dir=MEDIA_DIR, media_archive_dir=MEDIA_ARCHIVE)
AI_INDEX = {}
AI_LOCK = threading.Lock()
_LOAD_LOCK = threading.Lock()
_AI_INDEX_MTIME = 0.0
# Per-record cache so refreshes only re-read records whose manifest status
# changed instead of re-reading every record over SMB on each manifest tick.
_AI_BY_RID: dict[str, list] = {}
_AI_RID_SIG: dict[str, str] = {}
_AI_CACHE_FILE = os.path.join(ROOT, ".viewer_cache", "ai_index_cache.json")
_STATUS_CACHE: dict = {"at": 0.0, "data": None}
MEDIA_PLACEHOLDERS = {"[图片]", "[文件]", "[语音]", "[视频]", "[图片]", "[动画表情]", "[链接]", "[位置]", "[名片]"}


def _manifest_mtime():
    full = config.full_archive_dir(config.archive_root())
    p = os.path.join(full, store.MANIFEST_FILE)
    try:
        return os.path.getmtime(p)
    except OSError:
        return 0.0


def _maybe_reload_ai_index():
    """Pick up apply_analysis() changes without restarting the viewer."""
    global AI_INDEX, _AI_INDEX_MTIME
    mt = _manifest_mtime()
    if mt <= _AI_INDEX_MTIME:
        return
    with _LOAD_LOCK:
        mt = _manifest_mtime()
        if mt <= _AI_INDEX_MTIME:
            return
        idx = load_ai_index()
        with AI_LOCK:
            AI_INDEX = idx
            _AI_INDEX_MTIME = mt


def _strip_quote_prefix(messages):
    """WeCom reply/quote messages are stored as '<quoted sender>\\n<text>'.

    The leading quoted sender line is not part of the message the user typed,
    so drop it when it matches another member's display name in this session.
    """
    names = set()
    for m in messages:
        n = (m.get("sender_name") or "").strip()
        if n:
            names.add(n)
    for m in messages:
        c = m.get("content") or ""
        if "\n" not in c:
            continue
        first, rest = c.split("\n", 1)
        first_s = first.strip()
        if first_s and first_s in names and first_s != (m.get("sender_name") or "").strip() and rest.strip():
            m["content"] = rest


def _build_ai_block(rid, rec):
    mid = str(rec["traceability"].get("message_id") or "")
    if not mid:
        return None
    ai = {
        "record_id": rid,
        "status": rec["parsed_content"]["status"],
        "media_content": rec["parsed_content"].get("media_content", ""),
        "semantic_summary": rec["parsed_content"].get("semantic_summary", ""),
        "transcript": rec["parsed_content"].get("transcript", ""),
        "context_summary": rec["context"].get("summary", ""),
        "business_category": rec["judgment"].get("business_category", ""),
        "free_tags": rec["judgment"].get("free_tags", []),
        "flow_stage": rec["judgment"].get("flow_stage", ""),
        "doc_slot": rec["judgment"].get("doc_slot", ""),
        "analyzer": rec["parsed_content"].get("analyzer", ""),
        "original_name": rec["traceability"].get("original_name", ""),
        "kind": rec["media"].get("kind", ""),
        "original_attachment_rel": rec["traceability"].get("original_attachment_rel", ""),
    }
    return [mid, ai]


def _save_ai_cache():
    try:
        os.makedirs(os.path.dirname(_AI_CACHE_FILE), exist_ok=True)
        tmp = _AI_CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"blocks": _AI_BY_RID, "sigs": _AI_RID_SIG}, f, ensure_ascii=False)
        os.replace(tmp, _AI_CACHE_FILE)
    except OSError:
        pass


def load_ai_index():
    """Map message_id -> list of archived attachment analysis blocks.

    Caches per-record blocks (in memory + a local JSON file). Only records
    whose manifest ``analysis_status`` changed (or new records) are re-read
    from the archive over SMB, so refreshes stay fast as new messages arrive.
    """
    global _AI_BY_RID, _AI_RID_SIG
    root = config.archive_root()
    full = config.full_archive_dir(root)
    if not os.path.isdir(full):
        return {}
    if not _AI_RID_SIG and not _AI_BY_RID:
        try:
            with open(_AI_CACHE_FILE, encoding="utf-8") as f:
                cache = json.load(f)
            _AI_BY_RID = cache.get("blocks") or {}
            _AI_RID_SIG = cache.get("sigs") or {}
        except (OSError, json.JSONDecodeError):
            _AI_BY_RID, _AI_RID_SIG = {}, {}
    manifest = store.read_manifest(full)
    stale = [rid for rid in list(_AI_RID_SIG) if rid not in manifest]
    for rid in stale:
        _AI_RID_SIG.pop(rid, None)
        _AI_BY_RID.pop(rid, None)
    changed = [rid for rid, e in manifest.items()
               if rid in stale
               or _AI_RID_SIG.get(rid) != str(e.get("analysis_status") or "")
               or rid not in _AI_BY_RID]

    if changed:
        def read_one(rid):
            e = manifest[rid]
            rp = store.record_path(full, e.get("project_slug", ""), rid)
            sig = str(e.get("analysis_status") or "")
            try:
                with open(rp, encoding="utf-8") as f:
                    rec = json.load(f)
            except (OSError, json.JSONDecodeError):
                return rid, sig, None
            return rid, sig, _build_ai_block(rid, rec)

        workers = 6 if len(changed) > 30 else 2
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            for rid, sig, block in ex.map(read_one, changed):
                _AI_RID_SIG[rid] = sig
                if block:
                    _AI_BY_RID[rid] = block
                else:
                    _AI_BY_RID.pop(rid, None)
        _save_ai_cache()

    idx: dict[str, list] = {}
    for pair in _AI_BY_RID.values():
        if not pair:
            continue
        mid, ai = pair[0], pair[1]
        idx.setdefault(mid, []).append(ai)
    return idx


@app.route("/")
def index():
    return send_file(os.path.join(os.path.dirname(__file__), "viewer.html"))


@app.route("/api/sessions")
def api_sessions():
    keyword = request.args.get("keyword")
    limit = int(request.args.get("limit", 300))
    sessions = reader.list_sessions(limit=limit, keyword=keyword)
    return jsonify({"count": len(sessions), "sessions": sessions})


@app.route("/api/messages")
def api_messages():
    session_id = request.args.get("session_id")
    if not session_id:
        return jsonify({"error": "session_id required"}), 400
    limit = int(request.args.get("limit", 50))
    offset = int(request.args.get("offset", 0))
    messages = reader.get_messages(session_id, limit=limit, offset=offset)
    _maybe_reload_ai_index()
    _strip_quote_prefix(messages)
    with AI_LOCK:
        idx = AI_INDEX
    for m in messages:
        m["ai_recognitions"] = idx.get(str(m.get("message_id")), [])
    return jsonify({"count": len(messages), "messages": messages})


@app.route("/api/media/<path:rel>")
def api_media(rel):
    from . import video_transcode
    full = os.path.join(MEDIA_ARCHIVE, *rel.split("/"))
    if not os.path.isfile(full):
        return "", 404
    # HEVC videos render as black in Chrome/Edge; serve an H.264 faststart copy
    # (transcoded on demand and cached under media_archive/_transcoded/).
    if os.path.splitext(full)[1].lower() in (".mp4", ".mov", ".m4v", ".mkv", ".avi"):
        playable = video_transcode.ensure_playable(MEDIA_ARCHIVE, rel)
        if playable and os.path.isfile(playable):
            return send_file(playable, conditional=True)
    return send_file(full, conditional=True)


@app.route("/api/ping")
def api_ping():
    """Cheap liveness probe for ensure_alive (no SMB access)."""
    return jsonify({"ok": True, "pid": os.getpid()})


@app.route("/api/status")
def api_status():
    root = config.archive_root()
    # store.status() scans every archive set over SMB (~10-20s); cache briefly
    # so health probes and the UI stay responsive.
    now = time.time()
    if _STATUS_CACHE["data"] is None or now - _STATUS_CACHE["at"] > 20:
        _STATUS_CACHE["data"] = store.status(root)
        _STATUS_CACHE["at"] = now
    st = _STATUS_CACHE["data"]
    pid = None
    pf = os.path.join(ROOT, "watch-daemon.pid")
    if os.path.isfile(pf):
        pid = open(pf, encoding="ascii").read().strip()
    # liveness comes from the daemon heartbeat (touched every loop even when
    # no new message arrives); fall back to runtime log for older installs
    import time as _time
    hb = os.path.join(ROOT, "live-daemon.heartbeat")
    log = os.path.join(ROOT, "watch-runtime.log")
    daemon_alive = False
    for probe in (hb, log):
        if os.path.isfile(probe):
            try:
                daemon_alive = (_time.time() - os.path.getmtime(probe)) < 90
            except OSError:
                pass
            break
    return jsonify({
        "daemon_alive": daemon_alive, "daemon_pid": pid,
        "ai_index_size": len(AI_INDEX),
        "archive_root": root, "sets": st["sets"],
    })


# Async refresh jobs: POST /api/refresh returns immediately; the UI polls
# /api/refresh/status/<job_id>. Avoids blocking the browser for the full
# decrypt + collect + summarize pass (which can take minutes over SMB).
_REFRESH_JOBS: dict[str, dict] = {}
_REFRESH_LOCK = threading.Lock()


def _refresh_log(job, msg):
    with _REFRESH_LOCK:
        job["logs"].append(f"[{time.strftime('%H:%M:%S')}] {msg}")
        job["logs"] = job["logs"][-40:]
        job["message"] = msg


def _refresh_progress(job, stage, pct):
    with _REFRESH_LOCK:
        job["stage"] = stage
        job["progress"] = pct
        job["elapsed"] = round(time.time() - job["started"], 1)


def _run_refresh_job(job_id):
    global AI_INDEX
    job = _REFRESH_JOBS.get(job_id)
    if not job:
        return
    try:
        _refresh_progress(job, "解密最新数据库", 5)
        _refresh_log(job, "开始解密最新企微数据库…")
        r = reader.init(timeout=120, verbose=False)
        _refresh_progress(job, "解密完成，增量采集落盘", 35)
        _refresh_log(job, f"解密完成：{json.dumps(r, ensure_ascii=False)[:160]}")
        col = collector.collect(decrypted_dir=DECRYPTED, media_dir=MEDIA_DIR,
                                media_archive_dir=MEDIA_ARCHIVE)
        _refresh_progress(job, "采集完成，自动摘要", 75)
        _refresh_log(job, f"采集完成：新增 {col.get('new_records', 0)} 条")
        s = summarize.auto_summarize_pending()
        _refresh_progress(job, "刷新 AI 索引", 90)
        _refresh_log(job, f"自动摘要：{s.get('auto_summarized', 0)} 条")
        AI_INDEX = load_ai_index()
        globals()["_AI_INDEX_MTIME"] = _manifest_mtime()
        _STATUS_CACHE["data"] = None
        with _REFRESH_LOCK:
            job["result"] = {"decrypt": r, "collect": col, "summarize": s}
            job["progress"] = 100
            job["stage"] = "完成"
            job["success"] = True
            job["done"] = True
            job["elapsed"] = round(time.time() - job["started"], 1)
        _refresh_log(job, "全部完成")
    except Exception as e:  # noqa: BLE001
        with _REFRESH_LOCK:
            job["error"] = str(e)
            job["success"] = False
            job["done"] = True
            job["stage"] = "失败"
            job["elapsed"] = round(time.time() - job["started"], 1)
        _refresh_log(job, f"失败：{e}")


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    """Start an async pull-latest job; returns job_id immediately."""
    now = time.time()
    with _REFRESH_LOCK:
        alive = [j for j in _REFRESH_JOBS.values() if not j["done"] and now - j["started"] < 900]
        if alive:
            j = alive[0]
            return jsonify({"success": True, "job_id": j["id"], "busy": True,
                            "stage": j["stage"], "progress": j["progress"]})
        job_id = datetime.now().strftime("%Y%m%d%H%M%S") + "_" + str(os.getpid())
        job = {"id": job_id, "started": now, "done": False, "success": None,
               "stage": "排队中", "progress": 0, "message": "准备拉取…",
               "elapsed": 0.0, "logs": [], "error": None, "result": None}
        _REFRESH_JOBS[job_id] = job
        # Keep only recent jobs
        for old in list(_REFRESH_JOBS):
            if old != job_id and now - _REFRESH_JOBS[old]["started"] > 1800:
                _REFRESH_JOBS.pop(old, None)
    t = threading.Thread(target=_run_refresh_job, args=(job_id,), daemon=True)
    t.start()
    return jsonify({"success": True, "job_id": job_id, "busy": False,
                    "stage": "排队中", "progress": 0})


@app.route("/api/refresh/status/<job_id>")
def api_refresh_status(job_id):
    with _REFRESH_LOCK:
        job = _REFRESH_JOBS.get(job_id)
        if not job:
            return jsonify({"error": "unknown job"}), 404
        return jsonify(dict(job, elapsed=round(time.time() - job["started"], 1) if not job["done"] else job["elapsed"]))


@app.route("/api/manual-analyze", methods=["POST"])
def api_manual_analyze():
    """Manual entry: produce the pending deep-AI analysis list for WorkBuddy."""
    global AI_INDEX
    root = config.archive_root()
    full = config.full_archive_dir(root)
    man = store.read_manifest(full)
    pending = [rid for rid, e in man.items() if e.get("analysis_status") != "done"]
    AI_INDEX = load_ai_index()
    path = store.write_pending(root, "manual_" + datetime.now().strftime("%Y%m%d_%H%M%S"), pending)
    return jsonify({
        "success": True, "pending_count": len(pending),
        "pending_file": path, "archive_root": root,
        "note": "深度AI分析由 WorkBuddy 手动执行；自动摘要已覆盖全部增量数据",
    })


def _acquire_single_instance():
    """Prevent multiple viewer servers (port sharing on Windows is unsafe)."""
    global _VIEWER_MUTEX_HANDLE
    if os.name != "nt":
        return True
    import ctypes
    k = ctypes.windll.kernel32
    h = k.CreateMutexW(None, False, "Local\\WecomReaderViewerServer")
    if not h:
        return True
    if k.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        k.CloseHandle(h)
        return False
    _VIEWER_MUTEX_HANDLE = h
    return True


_VIEWER_MUTEX_HANDLE = None


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18770)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    if not _acquire_single_instance():
        print("[*] viewer_server already running; exiting")
        return
    global AI_INDEX, _AI_INDEX_MTIME
    AI_INDEX = load_ai_index()
    _AI_INDEX_MTIME = _manifest_mtime()
    print(f"[*] AI index loaded: {len(AI_INDEX)} messages")
    print(f"[*] Viewer on http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
