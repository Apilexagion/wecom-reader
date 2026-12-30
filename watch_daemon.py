"""Silent single-process supervisor for the host-side WeCom live watcher.

Run with pythonw.exe (no console window, no popup). Continuously calls
WeComReader.init() to refresh decrypted DB snapshots mounted by Docker,
and re-initializes the key if WXWork restarts. Fully self-contained.
"""
import datetime
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from wecom_reader.reader import WeComReader  # noqa: E402

DB = os.environ.get("WECOM_DB_DIR") or os.path.expanduser("~/Documents/WXWork/Data")
DECRYPTED = os.path.join(ROOT, "wxwork_decrypted")
STOP = os.path.join(ROOT, "watch.stop")
LOG = os.path.join(ROOT, "watch-runtime.log")
ERR = os.path.join(ROOT, "watch-runtime-error.log")
SUP = os.path.join(ROOT, "watch-supervisor.log")
INTERVAL = 5.0
TIMEOUT = 120


def emit(path, obj):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def note(path, msg):
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")


def marker():
    import sqlite3
    path = os.path.join(DECRYPTED, "message.db")
    if not os.path.isfile(path):
        return None
    try:
        conn = sqlite3.connect(path)
        row = conn.execute(
            "SELECT COUNT(*), MAX(message_id), MAX(sequence) FROM message_table"
        ).fetchone()
        conn.close()
        return tuple(row) if row else None
    except sqlite3.Error:
        return None


def main():
    if os.path.exists(STOP):
        os.remove(STOP)
    note(SUP, "watch_supervisor_started (single-process)")
    reader = WeComReader(db_dir=DB, decrypted_dir=DECRYPTED)
    last = None
    while not os.path.exists(STOP):
        try:
            # Re-extract key when WXWork restarts; otherwise reuse cached key.
            result = reader.init(timeout=TIMEOUT, verbose=False)
            m = marker()
            if m != last:
                last = m
                emit(LOG, {
                    "event": "updated",
                    "observed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "marker": m,
                    **result,
                })
        except Exception as exc:
            emit(ERR, {
                "event": "refresh_error",
                "observed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "error": str(exc),
            })
        time.sleep(INTERVAL)
    note(SUP, "watch_supervisor_stopped")


if __name__ == "__main__":
    main()
