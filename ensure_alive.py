"""Short-lived self-heal watchdog for the WeCom live pipeline.

Designed to be invoked periodically (Startup folder + Scheduled Task every
minute) or manually. Each run is a fresh short-lived process that:
  1. checks live_daemon liveness via `live-daemon.heartbeat` freshness
  2. checks viewer_server liveness via HTTP http://127.0.0.1:18770/api/status
  3. (re)starts whichever part is missing

Why a periodic short-lived watchdog instead of a long-lived supervisor:
spawning children repeatedly from one long-lived pythonw parent was observed
to fail with exit code 5 reliably after the first child death; a fresh
process spawns children reliably every time, and a one-minute scheduled task
survives logoff/reboot/session teardown without depending on any agent shell.

The daemon itself is single-instance (named mutex) so overlapping watchdog
runs can never produce duplicate daemons; the viewer binds a fixed port so a
duplicate exits on bind failure.
"""

import ctypes
import datetime
import json
import os
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
PYW = os.path.join(ROOT, ".venv", "Scripts", "pythonw.exe")
DAEMON_HB = os.path.join(ROOT, "live-daemon.heartbeat")
RUNTIME_LOG = os.path.join(ROOT, "watch-runtime.log")
ALIVE_LOG = os.path.join(ROOT, "ensure-alive.log")
DAEMON_PID = os.path.join(ROOT, "watch-daemon.pid")
VIEWER_PID = os.path.join(ROOT, "viewer-server.pid")
STOP = os.path.join(ROOT, "watch.stop")
VIEWER_URL = "http://127.0.0.1:18770/api/ping"
DAEMON_STALE_SEC = 45
CREATE_NO_WINDOW = 0x08000000
MUTEX_NAME = "Local\\WecomReaderEnsureAlive"
AI_PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
AI_SCRIPT = os.path.join(ROOT, "ai_media_analyze.py")
AI_LOG = os.path.join(ROOT, "ai-analyze.log")
AI_STAMP = os.path.join(ROOT, "ai-auto.stamp")
HIDER_SCRIPT = os.path.join(ROOT, "ollama_window_hider.pyw")
HIDER_HB = os.path.join(ROOT, "ollama-hider.heartbeat")
BACKFILL_STAMP = os.path.join(ROOT, "backfill.stamp")
BACKFILL_INTERVAL = 120  # 2 min: recover lazy-cached + CDN interop originals quickly


def log(msg):
    try:
        with open(ALIVE_LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")
    except OSError:
        pass


def acquire_mutex():
    kernel32 = ctypes.windll.kernel32
    h = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not h:
        return None
    if kernel32.GetLastError() == 183:
        kernel32.CloseHandle(h)
        return None
    return h


def _fresh(path, max_age):
    if not os.path.isfile(path):
        return False
    return (time.time() - os.path.getmtime(path)) < max_age


def daemon_healthy():
    # heartbeat is refreshed every loop iteration (every 5s) even when no new
    # message arrives; runtime log is NOT a liveness signal (only on change)
    return _fresh(DAEMON_HB, DAEMON_STALE_SEC)


def viewer_healthy():
    try:
        with urllib.request.urlopen(VIEWER_URL, timeout=5) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def launch(module, log_name, pid_file):
    log_f = open(os.path.join(ROOT, log_name), "a", encoding="utf-8")
    try:
        p = subprocess.Popen(
            [PYW, "-m", module],
            cwd=ROOT,
            creationflags=CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=log_f,
            close_fds=True,
        )
    finally:
        log_f.close()
    try:
        with open(pid_file, "w", encoding="ascii") as f:
            f.write(str(p.pid))
    except OSError:
        pass
    return p.pid


def kick_ai_incremental():
    """Spawn the strict content-based AI analysis for newly archived media.

    Short-lived child process (same pattern as the daemon/viewer launches);
    the analysis script has its own single-instance mutex and exits quickly
    when nothing is pending.  At most one kick per ~50s.
    """
    try:
        if os.path.isfile(AI_STAMP) and time.time() - os.path.getmtime(AI_STAMP) < 50:
            return
        with open(AI_STAMP, "w", encoding="ascii") as f:
            f.write(str(int(time.time())))
        log_f = open(AI_LOG, "a", encoding="utf-8")
        try:
            subprocess.Popen([AI_PY, AI_SCRIPT, "--auto"], cwd=ROOT, creationflags=CREATE_NO_WINDOW,
                             stdin=subprocess.DEVNULL, stdout=log_f, stderr=log_f, close_fds=True)
        finally:
            log_f.close()
    except Exception as exc:  # noqa: BLE001
        log(f"kick_ai_error {exc!r}")


def kick_backfill():
    """Backfill archived records whose original appeared in Cache too late.

    Runs in a short-lived hidden child every ~10 min. When it recovers an
    original it resets the record to pending; the normal AI incremental kick
    then analyzes it on the next cycle.
    """
    try:
        if os.path.isfile(BACKFILL_STAMP) and time.time() - os.path.getmtime(BACKFILL_STAMP) < BACKFILL_INTERVAL:
            return
        with open(BACKFILL_STAMP, "w", encoding="ascii") as f:
            f.write(str(int(time.time())))
        log_f = open(AI_LOG, "a", encoding="utf-8")
        try:
            subprocess.Popen([AI_PY, "-m", "wecom_reader.archiver.backfill"],
                             cwd=ROOT, creationflags=CREATE_NO_WINDOW,
                             stdin=subprocess.DEVNULL, stdout=log_f, stderr=log_f, close_fds=True)
        finally:
            log_f.close()
    except Exception as exc:  # noqa: BLE001
        log(f"kick_backfill_error {exc!r}")


def main():
    handle = acquire_mutex()
    if handle is None:
        return
    try:
        if os.path.exists(STOP):
            # user explicitly asked to stop the watcher; do not revive
            return
        if not daemon_healthy():
            pid = launch("wecom_reader.archiver.live_daemon", "live-daemon.log", DAEMON_PID)
            log(f"started live_daemon pid={pid} (heartbeat stale/missing)")
        if not viewer_healthy():
            pid = launch("wecom_reader.archiver.viewer_server", "viewer-server.log", VIEWER_PID)
            log(f"started viewer_server pid={pid} (http probe failed)")
        if not _fresh(HIDER_HB, 30) and os.path.isfile(HIDER_SCRIPT):
            subprocess.Popen([PYW, HIDER_SCRIPT], cwd=ROOT, creationflags=CREATE_NO_WINDOW,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True)
            log("started ollama_window_hider (heartbeat stale/missing)")
        kick_backfill()
        kick_ai_incremental()
    except Exception as exc:  # noqa: BLE001
        log(f"ensure_alive_error {exc!r}")
    finally:
        try:
            ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    main()
