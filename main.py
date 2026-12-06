#!/usr/bin/env python3
"""Ongojisin Studio — Single Entry-Point (Desktop GUI + CLI Auto-Trigger USB Daemon).

One-command usage:
    python main.py                        # Open Desktop GUI Dashboard (with Auto USB Watcher)
    python main.py --cli                  # Run headless CLI USB watcher daemon
    python main.py --cli --scan-existing  # CLI mode + process connected USB drives
    python main.py --source "D:\\Raw"     # Run full end-to-end pipeline on a folder/file
    python main.py --check                # Verify FFmpeg, NVENC, Whisper, AI keys & assets
    python main.py --history              # View processed sessions from history.db
"""

from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
import platform
import sys
from typing import Optional

from src import __app_name__, __version__
from src.branding import (
    detect_overlay_needs_chromakey,
    resolve_default_intro,
    resolve_overlay_asset,
)
from src.config import AppConfig
from src.database import HistoryDB
from src.logger import get_logger, setup_logging
from src.pipeline import AutoClipPipeline
from src.usb_watcher import USBWatcher, list_connected_usb_drives
from src.utils import check_binary, detect_nvenc_available


def _has_module(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def _print_banner(config: AppConfig) -> None:
    banner = (
        f"\n{'=' * 68}\n"
        f"  {__app_name__} v{__version__} — Automated Video Production Pipeline\n"
        f"  Platform : {platform.system()} {platform.release()} (Python {platform.python_version()})\n"
        f"  AI Mode  : {config.ai_provider} | Whisper: {config.whisper_model} | Encoder: {config.video_encoder}\n"
        f"  Veo Intro: {'ENABLED (' + config.veo_model + ')' if config.enable_veo_intro else 'Local Asset Fallback'}\n"
        f"  Output   : {config.output_dir}\n"
        f"{'=' * 68}"
    )
    print(banner)


def _run_system_check(config: AppConfig) -> int:
    """Inspect all runtime dependencies and print a concise readiness checklist."""
    ffmpeg_path = check_binary(config.ffmpeg_bin)
    ffprobe_path = check_binary(config.ffprobe_bin)
    nvenc_ok = detect_nvenc_available(config.ffmpeg_bin) if ffmpeg_path else False
    overlay = resolve_overlay_asset(config)
    overlay_chroma = (
        detect_overlay_needs_chromakey(overlay, config.overlay_chromakey)
        if overlay
        else False
    )
    default_intro = resolve_default_intro(config)
    usb_drives = list_connected_usb_drives()

    checks = [
        ("FFmpeg binary", bool(ffmpeg_path), ffmpeg_path or "NOT FOUND — install FFmpeg"),
        ("FFprobe binary", bool(ffprobe_path), ffprobe_path or "NOT FOUND — install FFprobe"),
        ("NVIDIA NVENC GPU", nvenc_ok, "Available (h264_nvenc)" if nvenc_ok else "Unavailable (will use CPU libx264)"),
        ("faster-whisper", _has_module("faster_whisper"), "Installed" if _has_module("faster_whisper") else "Missing (audio-peak fallback)"),
        ("google-genai SDK", _has_module("google.genai"), "Installed" if _has_module("google.genai") else "Missing (pip install google-genai)"),
        ("GEMINI_API_KEY", bool(config.gemini_api_key), "Configured" if config.gemini_api_key else "Not set (optional for offline mode)"),
        ("OPENAI_API_KEY", bool(config.openai_api_key), "Configured" if config.openai_api_key else "Not set"),
        (
            "USB Watcher driver",
            _has_module("wmi") if platform.system() == "Windows" else _has_module("pyudev"),
            (
                "Windows WMI ready"
                if platform.system() == "Windows" and _has_module("wmi")
                else (
                    "Win32 native polling fallback ready"
                    if platform.system() == "Windows"
                    else (
                        "Linux pyudev ready"
                        if _has_module("pyudev")
                        else "/proc/mounts polling fallback ready"
                    )
                )
            ),
        ),
        (
            "Nano Banana overlay",
            overlay is not None,
            f"{overlay.name} ({'chromakey ' + config.overlay_chromakey_color if overlay_chroma else 'PNG alpha'})"
            if overlay
            else f"Not placed yet ({config.assets_dir / 'overlay.png'})",
        ),
        (
            "Default Veo intro",
            default_intro is not None,
            default_intro.name if default_intro else f"Not placed yet ({config.assets_dir / 'intro.mp4'})",
        ),
        (
            "Connected USB drives",
            len(usb_drives) > 0,
            ", ".join(f"{d.mount_path} [{d.label}]" for d in usb_drives) if usb_drives else "None detected",
        ),
    ]

    print("\nSystem Readiness Check:")
    print("-" * 68)
    for label, ok, detail in checks:
        icon = "[OK]  " if ok else "[WARN]"
        print(f"  {icon} {label:<22}: {detail}")
    print("-" * 68)
    return 0 if (ffmpeg_path and ffprobe_path) else 1


def _print_history(db: HistoryDB) -> int:
    sessions = db.list_sessions(limit=25)
    if not sessions:
        print("\nNo sessions recorded yet in history.db.")
        return 0

    print(f"\nRecent Ongojisin Studio Sessions ({len(sessions)}):")
    print("-" * 98)
    print(f"{'SESSION ID':<28} {'STATUS':<10} {'CLIPS':<6} {'AI PROVIDER':<22} {'ENCODER':<12} {'SOURCE'}")
    print("-" * 98)
    for s in sessions:
        print(
            f"{s.session_id:<28} {s.status:<10} {s.clip_count:<6} "
            f"{(s.ai_provider_used or '-'):<22} {(s.encoder_used or '-'):<12} {s.source_path}"
        )
    print("-" * 98)
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="Ongojisin-Studio",
        description="End-to-end automated video production pipeline (USB ingest -> AI highlights -> Veo/Overlay branding -> .mov).",
    )
    parser.add_argument(
        "--cli",
        action="store_true",
        help="Run in headless terminal (CLI) USB watcher mode instead of launching the Desktop GUI.",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="Explicitly launch the Desktop GUI Dashboard (default when no CLI command flags are given).",
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=None,
        help="Run pipeline immediately on a specific folder or video file instead of USB daemon mode.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force reprocessing even if the source/USB fingerprint already exists in history.db.",
    )
    parser.add_argument(
        "--scan-existing",
        action="store_true",
        help="In USB daemon mode, also scan and process removable USB drives already plugged in at startup.",
    )
    parser.add_argument(
        "--mode",
        choices=["auto", "gemini", "openai", "ollama", "offline"],
        default=None,
        help="Override AI_PROVIDER from .env (online Gemini/OpenAI, local Ollama, or offline audio peaks).",
    )
    parser.add_argument(
        "--encoder",
        choices=["auto", "nvenc", "cpu"],
        default=None,
        help="Override VIDEO_ENCODER from .env.",
    )
    veo_group = parser.add_mutually_exclusive_group()
    veo_group.add_argument(
        "--veo",
        action="store_true",
        help="Enable Google Veo 8-second promo intro generation (requires GEMINI_API_KEY).",
    )
    veo_group.add_argument(
        "--no-veo",
        action="store_true",
        help="Disable Google Veo generation and use local ./assets/intro.mp4.",
    )
    parser.add_argument(
        "--keep-staging",
        action="store_true",
        help="Keep ./staging/<session_id>/ after rendering (disables auto-cleanup for debugging).",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional path to a custom .env file.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Run system readiness diagnostics (FFmpeg, NVENC, Whisper, AI keys, assets) and exit.",
    )
    parser.add_argument(
        "--history",
        action="store_true",
        help="Display recent processing history from history.db and exit.",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    config = AppConfig.load(env_file=args.env_file)
    if args.mode:
        config.ai_provider = args.mode
    if args.encoder:
        config.video_encoder = args.encoder
    if args.veo:
        config.enable_veo_intro = True
    elif args.no_veo:
        config.enable_veo_intro = False
    if args.keep_staging:
        config.cleanup_staging = False
    if args.scan_existing:
        config.scan_existing_on_start = True

    setup_logging(config.logs_dir, level=config.log_level)
    logger = get_logger("main")
    db = HistoryDB(config.db_path)

    if args.check:
        _print_banner(config)
        return _run_system_check(config)

    if args.history:
        _print_banner(config)
        return _print_history(db)

    # Launch Desktop GUI Dashboard by default unless `--cli` or `--source` is specified
    if not args.cli and args.source is None:
        from src.gui import launch_gui

        return launch_gui(config=config)

    _print_banner(config)
    pipeline = AutoClipPipeline(config=config, db=db)

    # One-shot manual folder/file mode
    if args.source is not None:
        logger.info("Running one-shot pipeline for manual source: %s", args.source)
        try:
            summary = pipeline.process_source(
                source_path=args.source,
                device_serial="MANUAL_CLI",
                device_label=args.source.stem if args.source.is_file() else args.source.name,
                force=args.force,
            )
            if summary is None:
                logger.info("Nothing to process (already processed or no matching video files).")
                return 0
            print(
                f"\n[DONE] Rendered {len(summary.rendered_clips)} `.mov` clip(s) -> {summary.output_dir}"
            )
            for clip in summary.rendered_clips:
                print(f"  - {clip.output_path.name} ({clip.file_size_bytes / (1024 * 1024):.2f} MB)")
            return 0
        except Exception as exc:
            logger.error("Manual pipeline run failed: %s", exc)
            return 1

    # Default 1-Click Auto-Trigger USB Watcher Daemon Mode
    if not check_binary(config.ffmpeg_bin) or not check_binary(config.ffprobe_bin):
        logger.error(
            "FFmpeg / FFprobe not found on PATH. Install FFmpeg first, then re-run `python main.py`."
        )
        return 1

    watcher = USBWatcher(
        on_drive_detected=pipeline.handle_usb_device,
        poll_interval=config.usb_poll_interval,
        settle_seconds=config.usb_settle_seconds,
        scan_existing_on_start=config.scan_existing_on_start,
    )

    logger.info(
        "Ongojisin Studio is watching for USB flashdrives... Plug in a flashdrive to start automatically. (Press Ctrl+C to stop)"
    )
    watcher.start()
    watcher.wait_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
