"""Stage 4: Final Compositing & Render to `.mov`.

For each selected highlight segment, runs FFmpeg to:
  a. Trim the stitched main video to `[start, end]`.
  b. Composite the Nano Banana frame overlay (`./assets/overlay.png`), supporting
     both transparent PNG alpha and `#00FF00` green-screen chromakey.
  c. Prepend the motion intro clip (Google Veo or `./assets/intro.mp4`) with full
     resolution/FPS/pixel-format/audio normalization (including silent-intro audio fill).
  d. Encode to `./output/<session_id>/<nomor>_<judul>.mov` using NVIDIA GPU NVENC
     (`h264_nvenc`) with automatic fallback to CPU `libx264`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

from src.ai_director import HighlightSegment
from src.branding import BrandingPlan
from src.config import AppConfig
from src.logger import get_logger
from src.utils import (
    FFmpegError,
    MediaInfo,
    detect_nvenc_available,
    probe_media,
    run_subprocess,
    sanitize_filename,
)

logger = get_logger(__name__)


@dataclass
class RenderedClip:
    """Metadata for a single finished `.mov` deliverable."""

    clip_index: int
    highlight: HighlightSegment
    output_path: Path
    encoder_used: str
    intro_source: str
    file_size_bytes: int


def _even_dim(value: int) -> int:
    """Ensure video dimensions are even numbers (required by H.264 yuv420p)."""
    val = max(2, int(value))
    return val if val % 2 == 0 else val - 1


def _escape_ffmpeg_filter_path(path: Path) -> str:
    """Escape an OS file path for FFmpeg `lut3d=file='...'` / `drawtext=fontfile='...'`."""
    posix = path.resolve().as_posix()
    # Inside FFmpeg filter options, Windows drive colons (`C:/`) must be escaped as `C\:/`
    return posix.replace("\\", "/").replace(":", r"\:").replace("'", r"\'")


def _escape_drawtext_text(text: str) -> str:
    """Escape text safely for FFmpeg `drawtext=text='...'`."""
    return (
        text.replace("\\", r"\\")
        .replace(":", r"\:")
        .replace("'", r"\'")
        .replace("%", r"\%")
    )


def _find_system_font(monospace: bool = False) -> Optional[Path]:
    """Locate a reliable TrueType font file on Windows, macOS, or Linux."""
    candidates: List[Path] = []
    if monospace:
        candidates.extend(
            [
                Path(r"C:\Windows\Fonts\consola.ttf"),
                Path(r"C:\Windows\Fonts\lucon.ttf"),
                Path(r"C:\Windows\Fonts\cour.ttf"),
                Path("/System/Library/Fonts/Menlo.ttc"),
                Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"),
            ]
        )
    candidates.extend(
        [
            Path(r"C:\Windows\Fonts\segoeui.ttf"),
            Path(r"C:\Windows\Fonts\arial.ttf"),
            Path("/System/Library/Fonts/Helvetica.ttc"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        ]
    )
    for font_path in candidates:
        if font_path.exists() and font_path.is_file():
            return font_path
    return None


def _seconds_to_smpte_tc(seconds: float, fps: float) -> str:
    """Format seconds into escaped SMPTE timecode `HH\\:MM\\:SS\\:FF` for FFmpeg drawtext."""
    rate = max(1, int(round(fps)))
    total_frames = max(0, int(round(max(0.0, seconds) * rate)))
    ff = total_frames % rate
    total_secs = total_frames // rate
    ss = total_secs % 60
    mm = (total_secs // 60) % 60
    hh = (total_secs // 3600) % 24
    return f"{hh:02d}\\:{mm:02d}\\:{ss:02d}\\:{ff:02d}"


def _build_dailies_drawtext_filters(
    branding: BrandingPlan,
    *,
    target_w: int,
    target_h: int,
    target_fps: float,
    clip_start: float,
) -> List[str]:
    """Build FFmpeg `drawtext` filter expressions for Dailies Watermark & Timecode Burn-In."""
    exprs: List[str] = []

    if branding.enable_watermark and branding.watermark_text.strip():
        font = _find_system_font(monospace=False)
        font_opt = f"fontfile='{_escape_ffmpeg_filter_path(font)}':" if font else ""
        wm_text = _escape_drawtext_text(branding.watermark_text.strip())
        wm_size = max(18, int(target_h * 0.036))
        opacity = min(1.0, max(0.05, float(branding.watermark_opacity)))
        pos = branding.watermark_position.lower()
        if pos == "top_right":
            xy = "x=w-text_w-28:y=26"
        elif pos == "bottom_left":
            xy = "x=28:y=h-text_h-26"
        else:
            xy = "x=(w-text_w)/2:y=(h-text_h)/2"

        exprs.append(
            f"drawtext={font_opt}text='{wm_text}':fontsize={wm_size}:"
            f"fontcolor=white@{opacity:.2f}:shadowcolor=black@{min(0.6, opacity + 0.12):.2f}:"
            f"shadowx=2:shadowy=2:{xy}"
        )

    if branding.enable_timecode_burnin:
        mono_font = _find_system_font(monospace=True)
        font_opt = f"fontfile='{_escape_ffmpeg_filter_path(mono_font)}':" if mono_font else ""
        tc_rate = max(1, int(round(target_fps)))
        tc_start = _seconds_to_smpte_tc(clip_start, tc_rate)
        tc_size = max(16, int(target_h * 0.032))
        tc_pos = branding.timecode_position.lower()
        if tc_pos == "top_right":
            xy = "x=w-text_w-24:y=20"
        elif tc_pos == "top_left":
            xy = "x=24:y=20"
        elif tc_pos == "bottom_right":
            xy = "x=w-text_w-24:y=h-text_h-22"
        else:
            xy = "x=(w-text_w)/2:y=h-text_h-22"

        exprs.append(
            f"drawtext={font_opt}timecode='{tc_start}':rate={tc_rate}:"
            f"fontsize={tc_size}:fontcolor=white@0.92:box=1:boxcolor=black@0.58:"
            f"boxborderw=8:{xy}"
        )

    return exprs


def build_compositor_command(
    *,
    main_video: Path,
    main_info: MediaInfo,
    highlight: HighlightSegment,
    branding: BrandingPlan,
    output_path: Path,
    config: AppConfig,
    use_nvenc: bool,
    intro_info: Optional[MediaInfo] = None,
) -> List[str]:
    """Assemble the complete FFmpeg command for trimming, overlaying, intro concat, and `.mov` render."""
    target_w = _even_dim(main_info.width)
    target_h = _even_dim(main_info.height)
    target_fps = main_info.fps if 1.0 <= main_info.fps <= 120.0 else 30.0
    sample_rate = config.audio_sample_rate

    clip_start = max(0.0, float(highlight.start))
    clip_duration = max(0.5, float(highlight.end) - clip_start)

    cmd: List[str] = [
        config.ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "warning",
        # Fast & accurate trim of main video
        "-ss",
        f"{clip_start:.3f}",
        "-t",
        f"{clip_duration:.3f}",
        "-i",
        str(main_video),
    ]

    next_idx = 1
    intro_idx: Optional[int] = None
    overlay_idx: Optional[int] = None

    if branding.intro_path is not None and branding.intro_path.exists():
        intro_idx = next_idx
        cmd.extend(["-i", str(branding.intro_path)])
        next_idx += 1

    if branding.overlay_path is not None and branding.overlay_path.exists():
        overlay_idx = next_idx
        cmd.extend(["-i", str(branding.overlay_path)])
        next_idx += 1

    filters: List[str] = []

    # 1. Normalize trimmed main video stream (+ optional 3D .cube LUT color grading BEFORE overlay)
    lut_chain = ""
    if branding.lut_path is not None and branding.lut_path.exists():
        escaped_lut = _escape_ffmpeg_filter_path(branding.lut_path)
        interp = branding.lut_interp if branding.lut_interp in {"tetrahedral", "trilinear", "nearest"} else "tetrahedral"
        lut_chain = f",lut3d=file='{escaped_lut}':interp={interp}"

    filters.append(
        f"[0:v]setpts=PTS-STARTPTS,"
        f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
        f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,"
        f"fps={target_fps},setsar=1{lut_chain},format=yuv420p[main_base]"
    )

    # 2. Apply Nano Banana overlay (transparent PNG or #00FF00 chromakey)
    dailies_filters = _build_dailies_drawtext_filters(
        branding,
        target_w=target_w,
        target_h=target_h,
        target_fps=target_fps,
        clip_start=clip_start,
    )
    post_ov_label = "[main_ov]" if dailies_filters else "[main_v]"

    if overlay_idx is not None:
        if branding.use_chromakey:
            filters.append(
                f"[{overlay_idx}:v]scale={target_w}:{target_h},format=rgba,"
                f"chromakey={branding.chromakey_color}:"
                f"{branding.chromakey_similarity:.2f}:{branding.chromakey_blend:.2f}[ov_ready]"
            )
        else:
            filters.append(
                f"[{overlay_idx}:v]scale={target_w}:{target_h},format=rgba[ov_ready]"
            )
        filters.append(
            f"[main_base][ov_ready]overlay=0:0:eof_action=repeat,format=yuv420p{post_ov_label}"
        )
    else:
        filters.append(f"[main_base]copy{post_ov_label}")

    # 2B. Apply Dailies Watermark & Timecode Burn-In on top of main video
    if dailies_filters:
        filters.append(f"[main_ov]{','.join(dailies_filters)},format=yuv420p[main_v]")

    # 3. Normalize main audio stream (or synthesize silence if main video is mute)
    if main_info.has_audio:
        filters.append(
            f"[0:a]asetpts=PTS-STARTPTS,"
            f"aformat=sample_fmts=fltp:sample_rates={sample_rate}:channel_layouts=stereo,"
            f"aresample=async=1[main_a]"
        )
    else:
        filters.append(
            f"anullsrc=r={sample_rate}:cl=stereo,atrim=0:{clip_duration:.3f},"
            f"asetpts=N/SR/TB[main_a]"
        )

    # 4. Prepend intro clip (if present) and concatenate cleanly
    if intro_idx is not None:
        filters.append(
            f"[{intro_idx}:v]setpts=PTS-STARTPTS,"
            f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
            f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,"
            f"fps={target_fps},setsar=1,format=yuv420p[intro_v]"
        )
        intro_has_audio = intro_info.has_audio if intro_info else False
        intro_dur = max(0.5, intro_info.duration) if (intro_info and intro_info.duration > 0) else 8.0

        if intro_has_audio:
            filters.append(
                f"[{intro_idx}:a]asetpts=PTS-STARTPTS,"
                f"aformat=sample_fmts=fltp:sample_rates={sample_rate}:channel_layouts=stereo,"
                f"aresample=async=1[intro_a]"
            )
        else:
            filters.append(
                f"anullsrc=r={sample_rate}:cl=stereo,atrim=0:{intro_dur:.3f},"
                f"asetpts=N/SR/TB[intro_a]"
            )

        filters.append("[intro_v][intro_a][main_v][main_a]concat=n=2:v=1:a=1[out_v][out_a]")
        video_map = "[out_v]"
        audio_map = "[out_a]"
    else:
        video_map = "[main_v]"
        audio_map = "[main_a]"

    filter_complex = ";".join(filters)

    cmd.extend(
        [
            "-filter_complex",
            filter_complex,
            "-map",
            video_map,
            "-map",
            audio_map,
        ]
    )

    # 5. Video encoder flags: GPU NVENC with CPU libx264 fallback
    if use_nvenc:
        cmd.extend(
            [
                "-c:v",
                "h264_nvenc",
                "-preset",
                config.nvenc_preset,
                "-rc",
                "vbr",
                "-cq",
                str(config.nvenc_cq),
                "-b:v",
                "0",
                "-pix_fmt",
                "yuv420p",
            ]
        )
    else:
        cmd.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                config.cpu_preset,
                "-crf",
                str(config.cpu_crf),
                "-pix_fmt",
                "yuv420p",
            ]
        )

    # 6. Audio & QuickTime `.mov` container settings
    cmd.extend(
        [
            "-c:a",
            "aac",
            "-b:a",
            config.audio_bitrate,
            "-ar",
            str(sample_rate),
            "-ac",
            "2",
            "-movflags",
            "+faststart",
            "-f",
            "mov",
            str(output_path),
        ]
    )
    return cmd


class VideoCompositor:
    """Renders final branded `.mov` clips using NVENC (with automatic CPU libx264 fallback)."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._nvenc_available = self._resolve_encoder_choice()
        self._intro_probe_cache: dict[Path, MediaInfo] = {}

    def _resolve_encoder_choice(self) -> bool:
        mode = self.config.video_encoder.lower()
        if mode == "cpu":
            logger.info("[Stage 4] Video encoder forced to CPU (libx264).")
            return False
        if mode == "nvenc":
            available = detect_nvenc_available(self.config.ffmpeg_bin)
            if not available:
                logger.warning(
                    "[Stage 4] VIDEO_ENCODER=nvenc requested, but NVENC probe failed. "
                    "Will fall back to CPU libx264 if NVENC encoding fails."
                )
            else:
                logger.info("[Stage 4] NVIDIA NVENC hardware encoder verified and active.")
            return available

        # Default: auto-probe
        available = detect_nvenc_available(self.config.ffmpeg_bin)
        if available:
            logger.info("[Stage 4] Hardware GPU acceleration detected -> using `h264_nvenc`.")
        else:
            logger.info("[Stage 4] NVIDIA NVENC unavailable -> using CPU fallback `libx264`.")
        return available

    @property
    def active_encoder_name(self) -> str:
        return "h264_nvenc" if self._nvenc_available else "libx264"

    def _get_intro_info(self, intro_path: Optional[Path]) -> Optional[MediaInfo]:
        if intro_path is None or not intro_path.exists():
            return None
        resolved = intro_path.resolve()
        if resolved not in self._intro_probe_cache:
            self._intro_probe_cache[resolved] = probe_media(
                resolved, ffprobe_bin=self.config.ffprobe_bin
            )
        return self._intro_probe_cache[resolved]

    def render_clip(
        self,
        *,
        clip_index: int,
        main_video: Path,
        main_info: MediaInfo,
        highlight: HighlightSegment,
        branding: BrandingPlan,
        session_output_dir: Path,
    ) -> RenderedClip:
        """Render a single branded `.mov` file into `./output/<session_id>/<nomor>_<judul>.mov`."""
        session_output_dir.mkdir(parents=True, exist_ok=True)
        slug = sanitize_filename(highlight.title, max_length=56)
        output_path = session_output_dir / f"{clip_index:02d}_{slug}.mov"

        intro_info = self._get_intro_info(branding.intro_path)
        use_nvenc = self._nvenc_available
        encoder_used = "h264_nvenc" if use_nvenc else "libx264"

        logger.info(
            "[Stage 4] Rendering clip #%02d -> %s (%.1fs..%.1fs | intro=%s | overlay=%s | encoder=%s)",
            clip_index,
            output_path.name,
            highlight.start,
            highlight.end,
            branding.intro_source,
            "chromakey" if (branding.overlay_path and branding.use_chromakey) else (
                "alpha" if branding.overlay_path else "none"
            ),
            encoder_used,
        )

        cmd = build_compositor_command(
            main_video=main_video,
            main_info=main_info,
            highlight=highlight,
            branding=branding,
            output_path=output_path,
            config=self.config,
            use_nvenc=use_nvenc,
            intro_info=intro_info,
        )

        try:
            run_subprocess(cmd, check=True)
        except FFmpegError as exc:
            if use_nvenc:
                logger.warning(
                    "[Stage 4] NVENC render failed for clip #%02d (%s). Retrying with CPU `libx264`...",
                    clip_index,
                    exc,
                )
                self._nvenc_available = False
                encoder_used = "libx264"
                fallback_cmd = build_compositor_command(
                    main_video=main_video,
                    main_info=main_info,
                    highlight=highlight,
                    branding=branding,
                    output_path=output_path,
                    config=self.config,
                    use_nvenc=False,
                    intro_info=intro_info,
                )
                run_subprocess(fallback_cmd, check=True)
            else:
                raise

        if not output_path.exists() or output_path.stat().st_size == 0:
            raise FFmpegError(f"Expected rendered `.mov` output is missing or empty: {output_path}")

        size_bytes = output_path.stat().st_size
        size_mb = size_bytes / (1024.0 * 1024.0)
        logger.info(
            "[Stage 4] Finished clip #%02d: %s (%.2f MB, encoder=%s)",
            clip_index,
            output_path.name,
            size_mb,
            encoder_used,
        )

        return RenderedClip(
            clip_index=clip_index,
            highlight=highlight,
            output_path=output_path,
            encoder_used=encoder_used,
            intro_source=branding.intro_source,
            file_size_bytes=size_bytes,
        )
