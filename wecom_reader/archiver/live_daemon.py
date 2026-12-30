"""Silent always-on host daemon: live decryption + raw-data archive + auto-summary.

Runs with pythonw.exe (no console window, no popup). On each WXWork change:
  1. reader.init() refreshes decrypted DB snapshots from WXWork memory
  2. collector.collect() archives any new attachment records (raw data) to SMB
  3. summarize.auto_summarize_pending() generates auto summaries for new records
All original data is persisted; deep AI analysis is triggered manually by the user.
"""

import datetime
import json
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from wecom_reader.archiver import collector, config, store, summarize
from wecom_reader.reader import WeComReader

DB_DIR = os.environ.get("WXWORK_DB_DIR") or os.path.expanduser("~/Documents/WXWork/Data")
MEDIA_DIR = os.environ.get("WECOM_MEDIA_DIR") or os.path.expanduser("~/Documents/WXWork/Cache")
DECRYPTED = os.path.join(ROOT, "wxwork_decrypted")
MEDIA_ARCHIVE = os.path.join(ROOT, "media_archive")
STOP = os.path.join(ROOT, "watch.stop")
LOG = os.path.join(ROOT, "watch-runtime.log")
ERR = os.path.join(ROOT, "watch-runtime-error.log")
SUP = os.path.join(ROOT, "watch-supervisor.log")
HEARTBEAT = os.path.join(ROOT, "live-daemon.heartbeat")
INTERVAL = 5.0


def note(path, msg):
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")


def emit(path, obj):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def marker():
    p = os.path.join(DECRYPTED, "message.db")
    if not os.path.isfile(p):
        return None
    import sqlite3
    try:
        c = sqlite3.connect(p)
        r = c.execute("SELECT COUNT(*), MAX(message_id), MAX(sequence) FROM message_table").fetchone()
        c.close()
        return tuple(r) if r else None
    except sqlite3.Error:
        return None


def _acquire_single_instance():
    """Prevent duplicate daemons (watchdog may launch while another is up)."""
    if os.name != "nt":
        return True
    import ctypes
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, "Local\\WecomReaderLiveDaemon")
    if not handle:
        return True
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return False
    globals()["_SINGLE_INSTANCE_HANDLE"] = handle
    return True


def _heartbeat_loop():
    """Independent heartbeat so slow SMB/auto-summary work never looks dead."""
    while True:
        try:
            with open(HEARTBEAT, "w", encoding="utf-8") as hf:
                hf.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}\n")
        except OSError:
            pass
        time.sleep(5)


def main():
    if not _acquire_single_instance():
        return
    threading.Thread(target=_heartbeat_loop, daemon=True).start()
    if os.path.exists(STOP):
        os.remove(STOP)
    note(SUP, "live_daemon_started (decrypt+collect+auto-summary)")
    reader = WeComReader(db_dir=DB_DIR, decrypted_dir=DECRYPTED,
                         media_dir=MEDIA_DIR, media_archive_dir=MEDIA_ARCHIVE)
    last = None
    stale_rounds = 0
    last_key_reset = 0.0
    while not os.path.exists(STOP):
        try:
            result = reader.init(timeout=120, verbose=False)
            # Stale-key self-heal: after WXWork.exe restarts, the cached key
            # map no longer opens newly written pages -> every changed DB gets
            # counted as 'failed' while nothing decrypts. Re-extract the key.
            if (
                result.get("decrypted", 0) == 0
                and result.get("copied", 0) == 0
                and result.get("wal_frames_applied", 0) == 0
                and result.get("failed", 0) > 0
            ):
                stale_rounds += 1
                if stale_rounds >= 3 and time.time() - last_key_reset > 300:
                    stale_rounds = 0
                    last_key_reset = time.time()
                    reader.reset_keys()
                    emit(ERR, {"event": "stale_key_reset", "observed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                               "failed": result.get("failed")})
            else:
                stale_rounds = 0
            m = marker()
            if m != last:
                last = m
                emit(LOG, {"event": "updated", "observed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                           "marker": m, **result})
                # archive new raw data + auto-summary
                try:
                    col = collector.collect(decrypted_dir=DECRYPTED, media_dir=MEDIA_DIR,
                                            media_archive_dir=MEDIA_ARCHIVE)
                    if col.get("new_records"):
                        s = summarize.auto_summarize_pending()
                        emit(LOG, {"event": "increment_archived", "observed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                   "new_records": col["new_records"], "incremental_dir": col["incremental_dir"],
                                   "auto_summarized": s["auto_summarized"]})
                except Exception as ce:
                    emit(ERR, {"event": "archive_error", "observed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                               "error": str(ce)})
        except Exception as exc:
            emit(ERR, {"event": "refresh_error", "observed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                       "error": str(exc)})
        # Liveness heartbeat: refreshed every loop even when no new message
        # arrives (marker unchanged), so the viewer can distinguish "idle but
        # alive" from "daemon actually died".
        try:
            with open(HEARTBEAT, "w", encoding="utf-8") as hf:
                hf.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}\n")
        except OSError:
            pass
        time.sleep(INTERVAL)
    note(SUP, "live_daemon_stopped")


if __name__ == "__main__":
    main()
