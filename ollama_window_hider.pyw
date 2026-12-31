"""Hide transient console windows spawned by background AI/MCP services.

Sources of focus-stealing black consoles on this machine:
  - Ollama runner: `llama-server.exe` / `ollama.exe` (AI media analysis)
  - WorkBuddy weixinpay MCP launcher: `cmd /d /s /c ...run-node.cmd`
  - Codex MCP launchers: `launch_code_review_mcp.cmd`, `launch_codex_app_tools_mcp.cmd`

Matches by window title AND process command line (PEB), so a user-opened cmd.exe
or the persistent Infinite-Canvas launcher is never hidden. Never touches the
processes themselves — only hides their console windows and restores focus.

Run with pythonw.exe, single-instance named mutex, heartbeat for watchdog.
"""
import ctypes
import os
import time
from ctypes import wintypes

u = ctypes.windll.user32
k = ctypes.windll.kernel32
ROOT = os.path.dirname(os.path.abspath(__file__))
HB = os.path.join(ROOT, "ollama-hider.heartbeat")
MUTEX = "Local\\WecomReaderOllamaWindowHider"
SW_HIDE = 0
EVENT_OBJECT_CREATE = 0x8000
EVENT_OBJECT_SHOW = 0x8002
EVENT_SYSTEM_FOREGROUND = 0x0003
WINEVENT_OUTOFCONTEXT = 0x0000
EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

state = {"last_fg": 0, "cl": {}}

# keywords that identify a transient background-launcher console
MATCH = ("ollama", "llama-server", "run-node.cmd",
         "launch_code_review_mcp", "launch_codex_app_tools_mcp", "mcp-server.mjs")
# never hide these (user / persistent windows)
EXCLUDE = ("一键启动-3000", "infinite-canvas", "infinite canvas",
           "wecomreader ai 分析进度", "ai_progress.py")


def cmdline(pid):
    cl = state["cl"]
    if pid in cl:
        return cl[pid]
    cl[pid] = ""
    h = k.OpenProcess(0x1000, False, pid)
    if not h:
        return ""
    try:
        class PBI(ctypes.Structure):
            _fields_ = [("r1", ctypes.c_void_p), ("peb", ctypes.c_void_p),
                        ("r2", ctypes.c_void_p * 2), ("pid", ctypes.c_size_t), ("r3", ctypes.c_void_p)]
        pbi = PBI()
        ret = ctypes.c_ulong()
        if ctypes.windll.ntdll.NtQueryInformationProcess(h, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(ret)) != 0 or not pbi.peb:
            return ""
        pp = ctypes.c_void_p()
        if not k.ReadProcessMemory(h, ctypes.c_void_p(pbi.peb + 0x10), ctypes.byref(pp), 8, None) or not pp.value:
            return ""
        raw = (ctypes.c_ubyte * 8)()
        if not k.ReadProcessMemory(h, ctypes.c_void_p(pp.value + 0x70), raw, 8, None):
            return ""
        length = int.from_bytes(bytes(raw[0:2]), "little")
        ptr = int.from_bytes(bytes(raw[4:8]), "little")
        if not ptr or length <= 0:
            return ""
        out = ctypes.create_unicode_buffer(min(length // 2 + 1, 2048))
        k.ReadProcessMemory(h, ctypes.c_void_p(ptr), out, ctypes.sizeof(out), None)
        cl[pid] = out.value
        return out.value
    finally:
        k.CloseHandle(h)


def _is_transient_console(hwnd):
    if not u.IsWindowVisible(hwnd):
        return False
    cls = ctypes.create_unicode_buffer(256)
    u.GetClassNameW(hwnd, cls, 256)
    if cls.value not in ("ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS"):
        return False
    title = ctypes.create_unicode_buffer(512)
    u.GetWindowTextW(hwnd, title, 512)
    t = title.value.lower()
    pid = wintypes.DWORD()
    u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    c = cmdline(pid.value).lower()
    blob = t + " " + c
    if any(x in blob for x in EXCLUDE):
        return False
    return any(x in blob for x in MATCH)


def hide_all():
    def cb(hwnd, lp):
        if _is_transient_console(hwnd):
            u.ShowWindow(hwnd, SW_HIDE)
        return True
    u.EnumWindows(EnumWindowsProc(cb), 0)


def _restore_focus(hidden_hwnd):
    prev = state["last_fg"]
    if prev and prev != hidden_hwnd and u.IsWindow(prev) and u.IsWindowVisible(prev):
        try:
            u.SetForegroundWindow(prev)
        except Exception:
            pass


@ctypes.WINFUNCTYPE(None, ctypes.c_void_p, wintypes.DWORD, wintypes.HWND,
                    wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD)
def _hook(hWinEventHook, event, hwnd, idObject, idChild, dwIdEventThread, dwmsEventTime):
    try:
        if event == EVENT_SYSTEM_FOREGROUND:
            if hwnd and u.IsWindowVisible(hwnd):
                if _is_transient_console(hwnd):
                    u.ShowWindow(hwnd, SW_HIDE)
                    _restore_focus(hwnd)
                else:
                    state["last_fg"] = hwnd
        elif idObject == 0 and _is_transient_console(hwnd):
            u.ShowWindow(hwnd, SW_HIDE)
    except Exception:
        pass


def main():
    k.CreateMutexW(None, False, MUTEX)
    if k.GetLastError() == 183:
        return
    state["last_fg"] = u.GetForegroundWindow()
    hook = u.SetWinEventHook(EVENT_OBJECT_CREATE, EVENT_OBJECT_SHOW, 0,
                             _hook, 0, 0, WINEVENT_OUTOFCONTEXT)
    fh = u.SetWinEventHook(EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND, 0,
                           _hook, 0, 0, WINEVENT_OUTOFCONTEXT)
    msg = wintypes.MSG()
    last_hb = 0.0
    try:
        while True:
            while u.PeekMessageW(ctypes.byref(msg), 0, 0, 0, 1):
                u.TranslateMessage(ctypes.byref(msg))
                u.DispatchMessageW(ctypes.byref(msg))
            hide_all()
            now = time.time()
            if now - last_hb >= 2:
                try:
                    with open(HB, "w", encoding="ascii") as f:
                        f.write(str(int(now)))
                except OSError:
                    pass
                last_hb = now
                if len(state["cl"]) > 400:
                    state["cl"].clear()
            time.sleep(0.03)
    finally:
        if hook:
            u.UnhookWinEvent(hook)
        if fh:
            u.UnhookWinEvent(fh)


if __name__ == "__main__":
    main()
