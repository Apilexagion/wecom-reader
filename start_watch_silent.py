"""Launch the single-process wecom-reader watch daemon detached & windowless."""
import os
import subprocess

ROOT = os.path.dirname(os.path.abspath(__file__))
DAEMON = os.path.join(ROOT, "watch_daemon.py")
PYTHONW = os.path.join(ROOT, ".venv", "Scripts", "pythonw.exe")
PID_FILE = os.path.join(ROOT, "watch-daemon.pid")

DETACHED_PROCESS = 0x00000008
CREATE_NO_WINDOW = 0x08000000

err_f = open(os.path.join(ROOT, "watch-daemon.stderr.log"), "a", encoding="utf-8")
p = subprocess.Popen(
    [PYTHONW, DAEMON],
    cwd=ROOT,
    creationflags=DETACHED_PROCESS | CREATE_NO_WINDOW,
    stdin=subprocess.DEVNULL,
    stdout=err_f,
    stderr=err_f,
    close_fds=True,
)
with open(PID_FILE, "w", encoding="ascii") as f:
    f.write(str(p.pid))
print("daemon_pid=", p.pid)
