"""Thin ffmpeg/ffprobe helpers.

Copied from autoreel/ff.py so livecart stays self-contained; the only changes are
standard-library logging in place of autoreel's log module, and the framemd5 and
iter_rgb_frames helpers at the end.
"""
import json
import logging
import subprocess
from collections.abc import Iterator
from pathlib import Path

log = logging.getLogger(__name__)


class FFmpegError(RuntimeError):
    pass


def run(cmd: list, cwd: Path | None = None, capture_bytes: bool = False):
    cmd = [str(c) for c in cmd]
    log.debug("$ %s", " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, cwd=cwd, text=not capture_bytes)
    if proc.returncode != 0:
        err = proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode(errors="replace")
        raise FFmpegError(f"{cmd[0]} failed ({proc.returncode}):\n{err[-3000:]}")
    return proc


def probe(path: Path) -> dict:
    return json.loads(run(["ffprobe", "-v", "error", "-print_format", "json",
                           "-show_format", "-show_streams", path]).stdout)


def duration(path: Path) -> float:
    return float(probe(path)["format"]["duration"])


def video_size(path: Path) -> tuple[int, int]:
    v = next(s for s in probe(path)["streams"] if s["codec_type"] == "video")
    w, h = int(v["width"]), int(v["height"])
    rot = int(v.get("tags", {}).get("rotate", 0) or 0)
    for sd in v.get("side_data_list", []):
        rot = int(sd.get("rotation", rot))
    return (h, w) if abs(rot) % 180 == 90 else (w, h)


def has_audio(path: Path) -> bool:
    return any(s["codec_type"] == "audio" for s in probe(path)["streams"])


def grab_frames(video: Path, times: list[float], out_dir: Path, width: int = 512) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for i, t in enumerate(times):
        p = out_dir / f"f{i:02d}_{t:.1f}.jpg"
        run(["ffmpeg", "-y", "-ss", f"{t:.2f}", "-i", video, "-frames:v", "1",
             "-vf", f"scale={width}:-2", "-q:v", "4", p])
        paths.append(p)
    return paths


def framemd5(path: Path, stream: str = "v:0") -> list[str]:
    """Per-frame MD5 list of the decoded stream (ffmpeg -f framemd5), comments dropped.

    Each line is "stream, dts, pts, duration, size, md5". Used to prove that decoding
    the same file gives the same pixels every time.
    """
    proc = run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", path,
                "-map", f"0:{stream}", "-f", "framemd5", "-"])
    return [line for line in proc.stdout.splitlines() if line and not line.startswith("#")]


def iter_rgb_frames(path: Path, width: int, height: int) -> Iterator[bytes]:
    """Decode every video frame of path as raw RGB24 bytes, in order, without
    resizing. The caller gives the expected size; a short read raises."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(path),
           "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    log.debug("$ %s", " ".join(cmd))
    frame_bytes = width * height * 3
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        while True:
            buf = proc.stdout.read(frame_bytes)
            if not buf:
                break
            if len(buf) != frame_bytes:
                raise FFmpegError(f"short frame from {path}: {len(buf)} of {frame_bytes} bytes")
            yield buf
    finally:
        proc.stdout.close()
        err = proc.stderr.read().decode(errors="replace")
        proc.stderr.close()
        code = proc.wait()
    if code != 0:
        raise FFmpegError(f"ffmpeg failed ({code}) decoding {path}:\n{err[-3000:]}")
