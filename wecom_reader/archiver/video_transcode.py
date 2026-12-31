"""Transcode HEVC/H.265 WeCom videos to browser-playable H.264 (faststart).

Chrome/Edge cannot decode HEVC (`hvc1`) in <video>, so archived WeCom videos
appear as a black box. This module converts them to H.264/yuv420p with moov
atom at the front, using the existing PyAV-enabled Docker image (no new host
dependencies).

Transcoded files live under ``media_archive/_transcoded/<same relative path>``
so the viewer's ``/api/media/<rel>`` can transparently serve the H.264 copy.
"""

import os
import subprocess

CREATE_NO_WINDOW = 0x08000000
VIDEO_IMAGE = "wecom-reader-wecom-reader:latest"

# Runs inside the PyAV Docker container; args: <src> <dst>
_TRANSCODE_PY = r"""
import av, sys, os, time
src, dst = sys.argv[1], sys.argv[2]
t0 = time.time()
inp = av.open(src)
vstream = next(s for s in inp.streams if s.type == 'video')
os.makedirs(os.path.dirname(dst), exist_ok=True)
out = av.open(dst, 'w', options={'movflags': '+faststart'})
w, h = vstream.width, vstream.height
if w > 1280 or h > 720:
    scale = min(1280 / w, 720 / h)
    w = int(w * scale) // 2 * 2
    h = int(h * scale) // 2 * 2
ostream = out.add_stream('libx264', rate=30, options={'preset': 'ultrafast', 'crf': '26'})
ostream.width = w
ostream.height = h
ostream.pix_fmt = 'yuv420p'
n = 0
for frame in inp.decode(video=0):
    frame.pts = None
    n += 1
    for pkt in ostream.encode(frame):
        out.mux(pkt)
for pkt in ostream.encode():
    out.mux(pkt)
out.close()
inp.close()
print('OK', n, 'frames', round(time.time() - t0, 1), 's', os.path.getsize(dst), 'bytes')
"""


def _si():
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return si


def _media_archive_root() -> str:
    # this file lives at <repo>/wecom_reader/archiver/video_transcode.py
    return os.path.abspath(os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "..", "media_archive"
    ))


def is_hevc(path: str) -> bool:
    """Detect hvc1/hev1 box in file header or tail (moov often at end)."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(65536)
            f.seek(max(0, size - 262144))
            tail = f.read()
        blob = head + tail
        return b"hvc1" in blob or b"hev1" in blob
    except OSError:
        return False


def is_h264(path: str) -> bool:
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(65536)
            f.seek(max(0, size - 262144))
            tail = f.read()
        return b"avc1" in (head + tail)
    except OSError:
        return False


def transcoded_path(media_archive_dir: str, rel: str) -> str:
    return os.path.join(media_archive_dir, "_transcoded", *rel.replace("\\", "/").split("/"))


def transcode(src: str, dst: str, media_archive_dir: str | None = None) -> bool:
    """Run one HEVC -> H264 transcode via Docker PyAV."""
    root = os.path.abspath(media_archive_dir or _media_archive_root())
    rel_src = os.path.relpath(src, root).replace(os.sep, "/")
    rel_dst = os.path.relpath(dst, root).replace(os.sep, "/")
    cmd = [
        "docker", "run", "--rm",
        "-v", f"{root}:/archive",
        "--entrypoint", "python", VIDEO_IMAGE,
        "-c", _TRANSCODE_PY,
        f"/archive/{rel_src}", f"/archive/{rel_dst}",
    ]
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, timeout=600,
            creationflags=CREATE_NO_WINDOW, startupinfo=_si(),
        )
        return r.returncode == 0 and os.path.isfile(dst) and os.path.getsize(dst) > 0
    except (OSError, subprocess.SubprocessError):
        return False


def ensure_playable(media_archive_dir: str, rel: str) -> str | None:
    """Return path to a browser-playable H.264 file, transcoding if needed."""
    src = os.path.join(media_archive_dir, *rel.replace("\\", "/").split("/"))
    if not os.path.isfile(src):
        return None
    ext = os.path.splitext(src)[1].lower()
    if ext not in (".mp4", ".mov", ".m4v", ".mkv", ".avi"):
        return src
    if not is_hevc(src):
        return src
    dst = transcoded_path(media_archive_dir, rel)
    if os.path.isfile(dst) and os.path.getsize(dst) > 0 and is_h264(dst):
        return dst
    if transcode(src, dst, media_archive_dir):
        return dst
    return None


def batch_transcode(media_archive_dir: str | None = None, verbose: bool = True) -> dict:
    """Transcode all HEVC videos in media_archive (skip already-transcoded)."""
    root = os.path.abspath(media_archive_dir or _media_archive_root())
    skip_roots = [os.path.abspath(os.path.join(root, d)) for d in ("_transcoded", "_ai_tmp")]
    videos = []
    for dirpath, dirnames, filenames in os.walk(root):
        abs_dir = os.path.abspath(dirpath)
        if any(abs_dir == s or abs_dir.startswith(s + os.sep) for s in skip_roots):
            dirnames[:] = []
            continue
        for fn in filenames:
            if os.path.splitext(fn)[1].lower() in (".mp4", ".mov", ".m4v", ".mkv", ".avi"):
                videos.append(os.path.join(dirpath, fn))
    hevc = [p for p in videos if is_hevc(p)]
    done = skipped = failed = 0
    if verbose:
        print(f"[video] total={len(videos)} hevc={len(hevc)} root={root}", flush=True)
    for idx, p in enumerate(hevc, 1):
        rel = os.path.relpath(p, root).replace(os.sep, "/")
        dst = transcoded_path(root, rel)
        if os.path.isfile(dst) and os.path.getsize(dst) > 0 and is_h264(dst):
            skipped += 1
            continue
        ok = transcode(p, dst, root)
        if ok:
            done += 1
        else:
            failed += 1
        if verbose:
            print(f"[video] {idx}/{len(hevc)} {'OK' if ok else 'FAIL'} {rel}", flush=True)
    skipped += len(videos) - len(hevc)
    res = {"transcoded": done, "skipped": skipped, "failed": failed}
    if verbose:
        print("[video] DONE", res, flush=True)
    return res


if __name__ == "__main__":
    import json
    print(json.dumps(batch_transcode(), ensure_ascii=False))
