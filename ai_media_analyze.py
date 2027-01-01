"""Strict content-based AI analysis for archived media records.

Policy (2026-12-28, user requirement):
  * Every media item must be analysed from the media's OWN content only
    (image pixels, video frames, document text, voice transcript).
  * Context / filename / sender may NOT be used to guess content.  The prompt
    sent to the local LLM contains only the extracted media content.
  * When extraction fails, is partial or empty, the block explicitly states the
    failure reason and the unrecognised scope, with ``analyzer="ai-media-failed"``.
    No speculative summary is produced in that case.

Supported extraction by kind:
  image  -> local vision model on the resized picture (whole image)
  video  -> sampled frames (one-off docker container running PyAV; no ports)
  voice  -> WeCom automatic transcript text (no transcript => explicit failure)
  file   -> pdf (pypdf), xlsx/xlsm (openpyxl), docx/pptx (OOXML text), html,
            txt/csv/md/json/xml/log, zip listing; other types => explicit
            "unsupported format" failure with scope = whole file.

CLI:
  python ai_media_analyze.py                       # incremental (pending only)
  python ai_media_analyze.py --redo context,files  # re-analyse earlier guesses
                                                   # tokens: context, files, images,
                                                   # video, voice, all
  python ai_media_analyze.py --limit 5 --workers 2

Resumable: results are stored in _analysis_work/ai_media_results_20261228.jsonl
and applied via archiver.apply.apply_analysis().
"""

import argparse
import base64
import concurrent.futures as cf
import glob
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(ROOT)
sys.path.insert(0, ROOT)

from wecom_reader.archiver import ai_progress, apply, config, store  # noqa: E402
from wecom_reader.reader import WeComReader  # noqa: E402

OLLAMA = os.environ.get("OLLAMA", "http://127.0.0.1:11434").rstrip("/") + "/api/chat"
MODEL = os.environ.get("OLLAMA_MODEL", "qwen3.5:9b")
RESULT_FILE = os.path.join(PROJ, "_analysis_work", "ai_media_results_20261228.jsonl")
AI_TMP = os.path.join(ROOT, "media_archive", "_ai_tmp")
VULN_DIR = os.path.join(AI_TMP, "videos")
FRAMES_DIR = os.path.join(AI_TMP, "frames")
VIDEO_IMAGE = "wecom-reader-wecom-reader:latest"  # has PyAV; run one-off, no ports
KIND_CN = {"image": "图片", "file": "文件", "video": "视频", "voice": "语音"}
SCOPE_ALL = {"image": "整张图片", "file": "整个文件", "video": "整个视频", "voice": "整条语音"}
CATS = ["设计图纸", "报价与结算", "合同与协议", "施工记录", "材料与样品",
        "沟通与协调", "验收与问题", "证照与资质", "其他"]
MAX_CHARS = 6000          # extraction cap per file
PROMPT_CHARS = 4500       # excerpt sent to the LLM
FAILED_ANALYZER = "ai-media-failed"
CREATE_NO_WINDOW = 0x08000000


def _si():
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return si


_print_lock = threading.Lock()
_done = 0
_total = 0
_start = time.time()
PROGRESS_STATE_PATH = os.path.join(PROJ, "_analysis_work", "ai_progress_state.json")
_PROGRESS: dict = {}
_PROGRESS_LOCK = threading.Lock()
_LAST_LLM_STATS: dict = {}
_STATS_LOCK = threading.Lock()


def log(msg):
    with _print_lock:
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _save_progress():
    if not _PROGRESS:
        return
    try:
        os.makedirs(os.path.dirname(PROGRESS_STATE_PATH), exist_ok=True)
        with _PROGRESS_LOCK:
            snapshot = json.loads(json.dumps(_PROGRESS, ensure_ascii=False))
        tmp = PROGRESS_STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False)
        os.replace(tmp, PROGRESS_STATE_PATH)
    except OSError:
        pass


def _spawn_progress_window():
    """Launch the fixed-purpose progress console (non-activating, auto-close)."""
    exe = sys.executable
    if os.path.basename(exe).lower() == "pythonw.exe":
        sibling = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.isfile(sibling):
            exe = sibling
    try:
        subprocess.Popen(
            [exe, "-m", "wecom_reader.archiver.ai_progress", PROGRESS_STATE_PATH, str(os.getpid())],
            cwd=PROJ,
            creationflags=0x00000010,  # CREATE_NEW_CONSOLE
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError as exc:
        log(f"progress window launch failed: {exc}")


def _session_name_map():
    """Map conversation_id -> human-readable group/contact name."""
    out = {}
    try:
        reader = WeComReader(
            db_dir=os.environ.get("WXWORK_DB_DIR") or os.path.expanduser("~/Documents/WXWork/Data"),
            decrypted_dir=os.path.join(PROJ, "wxwork_decrypted"),
            media_dir=os.environ.get("WECOM_MEDIA_DIR") or os.path.expanduser("~/Documents/WXWork/Cache"),
        )
        for s in reader.list_sessions(limit=1000):
            if s.get("id"):
                out[str(s["id"])] = s.get("name") or s.get("roomname_remark") or str(s["id"])
    except Exception:  # noqa: BLE001
        pass
    return out


def _record_llm_stats():
    """Fold the last Ollama inference metrics into the live progress state."""
    with _STATS_LOCK:
        st = dict(_LAST_LLM_STATS)
        _LAST_LLM_STATS.clear()
    if not st or not _PROGRESS:
        return
    with _PROGRESS_LOCK:
        s = _PROGRESS.setdefault("stats", {})
        s["llm_calls"] = int(s.get("llm_calls") or 0) + 1
        for key, acc in (("ttft", "ttft_samples"), ("tok_s", "tok_s_samples")):
            val = st.get(key)
            if val is not None:
                arr = s.setdefault(acc, [])
                arr.append(val)
                s[key] = round(val, 2)
                s["avg_" + key] = round(sum(arr) / len(arr), 2)
        if st.get("eval_count") is not None:
            s["eval_count"] = st["eval_count"]


def clean_snippet(text, n=70):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text[:n]


def near_context(rec):
    ctx = rec.get("context") or {}
    before = [c.get("text", "") for c in ctx.get("before", [])
              if c.get("text") and not str(c.get("text")).startswith("[")]
    after = [c.get("text", "") for c in ctx.get("after", [])
             if c.get("text") and not str(c.get("text")).startswith("[")]
    return [clean_snippet(t) for t in before[-3:]], [clean_snippet(t) for t in after[:2]]


# ---------------------------------------------------------------- extraction
def _ranges(nums):
    nums = sorted(set(nums))
    if not nums:
        return ""
    out, start, prev = [], nums[0], nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
            continue
        out.append(str(start) if start == prev else f"{start}-{prev}")
        start = prev = n
    out.append(str(start) if start == prev else f"{start}-{prev}")
    return "、".join(out)


def _fail_ext(reason, scope):
    return {"ok": False, "text": "", "detail": "", "partial": False, "reason": reason, "scope": scope}


def _ok_ext(text, detail, partial=False, scope=""):
    return {"ok": True, "text": text, "detail": detail, "partial": partial, "scope": scope, "reason": ""}


def extract_file(path, ext):
    """Extract readable text from a file.  Never guesses; reports failures."""
    ext = (ext or os.path.splitext(path)[1] or "").lower()
    try:
        if ext == ".pdf":
            import pypdf
            try:
                reader = pypdf.PdfReader(path)
            except Exception as exc:  # noqa: BLE001
                return _fail_ext(f"PDF 文件无法打开或已损坏（{type(exc).__name__}）", "整个 PDF")
            if getattr(reader, "is_encrypted", False):
                try:
                    reader.decrypt("")
                except Exception:  # noqa: BLE001
                    return _fail_ext("PDF 已加密，无法读取内容", "整个 PDF")
            pages = reader.pages
            total = len(pages)
            if total == 0:
                return _fail_ext("PDF 页数为 0", "整个 PDF")
            texts, empty_pages, cap_page, chars = [], [], None, 0
            for i, pg in enumerate(pages, start=1):
                if chars >= MAX_CHARS:
                    cap_page = i
                    break
                try:
                    t = (pg.extract_text() or "").strip()
                except Exception:  # noqa: BLE001
                    t = ""
                if t:
                    texts.append(t)
                    chars += len(t)
                else:
                    empty_pages.append(i)
            text = "\n".join(texts).strip()
            if len(text) < 20:
                return _fail_ext(
                    f"PDF 共 {total} 页，但未提取到文字层（可能是扫描件/图片型 PDF，本机未做 OCR）",
                    f"全部 {total} 页")
            pages_read = total - len(empty_pages) - (total - cap_page + 1 if cap_page else 0)
            unrec = []
            if empty_pages:
                unrec.append(f"第 {_ranges(empty_pages)} 页无文字层")
            if cap_page:
                unrec.append(f"第 {cap_page}-{total} 页超出字符上限未读取")
            detail = f"PDF 共 {total} 页，已提取 {pages_read} 页文字，{len(text)} 字"
            return _ok_ext(text[:MAX_CHARS], detail, bool(unrec), "；".join(unrec))

        if ext in (".xlsx", ".xlsm"):
            import openpyxl
            try:
                wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
            except Exception as exc:  # noqa: BLE001
                return _fail_ext(f"Excel 文件无法打开或已损坏（{type(exc).__name__}）", "整个文件")
            lines, rows_written, chars, sheets_read, next_sheet = [], 0, 0, 0, None
            names = list(wb.sheetnames)
            try:
                for nm in names:
                    if chars >= MAX_CHARS:
                        next_sheet = nm
                        break
                    lines.append(f"[工作表 {nm}]")
                    sheets_read += 1
                    for row in wb[nm].iter_rows(values_only=True):
                        vals = [str(v).strip() for v in row if v is not None and str(v).strip() != ""]
                        if not vals:
                            continue
                        line = " | ".join(vals)
                        lines.append(line[:300])
                        rows_written += 1
                        chars += len(line)
                        if chars >= MAX_CHARS:
                            break
            finally:
                try:
                    wb.close()
                except Exception:  # noqa: BLE001
                    pass
            if rows_written == 0:
                return _fail_ext("Excel 中没有读取到任何非空单元格内容", "全部工作表")
            text = "\n".join(lines)[:MAX_CHARS]
            unrec = []
            if next_sheet:
                unrec.append(f"工作表「{next_sheet}」及其后未读取")
            detail = f"Excel 共 {len(names)} 个工作表，已读取 {sheets_read} 个、{rows_written} 行，{len(text)} 字"
            return _ok_ext(text, detail, bool(unrec), "；".join(unrec))

        if ext == ".xls":
            with open(path, "rb") as f:
                magic = f.read(8)
            if magic.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
                # True OLE2/BIFF8 legacy Excel. xlrd prints a warning for
                # unknown formula functions; keep it out of the console.
                import contextlib
                import xlrd
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    try:
                        wb = xlrd.open_workbook(path, formatting_info=False, logfile=io.StringIO())
                        names = list(wb.sheet_names())
                        lines, rows_written, chars, sheets_read, next_sheet = [], 0, 0, 0, None
                        for nm in names:
                            if chars >= MAX_CHARS:
                                next_sheet = nm
                                break
                            sh = wb.sheet_by_name(nm)
                            lines.append(f"[工作表 {nm}]")
                            sheets_read += 1
                            for r in range(sh.nrows):
                                vals = []
                                for c in range(sh.ncols):
                                    cell = sh.cell(r, c)
                                    v = cell.value
                                    if cell.ctype == xlrd.XL_CELL_DATE:
                                        try:
                                            v = xlrd.xldate_as_datetime(v, wb.datemode).isoformat(sep=" ")
                                        except Exception:  # noqa: BLE001
                                            pass
                                    s = str(v).strip()
                                    if s:
                                        vals.append(s)
                                if not vals:
                                    continue
                                line = " | ".join(vals)
                                lines.append(line[:300])
                                rows_written += 1
                                chars += len(line)
                                if chars >= MAX_CHARS:
                                    break
                    except Exception as exc:  # noqa: BLE001
                        return _fail_ext(f"旧版 Excel（.xls）无法打开或已损坏（{type(exc).__name__}: {str(exc)[:60]}）", "整个文件")
                if rows_written == 0:
                    return _fail_ext("xls 中没有读取到任何非空单元格内容", "全部工作表")
                text = "\n".join(lines)[:MAX_CHARS]
                unrec = []
                if next_sheet:
                    unrec.append(f"工作表「{next_sheet}」及其后未读取")
                if chars > len(text) or (next_sheet and rows_written and chars >= MAX_CHARS):
                    unrec.append("超出字符上限的后续单元格")
                detail = f"xls 共 {len(names)} 个工作表，已读取 {sheets_read} 个、{rows_written} 行，{len(text)} 字"
                return _ok_ext(text, detail, bool(unrec), "；".join(unrec))
            # Some systems export HTML/SpreadsheetML tables with a .xls name
            head = magic.lstrip().lower()
            if head.startswith((b"<html", b"<!doctype", b"<?xml", b"<table", b"<workbook")):
                raw = open(path, "r", encoding="utf-8", errors="ignore").read(200000)
                raw = re.sub(r"<script.*?</script>|<style.*?</style>", " ", raw, flags=re.S)
                text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw)).strip()
                if len(text) < 10:
                    return _fail_ext("xls（HTML/XML 表格）中未提取到正文文字", "整个文件")
                return _ok_ext(text[:MAX_CHARS], f"xls 内嵌 HTML/XML 表格正文，{len(text)} 字",
                               len(text) > MAX_CHARS, "超出字符上限的内容")
            return _fail_ext("无法识别的 .xls 文件格式（非 OLE2/BIFF8 或 HTML/XML 表格）", "整个文件")

        if ext == ".docx":
            try:
                with zipfile.ZipFile(path) as z:
                    if "word/document.xml" not in z.namelist():
                        return _fail_ext("docx 结构异常（缺少 word/document.xml）", "整个文件")
                    xml = z.read("word/document.xml").decode("utf-8", errors="ignore")
            except zipfile.BadZipFile:
                return _fail_ext("docx 文件损坏（不是有效的 OOXML 压缩包）", "整个文件")
            parts = []
            for p in re.findall(r"<w:p[ >].*?</w:p>", xml, flags=re.S):
                t = "".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", p)).strip()
                if t:
                    parts.append(t)
            text = "\n".join(parts)
            if len(text.strip()) < 5:
                return _fail_ext("docx 中未提取到正文文字（可能仅含图片/表格对象）", "整个文件")
            full_len = len(text)
            text = text[:MAX_CHARS]
            detail = f"docx 共 {len(parts)} 段，已提取 {len(text)} 字" + (f"（原文 {full_len} 字）" if full_len > len(text) else "")
            return _ok_ext(text, detail, full_len > len(text), "超出字符上限的后续段落")

        if ext == ".pptx":
            try:
                with zipfile.ZipFile(path) as z:
                    slides = [n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)]
                    slides.sort(key=lambda s: int(re.findall(r"(\d+)\.xml$", s)[0]))
                    if not slides:
                        return _fail_ext("pptx 中未找到幻灯片", "整个文件")
                    parts, empty_slides = [], []
                    for idx, s in enumerate(slides, start=1):
                        xml = z.read(s).decode("utf-8", errors="ignore")
                        t = " ".join(x for x in re.findall(r"<a:t>([^<]*)</a:t>", xml) if x.strip()).strip()
                        if t:
                            parts.append(f"[第{idx}页] {t}")
                        else:
                            empty_slides.append(idx)
            except zipfile.BadZipFile:
                return _fail_ext("pptx 文件损坏（不是有效的 OOXML 压缩包）", "整个文件")
            if not parts:
                return _fail_ext("pptx 各页均未提取到文字", "全部幻灯片")
            text = "\n".join(parts)
            unrec = [f"第 {_ranges(empty_slides)} 页无文字"] if empty_slides else []
            if len(text) > MAX_CHARS:
                text = text[:MAX_CHARS]
                unrec.append("超出字符上限的后续页")
            detail = f"pptx 共 {len(slides)} 页，已读取 {len(slides) - len(empty_slides)} 页文字"
            return _ok_ext(text, detail, bool(unrec), "；".join(unrec))

        if ext in (".html", ".htm"):
            raw = open(path, "r", encoding="utf-8", errors="ignore").read(200000)
            raw = re.sub(r"<script.*?</script>|<style.*?</style>", " ", raw, flags=re.S)
            text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw)).strip()
            if len(text) < 10:
                return _fail_ext("HTML 中未提取到正文文字", "整个文件")
            return _ok_ext(text[:MAX_CHARS], f"HTML 正文，{len(text)} 字", len(text) > MAX_CHARS, "超出字符上限的内容")

        if ext in (".txt", ".csv", ".md", ".json", ".xml", ".log"):
            raw = open(path, "r", encoding="utf-8", errors="ignore").read(MAX_CHARS * 2)
            text = raw.strip()
            if not text:
                return _fail_ext("文本类文件内容为空", "整个文件")
            return _ok_ext(text[:MAX_CHARS], f"纯文本，{len(text)} 字", len(text) > MAX_CHARS, "超出字符上限的内容")

        if ext == ".zip":
            try:
                with zipfile.ZipFile(path) as z:
                    infos = z.infolist()[:80]
            except zipfile.BadZipFile:
                return _fail_ext("ZIP 压缩包损坏，无法读取目录", "整个压缩包")
            names = [f"{i.filename}（{i.file_size} B）" for i in infos]
            text = "压缩包内文件清单：\n" + "\n".join(names)
            return _ok_ext(text[:MAX_CHARS], f"ZIP 压缩包，仅识别到文件清单（{len(infos)} 项），未解压内部文件内容",
                           True, "压缩包内所有文件的实际内容")

        if ext == ".dwg":
            return _fail_ext("DWG 图纸格式没有本机解析器（需 CAD 软件打开），未读取任何图形内容", "整个图纸文件")
        if ext in (".doc", ".xls", ".ppt"):
            return _fail_ext(f"旧版 Office 格式（{ext}）没有本机解析器，需转存为 docx/xlsx/pptx 后才能识别", "整个文件")
        return _fail_ext(f"本机没有 {ext or '未知'} 格式的解析器，无法读取文件内容", "整个文件")
    except Exception as exc:  # noqa: BLE001
        return _fail_ext(f"文件解析异常（{type(exc).__name__}: {str(exc)[:80]}）", "整个文件")


# ---------------------------------------------------------------- LLM
def ollama_chat_with_stats(prompt, images=None, timeout=240):
    """Call Ollama streaming and return (text, metrics).

    Metrics include first-token latency (TTFT), tokens/s, eval token count
    and total duration. Falls back to a non-streaming call if streaming fails.
    """
    payload = {
        "model": MODEL,
        "stream": True,
        "think": False,
        "keep_alive": "10m",  # 空闲10分钟自动卸载释放~3.3G；重新拉起由 ollama_window_hider 隐藏黑框
        "messages": [{"role": "user", "content": prompt}],
        "options": {"num_predict": 260, "temperature": 0.1},
    }
    if images:
        payload["messages"][0]["images"] = images
    data = json.dumps(payload).encode("utf-8")
    last = None
    for attempt in range(2):
        t0 = time.perf_counter()
        try:
            req = urllib.request.Request(OLLAMA, data=data, headers={"Content-Type": "application/json"})
            parts, meta, ttft = [], {}, None
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                for raw in resp:
                    line = raw.strip()
                    if not line:
                        continue
                    obj = json.loads(line)
                    chunk = (obj.get("message") or {}).get("content") or obj.get("response") or ""
                    if chunk and ttft is None:
                        ttft = time.perf_counter() - t0
                    parts.append(chunk)
                    if obj.get("done"):
                        meta = obj
            text = "".join(parts)
            total_s = time.perf_counter() - t0
            eval_ns = meta.get("eval_duration") or 0
            eval_count = meta.get("eval_count") or 0
            if eval_ns and eval_count:
                tok_s = eval_count / (eval_ns / 1e9)
            elif ttft is not None and total_s > ttft:
                tok_s = max(0, len(text) - 1) / (total_s - ttft)
            else:
                tok_s = None
            stats = {
                "ttft": round(ttft, 3) if ttft is not None else None,
                "tok_s": round(tok_s, 1) if tok_s is not None else None,
                "eval_count": eval_count or None,
                "total_s": round(total_s, 2),
            }
            with _STATS_LOCK:
                _LAST_LLM_STATS.clear()
                _LAST_LLM_STATS.update(stats)
            return text, stats
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(2)
    raise last  # type: ignore[misc]


def ollama_chat(prompt, images=None, timeout=240):
    text, _stats = ollama_chat_with_stats(prompt, images=images, timeout=timeout)
    return text


def parse_json_reply(text):
    if not text:
        return {}
    m = re.search(r"\{[\s\S]*\}", text)
    raw = m.group(0) if m else text
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        out = {}
        for key in ("content", "meaning", "cat", "tags"):
            mm = re.search(rf'"{key}"\s*:\s*"([^"]*)"', text)
            if mm:
                out[key] = mm.group(1)
        return out


def build_prompt(rec, extra, data_block):
    t = rec["traceability"]
    kind = rec["media"]["kind"]
    name = t.get("original_name") or ""
    lines = [
        f"媒体类型：{KIND_CN.get(kind, kind)}" + (f"；文件名：{name}" if name else ""),
        extra,
        data_block,
        "要求：",
        "1) 只能依据上面提供的媒体本身内容（画面/原文/转写）作答，禁止依据文件名、发送人或聊天上下文猜测或补全；",
        "2) 若提供的内容不足以识别出有效信息，content 直接写「未能从内容中识别出有效信息」，不得编造；",
        "3) meaning 只能是对 content 的客观概括，不得引入上面内容中没有出现的信息；",
        '只输出 JSON：{"content":"客观识别内容（可见文字/数字/主体/用途，≤80字）",'
        '"meaning":"基于上述内容的客观概括（≤50字）",'
        '"cat":"从[' + ",".join(CATS) + ']中选1个",'
        '"tags":["≤3个关键词"]}',
    ]
    return "\n".join(x for x in lines if x)


def resize_image_bytes(path, max_side=768):
    from PIL import Image
    im = Image.open(path)
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGB")
    im.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    im.convert("RGB").save(buf, format="JPEG", quality=78)
    return buf.getvalue()


# ---------------------------------------------------------------- blocks
def make_block(rec, parsed, detail="", partial=False, scope=""):
    t = rec["traceability"]
    content = (parsed.get("content") or "").strip()
    meaning = (parsed.get("meaning") or "").strip()
    cat = (parsed.get("cat") or "").strip()
    if cat not in CATS:
        cat = "其他"
    tags = parsed.get("tags") or []
    if isinstance(tags, str):
        tags = [tags]
    tags = [str(x).strip() for x in tags if str(x).strip()][:3]
    before, after = near_context(rec)
    ctx_summary = "；".join(before[-2:] + after[:2])[:200]
    name = t.get("original_name") or ""
    note = f"（解析范围：{detail}）" if detail else ""
    if partial and scope:
        content_out = f"{content}{note}；内容不完整，未识别范围：{scope}"
    else:
        content_out = f"{content}{note}"
    rationale = "仅依据已识别的媒体内容分析，未用上下文推测"
    if detail:
        rationale += f"；解析范围：{detail}"
    if partial and scope:
        rationale += f"；未识别范围：{scope}"
    return {
        "media_content": content_out,
        "transcript": rec["media"].get("voice_transcript_wecom", "") if rec["media"]["kind"] == "voice" else "",
        "semantic_summary": meaning or content,
        "context_summary": ctx_summary,
        "business_category": cat,
        "free_tags": tags,
        "flow_stage": "",
        "doc_slot": name,
        "rationale": rationale,
        "analyzer": "ai-media",
    }


def failed_block(rec, reason, scope):
    t = rec["traceability"]
    kind = rec["media"]["kind"]
    name = t.get("original_name") or ""
    return {
        "media_content": f"未识别到{KIND_CN.get(kind, kind)}内容：{reason}。未识别范围：{scope}。",
        "transcript": rec["media"].get("voice_transcript_wecom", "") if kind == "voice" else "",
        "semantic_summary": "",
        "context_summary": "",
        "business_category": "其他",
        "free_tags": [],
        "flow_stage": "",
        "doc_slot": name,
        "rationale": f"内容识别失败，未用上下文推测替代。失败原因：{reason}；未识别范围：{scope}",
        "analyzer": FAILED_ANALYZER,
    }


def _finish_llm(rec, parsed, detail, scope, partial=False):
    content = (parsed.get("content") or "").strip()
    if not content or content.startswith("未能从内容") or content.startswith("未能从该"):
        return failed_block(rec, content or "模型未返回可用的识别结果", scope or (detail or "全文"))
    return make_block(rec, parsed, detail, partial, scope)


# ---------------------------------------------------------------- video frames
def append_result(rid, block):
    with _print_lock:
        with open(RESULT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"rid": rid, "block": block}, ensure_ascii=False) + "\n")


def find_frames(rid):
    out = []
    for ext in ("ppm", "jpg"):
        out.extend(glob.glob(os.path.join(FRAMES_DIR, f"{rid}_*.{ext}")))
    return sorted(out)


def prepare_video_frames(records):
    """Copy pending videos into media_archive/_ai_tmp/videos and extract frames.

    Frame extraction runs in a one-off ``docker run --rm`` of the local image
    (has PyAV); no container is kept and no port is published.
    """
    os.makedirs(VULN_DIR, exist_ok=True)
    os.makedirs(FRAMES_DIR, exist_ok=True)
    copied = 0
    for rid, _rec, path in records:
        if find_frames(rid):
            continue
        ext = os.path.splitext(path)[1] or ".mp4"
        dst = os.path.join(VULN_DIR, rid + ext)
        try:
            if not os.path.isfile(dst) or os.path.getsize(dst) != os.path.getsize(path):
                shutil.copyfile(path, dst)
                copied += 1
        except OSError as exc:
            log(f"video copy failed {rid[:8]}: {exc}")
    if copied:
        log(f"copied {copied} videos for frame extraction")
    try:
        proc = subprocess.run(
            ["docker", "run", "--rm", "-v", f"{os.path.join(ROOT, 'media_archive')}:/archive",
             VIDEO_IMAGE, "python", "/archive/_ai_tmp/extract_frames.py"],
            capture_output=True, text=True, timeout=1800,
            creationflags=CREATE_NO_WINDOW, startupinfo=_si())
        out = ((proc.stdout or "") + (proc.stderr or "")).strip()
        log(f"frame extraction rc={proc.returncode} {out[-160:]}")
    except Exception as exc:  # noqa: BLE001
        log(f"frame extraction failed: {exc!r}")
    return {rid: find_frames(rid) for rid, _r, _p in records}


# ---------------------------------------------------------------- process
def process_item(rid, rec, path, frames=None):
    m = rec["media"]
    kind = m["kind"]
    name = rec["traceability"].get("original_name") or ""
    if not path or not os.path.isfile(path):
        t = rec.get("traceability", {})
        if t.get("message_content_type") == 101 or "tpdownloadmedia" in (t.get("message_text") or ""):
            reason = ("企微互通/外链消息的原图未下载到本机缓存"
                      "（需在企微中打开该图片触发下载；缓存到达后会自动回填并重新分析）")
        else:
            reason = "原始文件未缓存到本机，无法读取原文件"
        return failed_block(rec, reason, SCOPE_ALL.get(kind, "整个文件"))

    if kind == "voice":
        tr = (m.get("voice_transcript_wecom") or "").strip()
        if not tr:
            return failed_block(rec, "没有企微语音转写文本，本机未配置本地语音识别（ASR）模型", "整条语音内容")
        prompt = build_prompt(rec, f"语音消息，企微自动转写文本（共 {len(tr)} 字）：", tr[:1500])
        parsed = parse_json_reply(ollama_chat(prompt))
        return _finish_llm(rec, parsed, f"企微语音转写全文，{len(tr)} 字", "整条语音")

    if kind == "file":
        ext = (m.get("extension") or os.path.splitext(path)[1] or "").lower()
        res = extract_file(path, ext)
        if not res["ok"]:
            return failed_block(rec, res["reason"], res["scope"])
        excerpt = res["text"][:PROMPT_CHARS]
        prompt = build_prompt(
            rec,
            f"文件解析结果：{res['detail']}。下面是从该文件提取的原文"
            + ("节选" if len(res["text"]) > len(excerpt) or res["partial"] else "全文") + "：",
            "----- 文件原文开始 -----\n" + excerpt + "\n----- 文件原文结束 -----")
        parsed = parse_json_reply(ollama_chat(prompt))
        return _finish_llm(rec, parsed, res["detail"], res["scope"], res["partial"])

    if kind == "image":
        try:
            img_b64 = base64.b64encode(resize_image_bytes(path)).decode()
        except Exception as exc:  # noqa: BLE001
            return failed_block(rec, f"图片无法解码或已损坏（{type(exc).__name__}）", "整张图片")
        prompt = build_prompt(rec, "下面是这张图片本身的画面，请只根据画面内容识别。", "")
        parsed = parse_json_reply(ollama_chat(prompt, images=[img_b64]))
        return _finish_llm(rec, parsed, "整张图片（视觉识别）", "整张图片")

    if kind == "video":
        imgs = []
        for fp in (frames or [])[:3]:
            try:
                imgs.append(base64.b64encode(resize_image_bytes(fp)).decode())
            except Exception:  # noqa: BLE001
                pass
        if not imgs:
            return failed_block(rec, "视频抽帧失败（本机无可用视频解码器或视频文件损坏）", "整个视频画面")
        prompt = build_prompt(
            rec, f"下面是该视频按时间先后抽取的 {len(imgs)} 帧画面（非全程），请只根据画面内容识别。", "")
        parsed = parse_json_reply(ollama_chat(prompt, images=imgs))
        return _finish_llm(rec, parsed, f"视频抽帧 {len(imgs)} 帧画面（抽样，非全程）",
                           "未抽帧的其他时间段画面", partial=True)

    return failed_block(rec, f"不支持的媒体类型：{kind}", "整个媒体文件")


# ---------------------------------------------------------------- main
def _load_results():
    res = {}
    if os.path.isfile(RESULT_FILE):
        for line in open(RESULT_FILE, "r", encoding="utf-8"):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                res[obj["rid"]] = obj["block"]
            except Exception:  # noqa: BLE001
                continue
    return res


def _rewrite_results(results):
    tmp = RESULT_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for rid, block in results.items():
            f.write(json.dumps({"rid": rid, "block": block}, ensure_ascii=False) + "\n")
    os.replace(tmp, RESULT_FILE)


def _acquire_run_mutex():
    """Single-instance guard so scheduled auto runs and manual runs never overlap."""
    if os.name != "nt":
        return True
    import ctypes
    k = ctypes.windll.kernel32
    h = k.CreateMutexW(None, False, "Local\\WecomReaderAiAnalyze")
    if not h:
        return True
    if k.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        k.CloseHandle(h)
        return False
    globals()["_RUN_MUTEX"] = h
    return True


def main(argv=None):
    global _done, _total, _start
    ap = argparse.ArgumentParser()
    ap.add_argument("--redo", default="", help="comma list of: context, files, images, video, voice, all")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--auto", action="store_true", help="incremental run kicked by the 1-minute watchdog")
    ap.add_argument("--no-progress", action="store_true", help="do not open the progress console")
    args = ap.parse_args(argv)
    if not _acquire_run_mutex():
        log("another analysis run is in progress; skip")
        return

    os.makedirs(os.path.dirname(RESULT_FILE), exist_ok=True)
    full = config.full_archive_dir(config.archive_root())
    man = store.read_manifest(full)
    results = _load_results()
    tokens = {t.strip() for t in args.redo.split(",") if t.strip()}

    redo_set = set()
    if tokens:
        for rid, e in man.items():
            b = results.get(rid)
            if not b:
                continue
            kind = e.get("kind")
            if (("all" in tokens)
                    or ("context" in tokens and b.get("analyzer") == "ai-context")
                    or ("files" in tokens and kind == "file" and b.get("analyzer") in ("ai-media", FAILED_ANALYZER))
                    or (kind in tokens and b.get("analyzer") == "ai-media")):
                redo_set.add(rid)

    targets = []  # (rid, rec, path)
    # 1) incremental pending records
    for rid, e in man.items():
        if rid in redo_set or rid in results:
            continue
        if e.get("analysis_status") == "done":
            continue
        rp = store.record_path(full, e.get("project_slug", ""), rid)
        if not os.path.isfile(rp):
            continue
        rec = json.load(open(rp, encoding="utf-8"))
        if rec["parsed_content"]["status"] == "done":
            continue
        rel = rec["traceability"].get("original_attachment_rel")
        path = os.path.join(full, rel) if rec["media"].get("available") and rel else None
        targets.append((rid, rec, path))

    # 2) redo records (explicit re-analysis with the strict policy)
    old_blocks = {}
    for rid in sorted(redo_set):
        e = man[rid]
        rp = store.record_path(full, e.get("project_slug", ""), rid)
        if not os.path.isfile(rp):
            continue
        rec = json.load(open(rp, encoding="utf-8"))
        old_blocks[rid] = results.pop(rid)
        rel = rec["traceability"].get("original_attachment_rel")
        path = os.path.join(full, rel) if rec["media"].get("available") and rel else None
        targets.append((rid, rec, path))

    if args.limit:
        targets = targets[:args.limit]

    video_items = [(rid, rec, p) for rid, rec, p in targets
                   if rec["media"]["kind"] == "video" and p and os.path.isfile(p) and not find_frames(rid)]
    frames_map = {}
    if video_items:
        frames_map = prepare_video_frames(video_items)

    _total, _done, _start = len(targets), 0, time.time()
    log(f"targets={_total} (redo={len(redo_set)}, video_with_frames={len(video_items)})")
    if not targets:
        log("nothing to do")
        return

    names = _session_name_map() if not args.no_progress else {}
    items_meta = {}
    for rid, rec, _path in targets:
        t = rec.get("traceability") or {}
        cid = str(t.get("conversation_id") or "")
        items_meta[rid] = {
            "group": names.get(cid) or t.get("project_name") or cid or "未知群聊",
            "name": t.get("original_name") or rid[:12],
            "kind": rec["media"]["kind"],
        }
    if not args.no_progress:
        with _PROGRESS_LOCK:
            _PROGRESS.clear()
            _PROGRESS.update({
                "started": _start, "total": len(targets), "done": 0,
                "done_flag": False, "active": {}, "last": [], "stats": {},
                "summary": {},
            })
        _save_progress()
        _spawn_progress_window()

    new_results = {}
    errors = []

    def run_one(item):
        global _done
        rid, rec, path = item
        meta = items_meta.get(rid, {})
        with _PROGRESS_LOCK:
            _PROGRESS["active"] = dict(meta, rid=rid, started=time.time())
        _save_progress()
        t_item = time.time()
        try:
            blk = process_item(rid, rec, path, frames_map.get(rid))
            status = blk.get("analyzer") if blk else "EMPTY"
        except Exception as exc:  # noqa: BLE001
            blk, status = None, f"ERR {type(exc).__name__}: {str(exc)[:80]}"
        _record_llm_stats()
        _done += 1
        if blk is not None:
            new_results[rid] = blk
            results[rid] = blk
            append_result(rid, blk)
        else:
            if rid in old_blocks:
                results[rid] = old_blocks[rid]
            errors.append((rid, status))
        with _PROGRESS_LOCK:
            _PROGRESS["done"] = _done
            _PROGRESS["last"].append({
                "group": meta.get("group", ""), "name": meta.get("name", ""),
                "kind": meta.get("kind", ""), "status": status,
                "ok": blk is not None and status != FAILED_ANALYZER,
                "sec": round(time.time() - t_item, 1),
            })
            _PROGRESS["last"] = _PROGRESS["last"][-30:]
            if _done == _total:
                _PROGRESS["active"] = {}
        _save_progress()
        if _done % 5 == 0 or _done == _total or blk is None:
            log(f"{_done}/{_total} rid={rid[:8]} kind={rec['media']['kind']} {status}")
        return rid, blk, status

    with cf.ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        list(ex.map(run_one, targets))

    _rewrite_results(results)
    ok = sum(1 for b in new_results.values() if b.get("analyzer") == "ai-media")
    failed = sum(1 for b in new_results.values() if b.get("analyzer") == FAILED_ANALYZER)
    if _PROGRESS:
        with _PROGRESS_LOCK:
            _PROGRESS["done_flag"] = True
            _PROGRESS["active"] = {}
            _PROGRESS["summary"] = {"ok": ok, "failed": failed, "errors": len(errors)}
        _save_progress()
    log(f"done: recognized={ok}, failed={failed}, errors={len(errors)}")
    if errors:
        for rid, st in errors[:10]:
            log(f"  error rid={rid[:8]} {st}")

    if new_results:
        log(f"applying {len(new_results)} analysis blocks...")
        res = apply.apply_analysis(new_results)
        log(f"apply done: updated={res['updated']} missing={len(res['missing_ids'])}")
    for x in store.status(config.archive_root())["sets"]:
        if x["name"] == "wecom_conversation_archive":
            log(f"full archive: {x}")


if __name__ == "__main__":
    main()
