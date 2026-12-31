"""Visible, non-intrusive console dashboard for AI media analysis.

Launched by ``ai_media_analyze.py`` only when there is real work to do.
Reads ``_analysis_work/ai_progress_state.json`` and renders a live progress
panel: current group/file, done/total, remaining, ETA, process CPU/RAM,
Ollama first-token latency and tokens/s.

Design constraints (from user feedback on random cmd popups):
  * One fixed-purpose window with a stable title, positioned bottom-right.
  * Created with SWP_NOACTIVATE so it never steals keyboard focus.
  * Single instance via named mutex; auto-closes shortly after analysis ends.
"""

import ctypes
import json
import os
import sys
import time
from ctypes import wintypes

TITLE = "WecomReader AI 分析进度"
MUTEX = "Local\\WecomReaderAiProgressWindow"
KIND_CN = {"image": "图片", "file": "文件", "video": "视频", "voice": "语音"}
OLLAMA_EXES = {"ollama.exe", "llama-server.exe", "ollama_llama_server.exe"}

if os.name == "nt":
    try:
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
    except Exception:
        pass
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# ---------------------------------------------------------------- Win32 helpers
class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _configure_win32():
    k = ctypes.windll.kernel32
    k.GetCurrentProcess.restype = ctypes.c_void_p
    k.OpenProcess.restype = ctypes.c_void_p
    k.GetProcessTimes.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                  ctypes.c_void_p, ctypes.c_void_p]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    fn = getattr(ctypes.windll, "psapi", k).GetProcessMemoryInfo
    fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD]
    k.CreateToolhelp32Snapshot.restype = ctypes.c_void_p


_configure_win32()


def _ft(val):
    return (val.dwHighDateTime << 32) | val.dwLowDateTime


def _proc_times(h):
    c, e, k, u = FILETIME(), FILETIME(), FILETIME(), FILETIME()
    if ctypes.windll.kernel32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e),
                                              ctypes.byref(k), ctypes.byref(u)):
        return _ft(k) + _ft(u)
    return 0


def _proc_mem(h):
    pmc = PROCESS_MEMORY_COUNTERS()
    pmc.cb = ctypes.sizeof(pmc)
    fn = getattr(ctypes.windll, "psapi", ctypes.windll.kernel32).GetProcessMemoryInfo
    if fn(h, ctypes.byref(pmc), pmc.cb):
        return pmc.WorkingSetSize
    return 0


def _own_usage(pid=None):
    k = ctypes.windll.kernel32
    if pid is not None:
        h = k.OpenProcess(0x1000 | 0x0010, False, pid)
        if h:
            try:
                return _proc_times(h), _proc_mem(h)
            finally:
                k.CloseHandle(h)
    h = k.GetCurrentProcess()
    return _proc_times(h), _proc_mem(h)


def _ollama_usage():
    """Aggregate CPU ticks + working set of running Ollama processes."""
    if os.name != "nt":
        return 0, 0
    k, u = ctypes.windll.kernel32, ctypes.windll.user32
    TH32CS_SNAPPROCESS = 0x2
    snap = k.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == -1:
        return 0, 0
    ticks, mem = 0, 0
    try:
        e = PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(e)
        if not k.Process32FirstW(snap, ctypes.byref(e)):
            return 0, 0
        while True:
            if e.szExeFile.lower() in OLLAMA_EXES:
                h = k.OpenProcess(0x1000 | 0x0010, False, e.th32ProcessID)
                if h:
                    try:
                        ticks += _proc_times(h)
                        mem += _proc_mem(h)
                    finally:
                        k.CloseHandle(h)
            if not k.Process32NextW(snap, ctypes.byref(e)):
                break
    finally:
        k.CloseHandle(snap)
    return ticks, mem


def _setup_window():
    if os.name != "nt":
        return
    u, k = ctypes.windll.user32, ctypes.windll.kernel32
    k.SetConsoleTitleW(TITLE)
    hwnd = k.GetConsoleWindow()
    if not hwnd:
        return
    # Place bottom-right without activating (no focus steal)
    sw, sh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    w, h = 96 * 8 + 40, 460
    x, y = max(0, sw - w - 24), max(0, sh - h - 48)
    u.SetWindowPos(hwnd, 0, x, y, w, h, 0x0004 | 0x0010)  # NOZORDER|NOACTIVATE
    try:
        u.SetWindowLongW(hwnd, -20, u.GetWindowLongW(hwnd, -20) | 0x00000080)  # WS_EX_TOOLWINDOW
    except Exception:
        pass
    sys.stdout.write("\033[?25l\033[2J\033[H")
    sys.stdout.flush()


def _acquire_mutex():
    if os.name != "nt":
        return True
    k = ctypes.windll.kernel32
    h = k.CreateMutexW(None, False, MUTEX)
    if not h:
        return True
    if k.GetLastError() == 183:
        k.CloseHandle(h)
        return False
    globals()["_MUTEX"] = h
    return True


def fmt_eta(sec):
    if sec is None or sec < 0:
        return "--"
    sec = int(sec)
    if sec < 60:
        return f"{sec}s"
    return f"{sec // 60}m{sec % 60:02d}s"


def render(state, own_cpu, own_mb, oll_cpu, oll_mb):
    total = max(1, int(state.get("total") or 0))
    done = int(state.get("done") or 0)
    pct = 100.0 * done / total
    elapsed = max(0.1, time.time() - float(state.get("started") or time.time()))
    rate = done / elapsed
    eta = (total - done) / rate if rate > 0 else None
    active = state.get("active") or {}
    stats = state.get("stats") or {}
    lines = []
    lines.append("=" * 78)
    lines.append(f"  {TITLE}   [{time.strftime('%H:%M:%S')}]")
    lines.append("=" * 78)
    if active:
        group = active.get("group") or "未知群聊"
        name = active.get("name") or active.get("rid", "")[:12]
        kind = KIND_CN.get(active.get("kind"), active.get("kind") or "")
        sub = f" ({time.time() - active.get('started', time.time()):.1f}s)" if active.get("started") else ""
        lines.append(f"  当前群聊: {group[:36]}")
        lines.append(f"  当前文件: [{kind}] {name[:52]}{sub}")
    else:
        lines.append("  当前文件: 等待任务…")
    filled = int(46 * pct / 100)
    bar = "#" * filled + "-" * (46 - filled)
    lines.append("")
    lines.append(f"  进度: [{bar}] {pct:5.1f}%  ({done}/{total})")
    lines.append(f"  剩余: {total - done} 个    已用时: {fmt_eta(elapsed)}    预计剩余: {fmt_eta(eta)}    速度: {rate * 60:.1f} 个/分")
    lines.append("-" * 78)
    ttft = stats.get("ttft")
    tok_s = stats.get("tok_s")
    eval_count = stats.get("eval_count")
    avg_ttft = stats.get("avg_ttft")
    avg_tok_s = stats.get("avg_tok_s")
    llm_calls = stats.get("llm_calls") or 0
    lines.append(f"  模型推理: 调用 {llm_calls} 次 | 首字延迟(TTFT) {('%.2fs' % ttft) if ttft is not None else '--'}"
                 f" (均值 {('%.2fs' % avg_ttft) if avg_ttft is not None else '--'})")
    lines.append(f"             token/s {('%.1f' % tok_s) if tok_s is not None else '--'}"
                 f" (均值 {('%.1f' % avg_tok_s) if avg_tok_s is not None else '--'})"
                 f" | 最近输出 {eval_count if eval_count is not None else '--'} tokens")
    lines.append("-" * 78)
    lines.append(f"  资源占用: 分析进程 CPU {own_cpu:5.1f}%  内存 {own_mb / 1048576:7.1f} MB"
                 f"   |   Ollama CPU {oll_cpu:5.1f}%  内存 {oll_mb / 1048576:7.1f} MB")
    lines.append("-" * 78)
    lines.append("  最近完成:")
    for row in (state.get("last") or [])[-6:]:
        mark = "OK " if row.get("ok") else "ERR"
        lines.append(f"    {mark} {str(row.get('group', ''))[:20]:<20} | {str(row.get('name', ''))[:34]:<34} | {str(row.get('status', ''))[:14]}")
    if state.get("done_flag"):
        s = state.get("summary") or {}
        lines.append("-" * 78)
        lines.append(f"  已完成: 识别 {s.get('ok', 0)} / 失败 {s.get('failed', 0)} / 异常 {s.get('errors', 0)}"
                     f"    总耗时 {fmt_eta(elapsed)}  (窗口即将关闭)")
    lines.append("=" * 78)
    sys.stdout.write("\033[H\033[J" + "\n".join(lines) + "\n")
    sys.stdout.flush()


def main():
    state_path = sys.argv[1] if len(sys.argv) > 1 else ""
    if not state_path:
        return
    try:
        target_pid = int(sys.argv[2]) if len(sys.argv) > 2 else None
    except ValueError:
        target_pid = None
    if not _acquire_mutex():
        return
    _setup_window()
    k = ctypes.windll.kernel32 if os.name == "nt" else None
    cpu_count = max(1, os.cpu_count() or 1)
    prev_own_t, prev_oll_t, prev_ts = None, None, time.perf_counter()
    done_since = None
    while True:
        try:
            with open(state_path, encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, json.JSONDecodeError):
            state = {}
        now = time.perf_counter()
        own_t, own_mb = _own_usage(target_pid) if k else (0, 0)
        oll_t, oll_mb = _ollama_usage()
        dt = max(0.01, now - prev_ts)
        own_cpu = ((own_t - prev_own_t) / 1e7 / dt / cpu_count * 100) if prev_own_t is not None else 0.0
        oll_cpu = ((oll_t - prev_oll_t) / 1e7 / dt / cpu_count * 100) if prev_oll_t is not None else 0.0
        prev_own_t, prev_oll_t, prev_ts = own_t, oll_t, now
        render(state, max(0, own_cpu), own_mb, max(0, oll_cpu), oll_mb)
        if state.get("done_flag"):
            done_since = done_since or time.time()
            if time.time() - done_since >= 6:
                return
        elif done_since:
            return
        elif state and time.time() - os.path.getmtime(state_path) > 900:
            return
        time.sleep(0.6)


if __name__ == "__main__":
    main()
