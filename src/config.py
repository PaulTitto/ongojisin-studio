"""Centralized configuration loader for Ongojisin Studio.

Loads settings from environment variables and `.env`, validates paths and numeric
bounds, and ensures required project directories exist.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Tuple

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional graceful fallback

    def load_dotenv(*_args, **_kwargs) -> bool:
        return False


def _env_str(key: str, default: str = "") -> str:
    value = os.getenv(key)
    return default if value is None else value.strip()


def _env_bool(key: str, default: bool = False) -> bool:
    value = os.getenv(key)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "y"}


def _env_int(key: str, default: int) -> int:
    value = os.getenv(key)
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def _env_float(key: str, default: float) -> float:
    value = os.getenv(key)
    if value is None or not value.strip():
        return default
    try:
        return float(value.strip())
    except ValueError:
        return default


def _env_extensions(key: str, default: Tuple[str, ...]) -> Tuple[str, ...]:
    raw = os.getenv(key)
    if not raw or not raw.strip():
        return default
    exts = []
    for item in raw.split(","):
        cleaned = item.strip().lower()
        if not cleaned:
            continue
        if not cleaned.startswith("."):
            cleaned = f".{cleaned}"
        exts.append(cleaned)
    return tuple(exts) if exts else default


@dataclass
class AppConfig:
    """Runtime configuration for the entire Ongojisin Studio pipeline."""

    # Base paths
    base_dir: Path
    assets_dir: Path
    staging_dir: Path
    output_dir: Path
    logs_dir: Path
    db_path: Path

    # Stage 1: USB Watcher, DIT Offload Pro & Ingest
    video_extensions: Tuple[str, ...] = (".mkv", ".mok", ".mp4", ".mov", ".mxf", ".mts")
    usb_poll_interval: float = 2.5
    usb_settle_seconds: float = 3.0
    dedupe_mode: str = "content_and_serial"  # content_and_serial | serial_only
    scan_existing_on_start: bool = False
    min_video_size_bytes: int = 1024  # Skip 0-byte / stub files
    enable_dit_checksum: bool = True
    dit_checksum_algo: str = "sha256"  # sha256 | xxhash64
    dit_archive_dir: str = ""  # Optional dual-copy backup root (e.g. D:\Film_Archive)
    generate_dit_report: bool = True

    # Stage 2: Whisper Transcription
    whisper_model: str = "small"
    whisper_device: str = "auto"  # auto | cuda | cpu
    whisper_compute_type: str = "auto"  # auto | float16 | int8 | float32
    whisper_language: str = ""  # Empty = auto-detect (e.g. "id", "en")
    whisper_beam_size: int = 5
    whisper_vad_filter: bool = True

    # Stage 2: AI Director (Hybrid Online / Offline)
    ai_provider: str = "auto"  # auto | gemini | openai | ollama | offline
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4o-mini"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.1:8b"
    ai_timeout_seconds: int = 90
    min_highlights: int = 3
    max_highlights: int = 5
    min_clip_duration: float = 15.0
    max_clip_duration: float = 90.0
    target_clip_duration: float = 45.0
    promo_language: str = "id"

    # Stage 3: Auto-Branding (Nano Banana Overlay + Google Veo Intro)
    overlay_image_path: Path = field(default_factory=lambda: Path("assets/overlay.png"))
    overlay_chromakey: str = "auto"  # auto | true | false
    overlay_chromakey_color: str = "0x00FF00"
    overlay_chromakey_similarity: float = 0.28
    overlay_chromakey_blend: float = 0.08
    default_intro_path: Path = field(default_factory=lambda: Path("assets/intro.mp4"))
    enable_veo_intro: bool = False
    veo_model: str = "veo-3.0-generate-001"
    veo_duration_seconds: int = 8
    veo_aspect_ratio: str = "16:9"
    veo_poll_interval: int = 15
    veo_timeout_seconds: int = 420
    veo_per_clip: bool = False  # False = 1 intro per session (cost-efficient), True = per clip

    # Stage 3B: DIT Color LUT (.cube) & Dailies Security (Timecode + Watermark)
    luts_dir: Path = field(default_factory=lambda: Path("assets/luts"))
    enable_lut: bool = False
    lut_path: str = ""  # Path to active .cube 3D LUT file
    lut_interp: str = "tetrahedral"  # tetrahedral | trilinear
    enable_timecode_burnin: bool = False
    timecode_position: str = "bottom_center"  # bottom_center | top_right | bottom_right | top_left
    enable_watermark: bool = False
    watermark_text: str = "CONFIDENTIAL — ONGOJISIN STUDIO — CLIENT REVIEW"
    watermark_opacity: float = 0.28
    watermark_position: str = "center"  # center | top_right | bottom_left

    # Stage 4: FFmpeg Compositing & Render (.mov)
    ffmpeg_bin: str = "ffmpeg"
    ffprobe_bin: str = "ffprobe"
    video_encoder: str = "auto"  # auto | nvenc | cpu
    nvenc_preset: str = "p4"
    nvenc_cq: int = 20
    cpu_preset: str = "medium"
    cpu_crf: int = 19
    audio_bitrate: str = "192k"
    audio_sample_rate: int = 48000
    cleanup_staging: bool = True

    # Stage 5: Auto-Delivery & Production Notifications (Director / Client)
    cloud_sync_dir: str = ""  # Local Google Drive / OneDrive / NAS sync folder
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_send_report: bool = True
    webhook_url: str = ""  # Discord / Slack / n8n / Generic JSON Webhook
    whatsapp_fonnte_token: str = ""
    whatsapp_target: str = ""  # Phone number or WA group ID

    # Logging
    log_level: str = "INFO"

    def ensure_directories(self) -> None:
        """Create required runtime directories if they do not exist."""
        for directory in (
            self.assets_dir,
            self.luts_dir,
            self.staging_dir,
            self.output_dir,
            self.logs_dir,
            self.db_path.parent,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def resolve_path(self, path_value: Path | str) -> Path:
        """Resolve a path relative to `base_dir` unless already absolute."""
        p = Path(path_value)
        return p if p.is_absolute() else (self.base_dir / p).resolve()

    @classmethod
    def load(cls, base_dir: Path | str | None = None, env_file: Path | str | None = None) -> "AppConfig":
        """Load configuration from `.env` and environment variables."""
        root = Path(base_dir).resolve() if base_dir else Path(__file__).resolve().parent.parent
        dotenv_path = Path(env_file) if env_file else root / ".env"
        if dotenv_path.exists():
            load_dotenv(dotenv_path=dotenv_path, override=False)

        def _rel(key: str, default_subpath: str) -> Path:
            raw = _env_str(key, default_subpath)
            p = Path(raw)
            return p if p.is_absolute() else (root / p).resolve()

        min_hl = max(1, _env_int("MIN_HIGHLIGHTS", 3))
        max_hl = max(min_hl, _env_int("MAX_HIGHLIGHTS", 5))
        min_dur = max(3.0, _env_float("MIN_CLIP_DURATION", 15.0))
        max_dur = max(min_dur, _env_float("MAX_CLIP_DURATION", 90.0))
        target_dur = min(max(_env_float("TARGET_CLIP_DURATION", 45.0), min_dur), max_dur)

        # Accept either GEMINI_API_KEY or GOOGLE_API_KEY (standard in google-genai SDK)
        gemini_key = _env_str("GEMINI_API_KEY") or _env_str("GOOGLE_API_KEY")

        config = cls(
            base_dir=root,
            assets_dir=_rel("ASSETS_DIR", "assets"),
            staging_dir=_rel("STAGING_DIR", "staging"),
            output_dir=_rel("OUTPUT_DIR", "output"),
            logs_dir=_rel("LOGS_DIR", "logs"),
            db_path=_rel("DB_PATH", "history.db"),
            video_extensions=_env_extensions(
                "VIDEO_EXTENSIONS", (".mkv", ".mok", ".mp4", ".mov", ".mxf", ".mts")
            ),
            usb_poll_interval=max(0.5, _env_float("USB_POLL_INTERVAL", 2.5)),
            usb_settle_seconds=max(0.0, _env_float("USB_SETTLE_SECONDS", 3.0)),
            dedupe_mode=_env_str("DEDUPE_MODE", "content_and_serial").lower(),
            scan_existing_on_start=_env_bool("SCAN_EXISTING_ON_START", False),
            min_video_size_bytes=max(0, _env_int("MIN_VIDEO_SIZE_BYTES", 1024)),
            enable_dit_checksum=_env_bool("ENABLE_DIT_CHECKSUM", True),
            dit_checksum_algo=_env_str("DIT_CHECKSUM_ALGO", "sha256").lower(),
            dit_archive_dir=_env_str("DIT_ARCHIVE_DIR", ""),
            generate_dit_report=_env_bool("GENERATE_DIT_REPORT", True),
            whisper_model=_env_str("WHISPER_MODEL", "small"),
            whisper_device=_env_str("WHISPER_DEVICE", "auto").lower(),
            whisper_compute_type=_env_str("WHISPER_COMPUTE_TYPE", "auto").lower(),
            whisper_language=_env_str("WHISPER_LANGUAGE", ""),
            whisper_beam_size=max(1, _env_int("WHISPER_BEAM_SIZE", 5)),
            whisper_vad_filter=_env_bool("WHISPER_VAD_FILTER", True),
            ai_provider=_env_str("AI_PROVIDER", "auto").lower(),
            gemini_api_key=gemini_key,
            gemini_model=_env_str("GEMINI_MODEL", "gemini-2.5-flash"),
            openai_api_key=_env_str("OPENAI_API_KEY", ""),
            openai_base_url=_env_str("OPENAI_BASE_URL", "https://api.openai.com/v1"),
            openai_model=_env_str("OPENAI_MODEL", "gpt-4o-mini"),
            ollama_base_url=_env_str("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/"),
            ollama_model=_env_str("OLLAMA_MODEL", "llama3.1:8b"),
            ai_timeout_seconds=max(10, _env_int("AI_TIMEOUT_SECONDS", 90)),
            min_highlights=min_hl,
            max_highlights=max_hl,
            min_clip_duration=min_dur,
            max_clip_duration=max_dur,
            target_clip_duration=target_dur,
            promo_language=_env_str("PROMO_LANGUAGE", "id"),
            overlay_image_path=_rel("OVERLAY_IMAGE_PATH", "assets/overlay.png"),
            overlay_chromakey=_env_str("OVERLAY_CHROMAKEY", "auto").lower(),
            overlay_chromakey_color=_env_str("OVERLAY_CHROMAKEY_COLOR", "0x00FF00"),
            overlay_chromakey_similarity=_env_float("OVERLAY_CHROMAKEY_SIMILARITY", 0.28),
            overlay_chromakey_blend=_env_float("OVERLAY_CHROMAKEY_BLEND", 0.08),
            default_intro_path=_rel("DEFAULT_INTRO_PATH", "assets/intro.mp4"),
            enable_veo_intro=_env_bool("ENABLE_VEO_INTRO", False),
            veo_model=_env_str("VEO_MODEL", "veo-3.0-generate-001"),
            veo_duration_seconds=max(4, min(8, _env_int("VEO_DURATION_SECONDS", 8))),
            veo_aspect_ratio=_env_str("VEO_ASPECT_RATIO", "16:9"),
            veo_poll_interval=max(5, _env_int("VEO_POLL_INTERVAL", 15)),
            veo_timeout_seconds=max(60, _env_int("VEO_TIMEOUT_SECONDS", 420)),
            veo_per_clip=_env_bool("VEO_PER_CLIP", False),
            luts_dir=_rel("LUTS_DIR", "assets/luts"),
            enable_lut=_env_bool("ENABLE_LUT", False),
            lut_path=_env_str("LUT_PATH", ""),
            lut_interp=_env_str("LUT_INTERP", "tetrahedral").lower(),
            enable_timecode_burnin=_env_bool("ENABLE_TIMECODE_BURNIN", False),
            timecode_position=_env_str("TIMECODE_POSITION", "bottom_center").lower(),
            enable_watermark=_env_bool("ENABLE_WATERMARK", False),
            watermark_text=_env_str(
                "WATERMARK_TEXT", "CONFIDENTIAL — ONGOJISIN STUDIO — CLIENT REVIEW"
            ),
            watermark_opacity=min(1.0, max(0.05, _env_float("WATERMARK_OPACITY", 0.28))),
            watermark_position=_env_str("WATERMARK_POSITION", "center").lower(),
            ffmpeg_bin=_env_str("FFMPEG_BIN", "ffmpeg"),
            ffprobe_bin=_env_str("FFPROBE_BIN", "ffprobe"),
            video_encoder=_env_str("VIDEO_ENCODER", "auto").lower(),
            nvenc_preset=_env_str("NVENC_PRESET", "p4"),
            nvenc_cq=_env_int("NVENC_CQ", 20),
            cpu_preset=_env_str("CPU_PRESET", "medium"),
            cpu_crf=_env_int("CPU_CRF", 19),
            audio_bitrate=_env_str("AUDIO_BITRATE", "192k"),
            audio_sample_rate=_env_int("AUDIO_SAMPLE_RATE", 48000),
            cleanup_staging=_env_bool("CLEANUP_STAGING", True),
            cloud_sync_dir=_env_str("CLOUD_SYNC_DIR", ""),
            telegram_bot_token=_env_str("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat_id=_env_str("TELEGRAM_CHAT_ID", ""),
            telegram_send_report=_env_bool("TELEGRAM_SEND_REPORT", True),
            webhook_url=_env_str("WEBHOOK_URL", ""),
            whatsapp_fonnte_token=_env_str("WHATSAPP_FONNTE_TOKEN", ""),
            whatsapp_target=_env_str("WHATSAPP_TARGET", ""),
            log_level=_env_str("LOG_LEVEL", "INFO").upper(),
        )
        config.ensure_directories()
        return config

    def save_to_env_file(self, env_file: Path | str | None = None) -> Path:
        """Persist current runtime configuration cleanly into `.env` (preserving unknown keys)."""
        target = Path(env_file) if env_file else (self.base_dir / ".env")
        updates = {
            "VIDEO_EXTENSIONS": ",".join(self.video_extensions),
            "USB_POLL_INTERVAL": str(self.usb_poll_interval),
            "USB_SETTLE_SECONDS": str(self.usb_settle_seconds),
            "DEDUPE_MODE": self.dedupe_mode,
            "SCAN_EXISTING_ON_START": "true" if self.scan_existing_on_start else "false",
            "ENABLE_DIT_CHECKSUM": "true" if self.enable_dit_checksum else "false",
            "DIT_CHECKSUM_ALGO": self.dit_checksum_algo,
            "DIT_ARCHIVE_DIR": self.dit_archive_dir,
            "GENERATE_DIT_REPORT": "true" if self.generate_dit_report else "false",
            "WHISPER_MODEL": self.whisper_model,
            "WHISPER_DEVICE": self.whisper_device,
            "WHISPER_COMPUTE_TYPE": self.whisper_compute_type,
            "WHISPER_LANGUAGE": self.whisper_language,
            "AI_PROVIDER": self.ai_provider,
            "GEMINI_API_KEY": self.gemini_api_key,
            "GEMINI_MODEL": self.gemini_model,
            "OPENAI_API_KEY": self.openai_api_key,
            "OPENAI_BASE_URL": self.openai_base_url,
            "OPENAI_MODEL": self.openai_model,
            "OLLAMA_BASE_URL": self.ollama_base_url,
            "OLLAMA_MODEL": self.ollama_model,
            "MIN_HIGHLIGHTS": str(self.min_highlights),
            "MAX_HIGHLIGHTS": str(self.max_highlights),
            "MIN_CLIP_DURATION": str(int(self.min_clip_duration)),
            "MAX_CLIP_DURATION": str(int(self.max_clip_duration)),
            "TARGET_CLIP_DURATION": str(int(self.target_clip_duration)),
            "PROMO_LANGUAGE": self.promo_language,
            "OVERLAY_IMAGE_PATH": str(self.overlay_image_path),
            "OVERLAY_CHROMAKEY": self.overlay_chromakey,
            "OVERLAY_CHROMAKEY_COLOR": self.overlay_chromakey_color,
            "DEFAULT_INTRO_PATH": str(self.default_intro_path),
            "ENABLE_VEO_INTRO": "true" if self.enable_veo_intro else "false",
            "VEO_MODEL": self.veo_model,
            "VEO_DURATION_SECONDS": str(self.veo_duration_seconds),
            "VEO_PER_CLIP": "true" if self.veo_per_clip else "false",
            "ENABLE_LUT": "true" if self.enable_lut else "false",
            "LUT_PATH": self.lut_path,
            "LUT_INTERP": self.lut_interp,
            "ENABLE_TIMECODE_BURNIN": "true" if self.enable_timecode_burnin else "false",
            "TIMECODE_POSITION": self.timecode_position,
            "ENABLE_WATERMARK": "true" if self.enable_watermark else "false",
            "WATERMARK_TEXT": self.watermark_text,
            "WATERMARK_OPACITY": f"{self.watermark_opacity:.2f}",
            "WATERMARK_POSITION": self.watermark_position,
            "FFMPEG_BIN": self.ffmpeg_bin,
            "FFPROBE_BIN": self.ffprobe_bin,
            "VIDEO_ENCODER": self.video_encoder,
            "CLEANUP_STAGING": "true" if self.cleanup_staging else "false",
            "CLOUD_SYNC_DIR": self.cloud_sync_dir,
            "TELEGRAM_BOT_TOKEN": self.telegram_bot_token,
            "TELEGRAM_CHAT_ID": self.telegram_chat_id,
            "TELEGRAM_SEND_REPORT": "true" if self.telegram_send_report else "false",
            "WEBHOOK_URL": self.webhook_url,
            "WHATSAPP_FONNTE_TOKEN": self.whatsapp_fonnte_token,
            "WHATSAPP_TARGET": self.whatsapp_target,
            "LOG_LEVEL": self.log_level,
        }

        existing_lines: list[str] = []
        if target.exists():
            existing_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        elif (self.base_dir / ".env.example").exists():
            existing_lines = (self.base_dir / ".env.example").read_text(
                encoding="utf-8", errors="replace"
            ).splitlines()

        written_keys: set[str] = set()
        new_lines: list[str] = []
        for line in existing_lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                key = stripped.split("=", 1)[0].strip()
                if key in updates:
                    new_lines.append(f"{key}={updates[key]}")
                    written_keys.add(key)
                    continue
            new_lines.append(line)

        for key, value in updates.items():
            if key not in written_keys:
                new_lines.append(f"{key}={value}")

        target.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        return target
