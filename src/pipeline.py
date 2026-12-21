"""End-to-end Ongojisin Studio Pipeline Orchestrator.

Connects all 4 stages into one automated workflow:
  1. Auto-Ingest & Lossless Stitching (`ingest_stitcher.py`)
  2. AI Highlight Detection (`transcriber.py` + `ai_director.py`)
  3. Auto-Branding (`branding.py`: Nano Banana overlay + Google Veo / local intro)
  4. Final Compositing & `.mov` Render (`compositor.py`: NVENC / CPU libx264)
  5. Automatic cleanup of `./staging/<session_id>/` after all `.mov` outputs succeed.

Emits structured `PipelineEvent` notifications via optional `on_event` callback so
desktop GUI dashboards can display detected USB videos and live progress in real time.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import shutil
import time
from typing import Any, Callable, Dict, List, Optional

from src.ai_director import detect_highlights
from src.branding import BrandingManager
from src.compositor import RenderedClip, VideoCompositor
from src.config import AppConfig
from src.database import HistoryDB
from src.dit_offload import CameraCardProfile, generate_dit_offload_report
from src.ingest_stitcher import (
    compute_source_fingerprint,
    discover_video_files,
    ingest_and_stitch,
)
from src.logger import get_logger
from src.notifier import DeliveryReport, deliver_session_outputs
from src.transcriber import transcribe_video
from src.usb_watcher import USBDevice
from src.utils import build_session_id, check_binary

logger = get_logger(__name__)


@dataclass
class PipelineEvent:
    """Structured event pushed to GUI/CLI observers during pipeline execution."""

    kind: str  # source_scanned | source_skipped | session_started | stage_update | highlights_ready | clip_rendered | session_completed | session_failed
    message: str = ""
    stage: int = 0  # 0 = general, 1..4 = pipeline stage
    state: str = ""  # running | done | error | skipped
    progress: float = 0.0  # 0.0 .. 100.0
    data: Dict[str, Any] = field(default_factory=dict)


EventCallback = Callable[[PipelineEvent], None]


@dataclass
class PipelineSummary:
    """Summary returned after a completed Ongojisin Studio session."""

    session_id: str
    source_path: Path
    output_dir: Path
    raw_video_count: int
    rendered_clips: List[RenderedClip]
    ai_provider_used: str
    encoder_used: str
    staging_cleaned: bool
    elapsed_seconds: float
    camera_profile: Optional[CameraCardProfile] = None
    dit_verified_count: int = 0
    dit_report_path: Optional[Path] = None
    delivery_report: Optional[DeliveryReport] = None


class AutoClipPipeline:
    """Coordinates the full flashdrive-to-MOV production workflow."""

    def __init__(
        self,
        config: AppConfig,
        db: Optional[HistoryDB] = None,
        on_event: Optional[EventCallback] = None,
    ) -> None:
        self.config = config
        self.config.ensure_directories()
        self.db = db or HistoryDB(config.db_path)
        self.on_event = on_event

    def _emit(
        self,
        kind: str,
        message: str = "",
        *,
        stage: int = 0,
        state: str = "",
        progress: float = 0.0,
        data: Optional[Dict[str, Any]] = None,
    ) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(
                PipelineEvent(
                    kind=kind,
                    message=message,
                    stage=stage,
                    state=state,
                    progress=progress,
                    data=data or {},
                )
            )
        except Exception as exc:  # pragma: no cover - never let UI listener break render
            logger.debug("Pipeline event callback error: %s", exc)

    def _ensure_ffmpeg_ready(self) -> None:
        if not check_binary(self.config.ffmpeg_bin):
            raise RuntimeError(
                f"FFmpeg executable not found ({self.config.ffmpeg_bin!r}). "
                "Please install FFmpeg and add it to PATH, or set FFMPEG_BIN in .env."
            )
        if not check_binary(self.config.ffprobe_bin):
            raise RuntimeError(
                f"FFprobe executable not found ({self.config.ffprobe_bin!r}). "
                "Please install FFmpeg/FFprobe and add it to PATH, or set FFPROBE_BIN in .env."
            )

    def handle_usb_device(self, device: USBDevice) -> Optional[PipelineSummary]:
        """Callback invoked automatically by `USBWatcher` when a USB drive is inserted."""
        logger.info(
            "=== Auto-Trigger: USB drive mounted at %s (label=%r, serial=%s) ===",
            device.mount_path,
            device.label,
            device.serial,
        )
        try:
            return self.process_source(
                source_path=device.mount_path,
                device_serial=device.serial,
                device_label=device.label,
                force=False,
            )
        except Exception as exc:
            logger.exception(
                "Pipeline failed for USB drive %s (%s): %s",
                device.mount_path,
                device.serial,
                exc,
            )
            return None

    def process_source(
        self,
        source_path: Path | str,
        *,
        device_serial: str = "LOCAL_SOURCE",
        device_label: str = "",
        force: bool = False,
    ) -> Optional[PipelineSummary]:
        """Run the full 4-stage pipeline on a USB drive, folder, or single video file."""
        started_at = time.monotonic()
        src = Path(source_path).resolve()
        label = device_label or (src.stem if src.is_file() else (src.name or "USB"))

        # Discover chronologically ordered raw videos BEFORE FFmpeg check so the
        # dashboard can immediately show every video detected on the flashdrive!
        video_files = discover_video_files(
            src,
            extensions=self.config.video_extensions,
            min_size_bytes=self.config.min_video_size_bytes,
        )
        self._emit(
            "source_scanned",
            f"Terdeteksi {len(video_files)} video mentah di {label} ({src})",
            stage=1,
            state="running" if video_files else "skipped",
            progress=5.0 if video_files else 0.0,
            data={
                "source_path": str(src),
                "device_serial": device_serial,
                "device_label": label,
                "video_files": [str(v) for v in video_files],
            },
        )

        if not video_files:
            logger.info(
                "No supported raw videos (%s) found in %s. Skipping.",
                ", ".join(self.config.video_extensions),
                src,
            )
            return None

        fingerprint = compute_source_fingerprint(device_serial, src, video_files)

        if not force and self.db.is_processed(
            fingerprint,
            device_serial=device_serial,
            dedupe_mode=self.config.dedupe_mode,
        ):
            logger.info(
                "Source already processed in history.db (label=%r, serial=%s, mode=%s) — skipping. "
                "Use `--force` to reprocess manually.",
                label,
                device_serial,
                self.config.dedupe_mode,
            )
            self._emit(
                "source_skipped",
                f"Flashdisk '{label}' sudah pernah diproses di history.db (dilewati otomatis).",
                stage=1,
                state="skipped",
                progress=100.0,
                data={
                    "source_path": str(src),
                    "device_serial": device_serial,
                    "device_label": label,
                    "video_files": [str(v) for v in video_files],
                    "reason": "already_processed",
                },
            )
            return None

        try:
            self._ensure_ffmpeg_ready()
        except Exception as exc:
            self._emit("session_failed", str(exc), stage=1, state="error", progress=0.0)
            raise

        session_id = build_session_id(label)
        session_output_dir = self.config.output_dir / session_id
        session_staging_dir = self.config.staging_dir / session_id

        logger.info("=" * 72)
        logger.info("Starting Ongojisin Studio Session: %s", session_id)
        logger.info("Source      : %s (%d raw video file(s))", src, len(video_files))
        logger.info("Staging Dir : %s", session_staging_dir)
        logger.info("Output Dir  : %s", session_output_dir)
        logger.info("=" * 72)

        self.db.create_session(
            session_id=session_id,
            fingerprint=fingerprint,
            device_serial=device_serial,
            device_label=label,
            source_path=str(src),
            video_count=len(video_files),
        )

        self._emit(
            "session_started",
            f"Memulai sesi produksi: {session_id}",
            stage=1,
            state="running",
            progress=8.0,
            data={
                "session_id": session_id,
                "source_path": str(src),
                "device_serial": device_serial,
                "device_label": label,
                "output_dir": str(session_output_dir),
                "video_files": [str(v) for v in video_files],
            },
        )

        current_stage = 1
        try:
            # ------------------------------------------------------------------
            # Stage 1: DIT Offload Pro (Camera Detect + Checksum) & Lossless Stitching
            # ------------------------------------------------------------------
            self._emit(
                "stage_update",
                f"Stage 1 (DIT): Offload & verifikasi checksum {len(video_files)} video mentah...",
                stage=1,
                state="running",
                progress=12.0,
            )
            ingest_res = ingest_and_stitch(
                source_files=video_files,
                session_id=session_id,
                config=self.config,
                source_root=src,
            )

            # Persist DIT checksum records into SQLite history.db
            verified_count = sum(1 for r in ingest_res.offload_records if r.verified)
            cam_profile_label = (
                ingest_res.camera_profile.display_label
                if ingest_res.camera_profile
                else "Generic Media"
            )
            for rec in ingest_res.offload_records:
                self.db.record_dit_offload(
                    session_id=session_id,
                    source_file=rec.source_path,
                    dest_file=rec.dest_path,
                    archive_file=rec.archive_path or "",
                    camera_brand=rec.camera_brand,
                    camera_role=rec.camera_role,
                    file_size_bytes=rec.file_size_bytes,
                    source_checksum=rec.source_checksum,
                    dest_checksum=rec.dest_checksum,
                    checksum_algo=rec.checksum_algo,
                    verified=rec.verified,
                )
            self.db.update_session_progress(
                session_id,
                camera_profile=cam_profile_label,
                dit_verified_count=verified_count,
            )

            self._emit(
                "stage_update",
                f"Stage 1 selesai: {cam_profile_label} • {verified_count}/{len(ingest_res.offload_records)} checksum verified • {ingest_res.media_info.duration:.1f}s",
                stage=1,
                state="done",
                progress=28.0,
                data={
                    "stitched_video": str(ingest_res.stitched_video),
                    "camera_profile": ingest_res.camera_profile.to_dict() if ingest_res.camera_profile else None,
                    "dit_verified_count": verified_count,
                    "offload_records": [r.to_manifest_dict() for r in ingest_res.offload_records],
                },
            )

            # ------------------------------------------------------------------
            # Stage 2: Whisper Transcription + Hybrid AI Highlight Director
            # ------------------------------------------------------------------
            current_stage = 2
            self._emit(
                "stage_update",
                "Stage 2: Mengekstrak audio 16kHz & transkripsi lokal (faster-whisper)...",
                stage=2,
                state="running",
                progress=34.0,
            )
            transcript_res = transcribe_video(
                video_path=ingest_res.stitched_video,
                staging_dir=ingest_res.session_staging_dir,
                config=self.config,
                has_audio=ingest_res.media_info.has_audio,
            )

            self._emit(
                "stage_update",
                f"Stage 2: Mendeteksi 3-5 momen highlight terbaik ({self.config.ai_provider})...",
                stage=2,
                state="running",
                progress=50.0,
            )
            director_res = detect_highlights(
                transcript=transcript_res,
                video_duration=ingest_res.media_info.duration,
                staging_dir=ingest_res.session_staging_dir,
                config=self.config,
            )

            if not director_res.highlights:
                raise RuntimeError("AI Director returned 0 highlight segments.")

            self.db.update_session_progress(
                session_id,
                ai_provider_used=director_res.provider_used,
            )
            self._emit(
                "highlights_ready",
                f"Stage 2 selesai: {len(director_res.highlights)} highlight dipilih via {director_res.provider_used}",
                stage=2,
                state="done",
                progress=60.0,
                data={
                    "provider_used": director_res.provider_used,
                    "highlights": [h.to_dict() for h in director_res.highlights],
                },
            )

            # ------------------------------------------------------------------
            # Stage 3: Auto-Branding (Nano Banana Overlay + Google Veo / Local Intro)
            # ------------------------------------------------------------------
            current_stage = 3
            self._emit(
                "stage_update",
                "Stage 3: Menyiapkan overlay Nano Banana & intro Google Veo/lokal...",
                stage=3,
                state="running",
                progress=64.0,
            )
            branding_mgr = BrandingManager(
                config=self.config,
                session_staging_dir=ingest_res.session_staging_dir,
            )
            video_aspect_ratio = (
                "16:9"
                if ingest_res.media_info.width >= ingest_res.media_info.height
                else "9:16"
            )

            # Resolve branding for each highlight up front so Stage 3 status reflects Veo progress
            branding_plans = []
            for idx, highlight in enumerate(director_res.highlights, start=1):
                if self.config.enable_veo_intro:
                    self._emit(
                        "stage_update",
                        f"Stage 3: Menyiapkan intro Veo / aset untuk klip #{idx:02d}...",
                        stage=3,
                        state="running",
                        progress=64.0 + (8.0 * idx / max(1, len(director_res.highlights))),
                    )
                plan = branding_mgr.resolve_for_clip(
                    clip_index=idx,
                    clip_title=highlight.title,
                    promo_hook=highlight.promo_hook,
                    aspect_ratio=video_aspect_ratio,
                )
                branding_plans.append(plan)

            self._emit(
                "stage_update",
                "Stage 3 selesai: Aset branding (overlay & intro) siap untuk kompositing.",
                stage=3,
                state="done",
                progress=74.0,
            )

            # ------------------------------------------------------------------
            # Stage 4: Final Compositing & Render to `.mov`
            # ------------------------------------------------------------------
            current_stage = 4
            compositor = VideoCompositor(config=self.config)
            rendered_clips: List[RenderedClip] = []
            session_output_dir.mkdir(parents=True, exist_ok=True)
            total_clips = len(director_res.highlights)

            for idx, (highlight, branding_plan) in enumerate(
                zip(director_res.highlights, branding_plans), start=1
            ):
                base_prog = 75.0 + (22.0 * (idx - 1) / max(1, total_clips))
                self._emit(
                    "stage_update",
                    f"Stage 4: Merender klip #{idx:02d}/{total_clips:02d} '{highlight.title}' ({compositor.active_encoder_name})...",
                    stage=4,
                    state="running",
                    progress=base_prog,
                )
                clip = compositor.render_clip(
                    clip_index=idx,
                    main_video=ingest_res.stitched_video,
                    main_info=ingest_res.media_info,
                    highlight=highlight,
                    branding=branding_plan,
                    session_output_dir=session_output_dir,
                )
                rendered_clips.append(clip)
                self.db.record_clip(
                    session_id=session_id,
                    clip_index=clip.clip_index,
                    title=highlight.title,
                    start_sec=highlight.start,
                    end_sec=highlight.end,
                    promo_hook=highlight.promo_hook,
                    intro_source=clip.intro_source,
                    output_path=clip.output_path,
                    file_size_bytes=clip.file_size_bytes,
                )
                done_prog = 75.0 + (22.0 * idx / max(1, total_clips))
                self._emit(
                    "clip_rendered",
                    f"Klip #{idx:02d} selesai: {clip.output_path.name}",
                    stage=4,
                    state="running",
                    progress=done_prog,
                    data={
                        "session_id": session_id,
                        "clip_index": clip.clip_index,
                        "title": highlight.title,
                        "start": highlight.start,
                        "end": highlight.end,
                        "promo_hook": highlight.promo_hook,
                        "intro_source": clip.intro_source,
                        "encoder_used": clip.encoder_used,
                        "output_path": str(clip.output_path),
                        "file_size_bytes": clip.file_size_bytes,
                    },
                )

            # Verify every .mov output exists before deleting staging
            all_verified = (
                len(rendered_clips) == len(director_res.highlights)
                and all(
                    c.output_path.exists() and c.output_path.stat().st_size > 0
                    for c in rendered_clips
                )
            )
            if not all_verified:
                raise RuntimeError("One or more rendered `.mov` files failed verification.")

            encoder_used = (
                rendered_clips[-1].encoder_used
                if rendered_clips
                else compositor.active_encoder_name
            )
            elapsed = round(time.monotonic() - started_at, 2)

            rendered_clip_dicts = [
                {
                    "clip_index": c.clip_index,
                    "title": c.highlight.title,
                    "start": c.highlight.start,
                    "end": c.highlight.end,
                    "promo_hook": c.highlight.promo_hook,
                    "intro_source": c.intro_source,
                    "encoder_used": c.encoder_used,
                    "output_path": str(c.output_path),
                    "file_size_bytes": c.file_size_bytes,
                }
                for c in rendered_clips
            ]

            # Generate DIT Offload Report HTML + JSON manifest inside output folder
            dit_report_path: Optional[Path] = None
            active_lut_name = branding_mgr.lut_path.name if branding_mgr.lut_path else ""
            if self.config.generate_dit_report and ingest_res.camera_profile is not None:
                dit_report_path, _manifest_path = generate_dit_offload_report(
                    session_id=session_id,
                    device_label=label,
                    device_serial=device_serial,
                    source_path=src,
                    output_dir=session_output_dir,
                    camera_profile=ingest_res.camera_profile,
                    offload_records=ingest_res.offload_records,
                    rendered_clips=rendered_clip_dicts,
                    lut_name=active_lut_name,
                    timecode_enabled=self.config.enable_timecode_burnin,
                    watermark_text=self.config.watermark_text if self.config.enable_watermark else "",
                )
                self.db.update_session_progress(
                    session_id,
                    dit_report_path=str(dit_report_path),
                )
                self._emit(
                    "dit_report_ready",
                    f"Laporan DIT Offload siap: {dit_report_path.name}",
                    stage=4,
                    state="running",
                    progress=96.0,
                    data={"dit_report_path": str(dit_report_path)},
                )

            # Stage 5: Automated Delivery & Notifications (Cloud/NAS Sync, Telegram, Webhook, WhatsApp)
            delivery_report = deliver_session_outputs(
                config=self.config,
                session_id=session_id,
                device_label=label,
                camera_profile_label=cam_profile_label,
                raw_count=len(ingest_res.offload_records),
                verified_count=verified_count,
                clips=rendered_clip_dicts,
                output_dir=session_output_dir,
                dit_report_path=dit_report_path,
                lut_name=active_lut_name,
                elapsed_seconds=elapsed,
            )
            if delivery_report.channels:
                ok_channels = [c.channel for c in delivery_report.channels if c.ok]
                self._emit(
                    "delivery_completed",
                    f"Notifikasi / Sync dikirim ({', '.join(ok_channels) if ok_channels else 'cek log'})",
                    stage=4,
                    state="running",
                    progress=98.0,
                    data=delivery_report.to_dict(),
                )

            # Persist session report in ./logs/ before removing staging
            self._write_session_report(
                session_id=session_id,
                source_path=src,
                output_dir=session_output_dir,
                ai_provider=director_res.provider_used,
                encoder_used=encoder_used,
                rendered_clips=rendered_clips,
                elapsed_seconds=elapsed,
                dit_report_path=dit_report_path,
                delivery_report=delivery_report,
            )

            # Auto-cleanup ./staging/<session_id>/
            staging_cleaned = False
            if self.config.cleanup_staging and ingest_res.session_staging_dir.exists():
                try:
                    shutil.rmtree(ingest_res.session_staging_dir)
                    staging_cleaned = True
                    logger.info(
                        "[Cleanup] Automatically removed staging folder: %s",
                        ingest_res.session_staging_dir,
                    )
                except OSError as cleanup_err:
                    logger.warning(
                        "[Cleanup] Could not completely remove staging folder %s: %s",
                        ingest_res.session_staging_dir,
                        cleanup_err,
                    )

            self.db.complete_session(
                session_id=session_id,
                clip_count=len(rendered_clips),
                ai_provider_used=director_res.provider_used,
                encoder_used=encoder_used,
            )

            logger.info("=" * 72)
            logger.info(
                "Session %s COMPLETED in %.1fs -> %d `.mov` file(s) ready in %s",
                session_id,
                elapsed,
                len(rendered_clips),
                session_output_dir,
            )
            logger.info("=" * 72)

            summary = PipelineSummary(
                session_id=session_id,
                source_path=src,
                output_dir=session_output_dir,
                raw_video_count=len(video_files),
                rendered_clips=rendered_clips,
                ai_provider_used=director_res.provider_used,
                encoder_used=encoder_used,
                staging_cleaned=staging_cleaned,
                elapsed_seconds=elapsed,
                camera_profile=ingest_res.camera_profile,
                dit_verified_count=verified_count,
                dit_report_path=dit_report_path,
                delivery_report=delivery_report,
            )

            self._emit(
                "session_completed",
                f"Selesai dalam {elapsed:.1f}s — {len(rendered_clips)} file `.mov` siap di {session_output_dir}",
                stage=4,
                state="done",
                progress=100.0,
                data={
                    "session_id": session_id,
                    "output_dir": str(session_output_dir),
                    "clip_count": len(rendered_clips),
                    "ai_provider_used": director_res.provider_used,
                    "encoder_used": encoder_used,
                    "staging_cleaned": staging_cleaned,
                    "elapsed_seconds": elapsed,
                    "dit_verified_count": verified_count,
                    "dit_report_path": str(dit_report_path) if dit_report_path else "",
                    "delivery": delivery_report.to_dict(),
                },
            )
            return summary
        except Exception as exc:
            self.db.fail_session(session_id, str(exc))
            logger.error(
                "Session %s FAILED: %s (staging preserved at %s for debugging)",
                session_id,
                exc,
                session_staging_dir,
            )
            self._emit(
                "session_failed",
                f"Sesi gagal di Tahap {current_stage}: {exc}",
                stage=current_stage,
                state="error",
                progress=0.0,
                data={"session_id": session_id, "error": str(exc)},
            )
            raise

    def _write_session_report(
        self,
        *,
        session_id: str,
        source_path: Path,
        output_dir: Path,
        ai_provider: str,
        encoder_used: str,
        rendered_clips: List[RenderedClip],
        elapsed_seconds: float,
        dit_report_path: Optional[Path] = None,
        delivery_report: Optional[DeliveryReport] = None,
    ) -> None:
        report_path = self.config.logs_dir / f"{session_id}_summary.json"
        payload = {
            "session_id": session_id,
            "source_path": str(source_path),
            "output_dir": str(output_dir),
            "ai_provider_used": ai_provider,
            "encoder_used": encoder_used,
            "elapsed_seconds": elapsed_seconds,
            "dit_report_path": str(dit_report_path) if dit_report_path else "",
            "delivery": delivery_report.to_dict() if delivery_report else {},
            "clips": [
                {
                    "clip_index": c.clip_index,
                    "title": c.highlight.title,
                    "start": c.highlight.start,
                    "end": c.highlight.end,
                    "promo_hook": c.highlight.promo_hook,
                    "intro_source": c.intro_source,
                    "encoder_used": c.encoder_used,
                    "output_path": str(c.output_path),
                    "file_size_bytes": c.file_size_bytes,
                }
                for c in rendered_clips
            ],
        }
        report_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
