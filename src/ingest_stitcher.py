"""Stage 1: Auto-Ingest & Lossless Video Stitching.

Discovers raw video clips (`.mkv`, `.mok`, `.mp4`, `.mov`) from a USB drive or local
directory, sorts them chronologically by creation time, copies them into
`./staging/<session_id>/raw/`, and stitches them losslessly with FFmpeg concat
(`-f concat -safe 0 -c copy`).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import shutil
from typing import List, Optional, Tuple

from src.config import AppConfig
from src.dit_offload import (
    CameraCardProfile,
    OffloadFileRecord,
    classify_file_camera_role,
    detect_camera_card,
    enrich_offload_records_with_media,
    verified_offload_copy,
)
from src.logger import get_logger
from src.utils import (
    FFmpegError,
    MediaInfo,
    compute_content_fingerprint,
    escape_ffmpeg_concat_path,
    get_file_creation_timestamp,
    probe_media,
    run_subprocess,
    sanitize_filename,
)

logger = get_logger(__name__)

IGNORED_DIR_NAMES = {
    "system volume information",
    "$recycle.bin",
    ".trashes",
    ".spotlight-v100",
    ".fseventsd",
    "__macosx",
}


@dataclass
class IngestResult:
    """Artifacts produced by Stage 1 (DIT Offload Pro + Lossless Stitching)."""

    session_staging_dir: Path
    raw_dir: Path
    source_files: List[Path]
    staged_files: List[Path]
    concat_list_path: Path
    stitched_video: Path
    media_info: MediaInfo
    used_stream_copy: bool
    camera_profile: Optional[CameraCardProfile] = None
    offload_records: List[OffloadFileRecord] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.offload_records is None:
            self.offload_records = []


def _natural_sort_key(text: str) -> List[object]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", text)]


def discover_video_files(
    source_path: Path | str,
    extensions: Tuple[str, ...] = (".mkv", ".mok", ".mp4", ".mov", ".mxf", ".mts"),
    min_size_bytes: int = 1024,
) -> List[Path]:
    """Find raw video files in `source_path` sorted chronologically by creation time."""
    root = Path(source_path)
    normalized_exts = {ext.lower() for ext in extensions}

    if not root.exists():
        raise FileNotFoundError(f"Source path does not exist: {root}")

    if root.is_file():
        if root.suffix.lower() not in normalized_exts:
            raise ValueError(
                f"Unsupported video extension {root.suffix!r}. Supported: {sorted(normalized_exts)}"
            )
        return [root]

    found: List[Path] = []
    for path in root.rglob("*"):
        try:
            if not path.is_file():
                continue
        except OSError:
            continue

        # Skip OS hidden/system directories and macOS AppleDouble resource forks
        if path.name.startswith(".") or path.name.startswith("._"):
            continue
        if any(part.lower() in IGNORED_DIR_NAMES for part in path.relative_to(root).parts[:-1]):
            continue

        if path.suffix.lower() not in normalized_exts:
            continue

        try:
            if path.stat().st_size < min_size_bytes:
                logger.debug("Skipping tiny/empty file: %s", path)
                continue
        except OSError:
            continue

        found.append(path)

    # Sort chronologically by creation time, then modification time, then natural filename
    def _chrono_key(p: Path) -> Tuple[float, float, List[object]]:
        try:
            ctime = get_file_creation_timestamp(p)
            mtime = p.stat().st_mtime
        except OSError:
            ctime, mtime = 0.0, 0.0
        return (ctime, mtime, _natural_sort_key(p.name))

    found.sort(key=_chrono_key)
    return found


def compute_source_fingerprint(
    device_serial: str,
    source_root: Path | str,
    video_files: List[Path],
) -> str:
    """Create a deterministic fingerprint from device serial and discovered video snapshot."""
    root = Path(source_root)
    entries: List[Tuple[str, int, int]] = []
    for vf in video_files:
        try:
            rel = vf.relative_to(root).as_posix().lower() if root.is_dir() else vf.name.lower()
            stat = vf.stat()
            entries.append((rel, int(stat.st_size), int(stat.st_mtime)))
        except OSError:
            entries.append((vf.name.lower(), 0, 0))
    return compute_content_fingerprint(device_serial, entries)


def _choose_stitched_extension(staged_files: List[Path]) -> str:
    """Select the safest lossless container extension for `-f concat -c copy`."""
    exts = {p.suffix.lower() for p in staged_files}
    if exts == {".mp4"}:
        return ".mp4"
    if exts == {".mov"}:
        return ".mov"
    # `.mkv` cleanly accommodates `.mkv`, `.mok`, and mixed container/codec combinations
    return ".mkv"


def _write_concat_list(staged_files: List[Path], concat_list_path: Path) -> None:
    lines = [f"file '{escape_ffmpeg_concat_path(p)}'" for p in staged_files]
    concat_list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _run_concat_copy(
    ffmpeg_bin: str,
    concat_list_path: Path,
    output_path: Path,
) -> None:
    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_list_path),
        "-c",
        "copy",
        str(output_path),
    ]
    run_subprocess(cmd, check=True)


def _run_concat_reencode_fallback(
    ffmpeg_bin: str,
    ffprobe_bin: str,
    staged_files: List[Path],
    output_path: Path,
) -> None:
    """Safe fallback if raw files have incompatible codecs/resolutions for `-c copy`."""
    first_info = probe_media(staged_files[0], ffprobe_bin=ffprobe_bin)
    target_w = first_info.width
    target_h = first_info.height
    target_fps = first_info.fps

    cmd: List[str] = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "warning",
    ]
    filter_parts: List[str] = []
    concat_inputs: List[str] = []

    for idx, fpath in enumerate(staged_files):
        info = probe_media(fpath, ffprobe_bin=ffprobe_bin)
        cmd.extend(["-i", str(fpath)])
        filter_parts.append(
            f"[{idx}:v]scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
            f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,fps={target_fps},"
            f"setsar=1,format=yuv420p[v{idx}]"
        )
        if info.has_audio:
            filter_parts.append(
                f"[{idx}:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
                f"aresample=async=1[a{idx}]"
            )
        else:
            dur = max(0.1, info.duration)
            filter_parts.append(
                f"anullsrc=r=48000:cl=stereo,atrim=0:{dur:.3f},asetpts=N/SR/TB[a{idx}]"
            )
        concat_inputs.append(f"[v{idx}][a{idx}]")

    n = len(staged_files)
    filter_parts.append(f"{''.join(concat_inputs)}concat=n={n}:v=1:a=1[outv][outa]")
    filter_complex = ";".join(filter_parts)

    cmd.extend(
        [
            "-filter_complex",
            filter_complex,
            "-map",
            "[outv]",
            "-map",
            "[outa]",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            str(output_path),
        ]
    )
    run_subprocess(cmd, check=True)


def ingest_and_stitch(
    source_files: List[Path],
    session_id: str,
    config: AppConfig,
    *,
    source_root: Optional[Path] = None,
) -> IngestResult:
    """DIT-verified offload copy into `./staging/<session_id>/raw/` (plus optional archive) and lossless FFmpeg stitch."""
    if not source_files:
        raise ValueError("No raw video files provided for ingest.")

    session_staging_dir = config.staging_dir / session_id
    raw_dir = session_staging_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    detect_root = source_root or source_files[0].parent
    camera_profile = detect_camera_card(detect_root, source_files)
    logger.info(
        "[Stage 1 / DIT] Detected camera card: %s (color hint: %s, checksum=%s)",
        camera_profile.display_label,
        camera_profile.suggested_color_space,
        config.dit_checksum_algo.upper() if config.enable_dit_checksum else "disabled",
    )

    archive_root: Optional[Path] = None
    if config.dit_archive_dir and config.dit_archive_dir.strip():
        archive_root = Path(config.dit_archive_dir.strip()) / session_id
        logger.info("[Stage 1 / DIT] Dual-Copy Archive enabled -> %s", archive_root)

    staged_files: List[Path] = []
    offload_records: List[OffloadFileRecord] = []
    logger.info(
        "[Stage 1] Offloading %d raw video file(s) to staging: %s",
        len(source_files),
        raw_dir,
    )
    for idx, src in enumerate(source_files, start=1):
        safe_stem = sanitize_filename(src.stem, max_length=48)
        cam_brand, cam_role = classify_file_camera_role(src, camera_profile)
        dest = raw_dir / f"{idx:04d}_{cam_role}_{safe_stem}{src.suffix.lower()}"
        arch_dest = (archive_root / cam_role / src.name) if archive_root is not None else None

        rec = verified_offload_copy(
            index=idx,
            src=src,
            dst=dest,
            algo=config.dit_checksum_algo,
            verify=config.enable_dit_checksum,
            archive_dst=arch_dest,
            camera_brand=cam_brand,
            camera_role=cam_role,
        )
        staged_files.append(dest)
        offload_records.append(rec)
        logger.info(
            "  [DIT %d/%d] %s [%s] -> %s | %s=%s… (%s)",
            idx,
            len(source_files),
            src.name,
            cam_role,
            dest.name,
            rec.checksum_algo.upper(),
            rec.source_checksum[:12],
            "VERIFIED" if rec.verified else "COPIED",
        )

    if config.generate_dit_report:
        enrich_offload_records_with_media(
            offload_records,
            ffmpeg_bin=config.ffmpeg_bin,
            ffprobe_bin=config.ffprobe_bin,
        )

    concat_list_path = session_staging_dir / "concat_list.txt"
    _write_concat_list(staged_files, concat_list_path)

    stitched_ext = _choose_stitched_extension(staged_files)
    stitched_video = session_staging_dir / f"stitched{stitched_ext}"
    used_stream_copy = True

    logger.info(
        "[Stage 1] Stitching %d clip(s) losslessly (`-f concat -safe 0 -c copy`) -> %s",
        len(staged_files),
        stitched_video.name,
    )
    try:
        _run_concat_copy(config.ffmpeg_bin, concat_list_path, stitched_video)
    except FFmpegError as first_err:
        # If container was .mp4/.mov and failed due to codec/ext mismatch, retry lossless in .mkv
        if stitched_ext != ".mkv":
            logger.warning(
                "Lossless concat into %s failed; retrying lossless stream-copy into .mkv container.",
                stitched_ext,
            )
            stitched_video = session_staging_dir / "stitched.mkv"
            try:
                _run_concat_copy(config.ffmpeg_bin, concat_list_path, stitched_video)
            except FFmpegError as mkv_err:
                logger.warning(
                    "Lossless stream-copy failed (%s). Falling back to normalized re-encode concat.",
                    mkv_err,
                )
                used_stream_copy = False
                stitched_video = session_staging_dir / "stitched.mkv"
                _run_concat_reencode_fallback(
                    config.ffmpeg_bin,
                    config.ffprobe_bin,
                    staged_files,
                    stitched_video,
                )
        else:
            logger.warning(
                "Lossless stream-copy failed (%s). Falling back to normalized re-encode concat.",
                first_err,
            )
            used_stream_copy = False
            _run_concat_reencode_fallback(
                config.ffmpeg_bin,
                config.ffprobe_bin,
                staged_files,
                stitched_video,
            )

    media_info = probe_media(stitched_video, ffprobe_bin=config.ffprobe_bin)
    logger.info(
        "[Stage 1] Stitched video ready: %s (%.1fs, %dx%d @ %.2ffps, audio=%s, copy=%s)",
        stitched_video.name,
        media_info.duration,
        media_info.width,
        media_info.height,
        media_info.fps,
        media_info.has_audio,
        used_stream_copy,
    )

    return IngestResult(
        session_staging_dir=session_staging_dir,
        raw_dir=raw_dir,
        source_files=list(source_files),
        staged_files=staged_files,
        concat_list_path=concat_list_path,
        stitched_video=stitched_video,
        media_info=media_info,
        used_stream_copy=used_stream_copy,
        camera_profile=camera_profile,
        offload_records=offload_records,
    )
