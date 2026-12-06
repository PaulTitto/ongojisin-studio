"""Shared helpers: media probing, FFmpeg subprocess wrappers, filename sanitization, and timestamps."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Iterable, List, Optional, Sequence, Tuple

from src.logger import get_logger

logger = get_logger(__name__)


@dataclass
class MediaInfo:
    """Technical metadata extracted via `ffprobe`."""

    path: Path
    duration: float
    width: int
    height: int
    fps: float
    has_video: bool
    has_audio: bool
    video_codec: str = ""
    audio_codec: str = ""
    creation_time: Optional[float] = None


class FFmpegError(RuntimeError):
    """Raised when an FFmpeg or FFprobe command exits with a non-zero code."""


def check_binary(binary_name: str) -> Optional[str]:
    """Return resolved executable path if available in PATH or direct path."""
    p = Path(binary_name)
    if p.exists() and p.is_file():
        return str(p.resolve())
    return shutil.which(binary_name)


def run_subprocess(
    cmd: Sequence[str],
    *,
    timeout: Optional[int] = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess cleanly without shell injection and with UTF-8 output."""
    logger.debug("Executing command: %s", " ".join(str(c) for c in cmd))
    completed = subprocess.run(
        [str(c) for c in cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if check and completed.returncode != 0:
        tail = (completed.stderr or completed.stdout or "").strip()[-1500:]
        raise FFmpegError(
            f"Command failed (exit {completed.returncode}): {cmd[0]}\n{tail}"
        )
    return completed


def _parse_fps(rate_str: str) -> float:
    if not rate_str or rate_str in {"0/0", "N/A"}:
        return 30.0
    if "/" in rate_str:
        num_s, den_s = rate_str.split("/", 1)
        try:
            num, den = float(num_s), float(den_s)
            if den > 0 and num > 0:
                return round(num / den, 3)
        except ValueError:
            return 30.0
    try:
        val = float(rate_str)
        return val if val > 0 else 30.0
    except ValueError:
        return 30.0


def _parse_iso_timestamp(ts_str: str) -> Optional[float]:
    if not ts_str:
        return None
    cleaned = ts_str.strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(cleaned).timestamp()
    except ValueError:
        return None


def probe_media(media_path: Path | str, ffprobe_bin: str = "ffprobe") -> MediaInfo:
    """Extract duration, resolution, FPS, and stream info via `ffprobe`."""
    path = Path(media_path)
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-of",
        "json",
        str(path),
    ]
    result = run_subprocess(cmd, check=True)
    data = json.loads(result.stdout or "{}")

    fmt = data.get("format", {})
    streams = data.get("streams", [])

    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = 0.0
    for candidate in (
        fmt.get("duration"),
        video_stream.get("duration") if video_stream else None,
        audio_stream.get("duration") if audio_stream else None,
    ):
        if candidate is not None:
            try:
                parsed = float(candidate)
                if parsed > 0:
                    duration = parsed
                    break
            except (TypeError, ValueError):
                continue

    width = int(video_stream.get("width", 1920)) if video_stream else 1920
    height = int(video_stream.get("height", 1080)) if video_stream else 1080
    fps = (
        _parse_fps(
            video_stream.get("avg_frame_rate")
            or video_stream.get("r_frame_rate")
            or "30/1"
        )
        if video_stream
        else 30.0
    )
    # Guard against weird VFR probe outputs like 1000 fps
    if fps < 1.0 or fps > 120.0:
        fps = 30.0

    tags = fmt.get("tags", {}) or {}
    creation_time = _parse_iso_timestamp(tags.get("creation_time", ""))

    return MediaInfo(
        path=path,
        duration=duration,
        width=width,
        height=height,
        fps=fps,
        has_video=video_stream is not None,
        has_audio=audio_stream is not None,
        video_codec=str(video_stream.get("codec_name", "")) if video_stream else "",
        audio_codec=str(audio_stream.get("codec_name", "")) if audio_stream else "",
        creation_time=creation_time,
    )


def detect_nvenc_available(ffmpeg_bin: str = "ffmpeg") -> bool:
    """Actively test whether NVIDIA NVENC hardware encoding works on this machine."""
    if not check_binary(ffmpeg_bin):
        return False
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=256x256:d=0.1",
        "-frames:v",
        "2",
        "-c:v",
        "h264_nvenc",
        "-f",
        "null",
        "-",
    ]
    try:
        res = run_subprocess(cmd, timeout=15, check=False)
        return res.returncode == 0
    except Exception:
        return False


def get_file_creation_timestamp(file_path: Path) -> float:
    """Return the best available chronological creation timestamp for a file."""
    stat = file_path.stat()
    # macOS / newer Linux filesystems provide st_birthtime
    birthtime = getattr(stat, "st_birthtime", None)
    if birthtime is not None and birthtime > 0:
        return float(birthtime)
    # On Windows, st_ctime is creation time; on Linux, min(ctime, mtime) is safer
    if os.name == "nt":
        return float(stat.st_ctime)
    return float(min(stat.st_ctime, stat.st_mtime))


def sanitize_filename(name: str, max_length: int = 64) -> str:
    """Convert an arbitrary highlight title into a clean, cross-platform filename slug."""
    cleaned = name.strip()
    # Replace forbidden path characters and excessive punctuation
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", cleaned)
    cleaned = re.sub(r"[^\w\s\-]+", "", cleaned, flags=re.UNICODE)
    cleaned = re.sub(r"[\s\-]+", "_", cleaned).strip("_")
    if not cleaned:
        cleaned = "Highlight_Clip"
    return cleaned[:max_length].rstrip("_") or "Highlight_Clip"


def format_timestamp(seconds: float) -> str:
    """Format seconds into HH:MM:SS.mmm."""
    seconds = max(0.0, float(seconds))
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = seconds % 60
    return f"{hours:02d}:{minutes:02d}:{secs:06.3f}"


def parse_timestamp(value: object) -> float:
    """Parse float seconds or `HH:MM:SS(.mmm)` / `MM:SS` timestamp strings into seconds."""
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    text = str(value).strip()
    if not text:
        return 0.0
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    parts = text.split(":")
    if len(parts) == 2:
        mins, secs = parts
        return max(0.0, float(mins) * 60.0 + float(secs))
    if len(parts) == 3:
        hrs, mins, secs = parts
        return max(0.0, float(hrs) * 3600.0 + float(mins) * 60.0 + float(secs))
    raise ValueError(f"Unrecognized timestamp format: {value!r}")


def build_session_id(device_label: str = "LOCAL") -> str:
    """Generate a human-readable, sortable unique session ID."""
    now = datetime.now().strftime("%Y%m%d_%H%M%S")
    label_slug = sanitize_filename(device_label or "USB", max_length=20)
    return f"{now}_{label_slug}"


def compute_content_fingerprint(
    device_serial: str,
    files: Iterable[Tuple[str, int, int]],
) -> str:
    """Compute a deterministic SHA-256 fingerprint for a drive + video file snapshot.

    `files` is an iterable of `(relative_path_lower, file_size_bytes, int_mtime)`.
    """
    hasher = hashlib.sha256()
    hasher.update((device_serial or "UNKNOWN_SERIAL").encode("utf-8"))
    hasher.update(b"\n")
    for rel_path, size, mtime in sorted(files):
        hasher.update(f"{rel_path}|{size}|{mtime}\n".encode("utf-8"))
    return hasher.hexdigest()


def escape_ffmpeg_concat_path(path: Path) -> str:
    """Format and escape a file path for FFmpeg's concat demuxer list file."""
    posix_path = path.resolve().as_posix()
    return posix_path.replace("'", r"'\''")
