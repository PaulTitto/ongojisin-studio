"""Local Studio API, Server-Sent Events (SSE), and Byte-Range Video Streaming Server.

Powers the CapCut-style Desktop Studio UI with zero extra Python web framework
dependencies (stdlib `http.server.ThreadingHTTPServer`).
"""

from __future__ import annotations

from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import logging
import mimetypes
import os
from pathlib import Path
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from src import __app_name__, __version__
from src.branding import (
    detect_overlay_needs_chromakey,
    resolve_default_intro,
    resolve_overlay_asset,
)
from src.config import AppConfig
from src.database import HistoryDB
from src.ingest_stitcher import discover_video_files
from src.logger import LOGGER_NAME, get_logger, setup_logging
from src.pipeline import AutoClipPipeline, PipelineEvent
from src.usb_watcher import USBDevice, USBWatcher, list_connected_usb_drives
from src.utils import (
    check_binary,
    detect_nvenc_available,
    get_file_creation_timestamp,
)

logger = get_logger(__name__)

UI_DIR = Path(__file__).resolve().parent / "ui"


def _has_module(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def _open_os_path(path: Path | str) -> None:
    target = Path(path)
    if not target.exists():
        raise FileNotFoundError(f"Path not found: {target}")
    if os.name == "nt":
        os.startfile(str(target))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])


def _pick_folder_native(title: str = "Pilih Folder Video Mentah") -> Optional[str]:
    """Open a native OS folder picker cleanly in an isolated Python subprocess."""
    code = (
        "import tkinter as tk; from tkinter import filedialog; "
        "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); "
        f"p = filedialog.askdirectory(title={title!r}); r.destroy(); print(p or '')"
    )
    try:
        res = subprocess.run(
            [sys.executable, "-c", code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            timeout=180,
        )
        chosen = (res.stdout or "").strip()
        return chosen or None
    except Exception as exc:
        logger.warning("Native folder dialog failed: %s", exc)
        return None


def _pick_file_native(title: str, filetypes: List[Tuple[str, str]]) -> Optional[str]:
    """Open a native OS file picker cleanly in an isolated Python subprocess."""
    code = (
        "import tkinter as tk; from tkinter import filedialog; "
        "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); "
        f"p = filedialog.askopenfilename(title={title!r}, filetypes={filetypes!r}); "
        "r.destroy(); print(p or '')"
    )
    try:
        res = subprocess.run(
            [sys.executable, "-c", code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            timeout=180,
        )
        chosen = (res.stdout or "").strip()
        return chosen or None
    except Exception as exc:
        logger.warning("Native file dialog failed: %s", exc)
        return None


def _serialize_video_file(path: Path, idx: int) -> Dict[str, Any]:
    try:
        stat = path.stat()
        size_bytes = int(stat.st_size)
        ctime = datetime.fromtimestamp(get_file_creation_timestamp(path)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except OSError:
        size_bytes = 0
        ctime = "-"
    return {
        "index": idx,
        "name": path.name,
        "path": str(path),
        "ext": path.suffix.lower(),
        "size_bytes": size_bytes,
        "size_mb": round(size_bytes / (1024 * 1024), 2),
        "created_at": ctime,
        "status": "ready",
    }


class _SSELogHandler(logging.Handler):
    """Broadcasts application logs into the StudioController SSE event bus."""

    def __init__(self, controller: "StudioController") -> None:
        super().__init__()
        self._controller = controller
        self.setFormatter(
            logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", datefmt="%H:%M:%S")
        )

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._controller.publish_log(record.levelname, self.format(record))
        except Exception:
            pass


class StudioController:
    """Thread-safe controller coordinating USBWatcher, AutoClipPipeline, and SSE clients."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.config.ensure_directories()
        setup_logging(self.config.logs_dir, level=self.config.log_level)
        self.db = HistoryDB(self.config.db_path)

        self._lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._subscribers: List["queue.Queue[Dict[str, Any]]"] = []
        self._watcher: Optional[USBWatcher] = None
        self._watcher_active = False
        self._auto_process = True
        self._is_processing = False

        # Snapshot of live studio UI state
        self._state: Dict[str, Any] = {
            "app_name": __app_name__,
            "version": __version__,
            "watcher_active": False,
            "auto_process": True,
            "is_processing": False,
            "progress": 0.0,
            "status_text": "Siap — Colokkan Flashdisk USB untuk memulai otomatis",
            "stages": {
                "1": "pending",
                "2": "pending",
                "3": "pending",
                "4": "pending",
            },
            "source": None,
            "raw_videos": [],
            "highlights": [],
            "rendered_clips": [],
            "session_id": "",
            "output_dir": str(self.config.output_dir),
            "ai_provider_used": "",
            "encoder_used": "",
            "logs": [],
        }

        self._pipeline = AutoClipPipeline(
            config=self.config,
            db=self.db,
            on_event=self._on_pipeline_event,
        )

        self._sse_log_handler = _SSELogHandler(self)
        logging.getLogger(LOGGER_NAME).addHandler(self._sse_log_handler)

    # ------------------------------------------------------------------
    # Lifecycle & USB Watcher
    # ------------------------------------------------------------------

    def start(self, *, enable_watcher: bool = True, scan_existing: bool = True) -> None:
        if enable_watcher:
            self.start_watcher()
        if scan_existing:
            threading.Thread(
                target=lambda: self.scan_connected_usb(auto_trigger=False),
                name="Ongojisin-InitialUSBScan",
                daemon=True,
            ).start()

    def stop(self) -> None:
        self.stop_watcher()
        logging.getLogger(LOGGER_NAME).removeHandler(self._sse_log_handler)
        # Wake up any connected SSE clients
        self._broadcast({"type": "shutdown"})

    def start_watcher(self) -> None:
        with self._lock:
            if self._watcher_active:
                return
            self._watcher = USBWatcher(
                on_drive_detected=self._on_usb_arrived,
                poll_interval=self.config.usb_poll_interval,
                settle_seconds=self.config.usb_settle_seconds,
                scan_existing_on_start=False,
            )
            self._watcher.start()
            self._watcher_active = True
            self._state["watcher_active"] = True
            self._state["status_text"] = "USB Watcher aktif — colokkan flashdisk untuk auto-detect video"
        self._broadcast({"type": "watcher_state", "watcher_active": True})

    def stop_watcher(self) -> None:
        with self._lock:
            if self._watcher:
                self._watcher.stop(timeout=2.0)
                self._watcher = None
            self._watcher_active = False
            self._state["watcher_active"] = False
            self._state["status_text"] = "USB Watcher dijeda"
        self._broadcast({"type": "watcher_state", "watcher_active": False})

    def set_auto_process(self, enabled: bool) -> None:
        with self._lock:
            self._auto_process = bool(enabled)
            self._state["auto_process"] = self._auto_process
        self._broadcast({"type": "auto_process", "auto_process": self._auto_process})

    # ------------------------------------------------------------------
    # SSE Pub/Sub
    # ------------------------------------------------------------------

    def subscribe(self) -> "queue.Queue[Dict[str, Any]]":
        q: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=200)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: "queue.Queue[Dict[str, Any]]") -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def _broadcast(self, payload: Dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(payload)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except queue.Empty:
                    pass

    def publish_log(self, level: str, message: str) -> None:
        entry = {"level": level, "message": message}
        with self._lock:
            logs = self._state["logs"]
            logs.append(entry)
            if len(logs) > 250:
                del logs[: len(logs) - 250]
        self._broadcast({"type": "log", "entry": entry})

    # ------------------------------------------------------------------
    # Source Discovery & Pipeline Triggering
    # ------------------------------------------------------------------

    def _set_detected_source(
        self,
        *,
        mount_path: Path,
        serial: str,
        label: str,
        videos: List[Path],
        auto_triggered: bool = False,
    ) -> Dict[str, Any]:
        serialized_videos = [_serialize_video_file(v, i) for i, v in enumerate(videos, start=1)]
        total_mb = round(sum(v["size_mb"] for v in serialized_videos), 2)
        source_obj = {
            "path": str(mount_path),
            "serial": serial,
            "label": label,
            "video_count": len(serialized_videos),
            "total_mb": total_mb,
            "auto_triggered": auto_triggered,
        }
        with self._lock:
            self._state["source"] = source_obj
            self._state["raw_videos"] = serialized_videos
            self._state["status_text"] = (
                f"Terdeteksi {len(serialized_videos)} video di {label} ({mount_path})"
            )
        self._broadcast(
            {
                "type": "usb_populated",
                "source": source_obj,
                "raw_videos": serialized_videos,
            }
        )
        return source_obj

    def _on_usb_arrived(self, device: USBDevice) -> None:
        logger.info("Flashdisk tercolok: %s (%s)", device.mount_path, device.label)
        try:
            videos = discover_video_files(
                device.mount_path,
                extensions=self.config.video_extensions,
                min_size_bytes=self.config.min_video_size_bytes,
            )
        except Exception as exc:
            logger.error("Gagal memindai USB %s: %s", device.mount_path, exc)
            return

        auto_run = self._auto_process and len(videos) > 0
        self._set_detected_source(
            mount_path=device.mount_path,
            serial=device.serial,
            label=device.label,
            videos=videos,
            auto_triggered=auto_run,
        )
        if auto_run:
            self._execute_pipeline(
                source_path=device.mount_path,
                device_serial=device.serial,
                device_label=device.label,
                force=False,
            )

    def scan_connected_usb(self, *, auto_trigger: bool = False) -> Dict[str, Any]:
        drives = list_connected_usb_drives()
        if not drives:
            return {"found": False, "drives": [], "message": "Tidak ada flashdisk USB yang tercolok."}

        selected = drives[0]
        selected_videos: List[Path] = []
        for drv in drives:
            try:
                vids = discover_video_files(
                    drv.mount_path,
                    extensions=self.config.video_extensions,
                    min_size_bytes=self.config.min_video_size_bytes,
                )
            except Exception:
                vids = []
            if vids:
                selected = drv
                selected_videos = vids
                break

        src = self._set_detected_source(
            mount_path=selected.mount_path,
            serial=selected.serial,
            label=selected.label,
            videos=selected_videos,
            auto_triggered=auto_trigger and bool(selected_videos),
        )
        if auto_trigger and selected_videos:
            self.trigger_source_async(force=False)
        return {"found": True, "source": src, "drives": [str(d.mount_path) for d in drives]}

    def load_manual_folder(self, folder_path: Path | str) -> Dict[str, Any]:
        p = Path(folder_path).resolve()
        videos = discover_video_files(
            p,
            extensions=self.config.video_extensions,
            min_size_bytes=self.config.min_video_size_bytes,
        )
        return self._set_detected_source(
            mount_path=p,
            serial="MANUAL_FOLDER",
            label=p.name or "FOLDER_LOKAL",
            videos=videos,
            auto_triggered=False,
        )

    def trigger_source_async(self, *, force: bool = False) -> Tuple[bool, str]:
        with self._lock:
            if self._is_processing:
                return False, "Pipeline sedang berjalan."
            source = self._state.get("source")
            if not source or not Path(source["path"]).exists():
                return False, "Belum ada flashdisk atau folder sumber yang terpilih."
            src_path = Path(source["path"])
            serial = str(source.get("serial", "LOCAL_SOURCE"))
            label = str(source.get("label", src_path.name))

        threading.Thread(
            target=self._execute_pipeline,
            kwargs={
                "source_path": src_path,
                "device_serial": serial,
                "device_label": label,
                "force": force,
            },
            name="Ongojisin-WebPipelineRun",
            daemon=True,
        ).start()
        return True, f"Memulai produksi untuk {label}..."

    def _execute_pipeline(
        self,
        *,
        source_path: Path,
        device_serial: str,
        device_label: str,
        force: bool,
    ) -> None:
        with self._run_lock:
            with self._lock:
                self._is_processing = True
                self._state["is_processing"] = True
            self._broadcast({"type": "processing_state", "is_processing": True})
            try:
                self._pipeline.process_source(
                    source_path=source_path,
                    device_serial=device_serial,
                    device_label=device_label,
                    force=force,
                )
            except Exception as exc:
                logger.error("Pipeline error: %s", exc)
            finally:
                with self._lock:
                    self._is_processing = False
                    self._state["is_processing"] = False
                self._broadcast({"type": "processing_state", "is_processing": False})

    def _on_pipeline_event(self, ev: PipelineEvent) -> None:
        with self._lock:
            if ev.message:
                self._state["status_text"] = ev.message
            if ev.progress >= 0:
                self._state["progress"] = round(float(ev.progress), 1)

            if ev.kind == "session_started":
                self._state["session_id"] = ev.data.get("session_id", "")
                self._state["output_dir"] = ev.data.get("output_dir", str(self.config.output_dir))
                self._state["stages"] = {"1": "running", "2": "pending", "3": "pending", "4": "pending"}
                self._state["highlights"] = []
                self._state["rendered_clips"] = []
                for rv in self._state["raw_videos"]:
                    rv["status"] = "processing"

            elif ev.kind == "source_skipped":
                self._state["stages"] = {"1": "skipped", "2": "pending", "3": "pending", "4": "pending"}
                for rv in self._state["raw_videos"]:
                    rv["status"] = "skipped"

            elif ev.kind == "stage_update":
                if 1 <= ev.stage <= 4:
                    self._state["stages"][str(ev.stage)] = ev.state or "running"

            elif ev.kind == "highlights_ready":
                self._state["stages"]["2"] = "done"
                self._state["ai_provider_used"] = ev.data.get("provider_used", "")
                self._state["highlights"] = ev.data.get("highlights", [])

            elif ev.kind == "clip_rendered":
                self._state["rendered_clips"].append(ev.data)
                self._state["encoder_used"] = ev.data.get("encoder_used", "")

            elif ev.kind == "session_completed":
                self._state["stages"] = {"1": "done", "2": "done", "3": "done", "4": "done"}
                self._state["progress"] = 100.0
                for rv in self._state["raw_videos"]:
                    rv["status"] = "done"

            elif ev.kind == "session_failed":
                if 1 <= ev.stage <= 4:
                    self._state["stages"][str(ev.stage)] = "error"
                for rv in self._state["raw_videos"]:
                    rv["status"] = "error"

        self._broadcast(
            {
                "type": "pipeline_event",
                "event": {
                    "kind": ev.kind,
                    "message": ev.message,
                    "stage": ev.stage,
                    "state": ev.state,
                    "progress": round(float(ev.progress), 1),
                    "data": ev.data,
                },
            }
        )

    # ------------------------------------------------------------------
    # State, Branding, Settings, History, Diagnostics & Path Security
    # ------------------------------------------------------------------

    def get_branding_info(self) -> Dict[str, Any]:
        overlay = resolve_overlay_asset(self.config)
        overlay_chroma = (
            detect_overlay_needs_chromakey(overlay, self.config.overlay_chromakey)
            if overlay
            else False
        )
        intro = resolve_default_intro(self.config)
        return {
            "overlay_path": str(overlay) if overlay else "",
            "overlay_name": overlay.name if overlay else "",
            "overlay_exists": bool(overlay and overlay.exists()),
            "overlay_chromakey_mode": self.config.overlay_chromakey,
            "overlay_chromakey_active": overlay_chroma,
            "overlay_chromakey_color": self.config.overlay_chromakey_color,
            "intro_path": str(intro) if intro else "",
            "intro_name": intro.name if intro else "",
            "intro_exists": bool(intro and intro.exists()),
            "intro_size_mb": round(intro.stat().st_size / (1024 * 1024), 2)
            if (intro and intro.exists())
            else 0.0,
            "enable_veo_intro": self.config.enable_veo_intro,
            "veo_model": self.config.veo_model,
            "veo_duration_seconds": self.config.veo_duration_seconds,
            "veo_per_clip": self.config.veo_per_clip,
        }

    def get_settings_dict(self) -> Dict[str, Any]:
        return {
            "ai_provider": self.config.ai_provider,
            "gemini_api_key": self.config.gemini_api_key,
            "gemini_model": self.config.gemini_model,
            "openai_api_key": self.config.openai_api_key,
            "openai_base_url": self.config.openai_base_url,
            "openai_model": self.config.openai_model,
            "ollama_base_url": self.config.ollama_base_url,
            "ollama_model": self.config.ollama_model,
            "whisper_model": self.config.whisper_model,
            "whisper_language": self.config.whisper_language,
            "video_encoder": self.config.video_encoder,
            "dedupe_mode": self.config.dedupe_mode,
            "cleanup_staging": self.config.cleanup_staging,
            "overlay_chromakey": self.config.overlay_chromakey,
            "overlay_chromakey_color": self.config.overlay_chromakey_color,
            "enable_veo_intro": self.config.enable_veo_intro,
            "veo_model": self.config.veo_model,
            "veo_per_clip": self.config.veo_per_clip,
            "min_highlights": self.config.min_highlights,
            "max_highlights": self.config.max_highlights,
        }

    def update_settings(self, data: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if "ai_provider" in data:
                self.config.ai_provider = str(data["ai_provider"]).strip().lower()
            if "gemini_api_key" in data:
                self.config.gemini_api_key = str(data["gemini_api_key"]).strip()
            if "gemini_model" in data and str(data["gemini_model"]).strip():
                self.config.gemini_model = str(data["gemini_model"]).strip()
            if "openai_api_key" in data:
                self.config.openai_api_key = str(data["openai_api_key"]).strip()
            if "openai_base_url" in data and str(data["openai_base_url"]).strip():
                self.config.openai_base_url = str(data["openai_base_url"]).strip()
            if "openai_model" in data and str(data["openai_model"]).strip():
                self.config.openai_model = str(data["openai_model"]).strip()
            if "ollama_base_url" in data and str(data["ollama_base_url"]).strip():
                self.config.ollama_base_url = str(data["ollama_base_url"]).strip().rstrip("/")
            if "ollama_model" in data and str(data["ollama_model"]).strip():
                self.config.ollama_model = str(data["ollama_model"]).strip()
            if "whisper_model" in data and str(data["whisper_model"]).strip():
                self.config.whisper_model = str(data["whisper_model"]).strip()
            if "whisper_language" in data:
                self.config.whisper_language = str(data["whisper_language"]).strip()
            if "video_encoder" in data:
                self.config.video_encoder = str(data["video_encoder"]).strip().lower()
            if "dedupe_mode" in data:
                self.config.dedupe_mode = str(data["dedupe_mode"]).strip().lower()
            if "cleanup_staging" in data:
                self.config.cleanup_staging = bool(data["cleanup_staging"])
            if "overlay_chromakey" in data:
                self.config.overlay_chromakey = str(data["overlay_chromakey"]).strip().lower()
            if "overlay_chromakey_color" in data and str(data["overlay_chromakey_color"]).strip():
                self.config.overlay_chromakey_color = str(data["overlay_chromakey_color"]).strip()
            if "enable_veo_intro" in data:
                self.config.enable_veo_intro = bool(data["enable_veo_intro"])
            if "veo_model" in data and str(data["veo_model"]).strip():
                self.config.veo_model = str(data["veo_model"]).strip()
            if "veo_per_clip" in data:
                self.config.veo_per_clip = bool(data["veo_per_clip"])

            saved_path = self.config.save_to_env_file()
        branding = self.get_branding_info()
        self._broadcast({"type": "branding_updated", "branding": branding})
        return {"saved_path": str(saved_path), "settings": self.get_settings_dict(), "branding": branding}

    def save_uploaded_asset(self, kind: str, filename: str, raw_bytes: bytes) -> Dict[str, Any]:
        self.config.assets_dir.mkdir(parents=True, exist_ok=True)
        suffix = Path(filename).suffix.lower()
        if kind == "overlay":
            dst = self.config.assets_dir / ("overlay.webp" if suffix == ".webp" else "overlay.png")
            dst.write_bytes(raw_bytes)
            self.config.overlay_image_path = dst
        elif kind == "intro":
            ext = suffix if suffix in {".mp4", ".mov"} else ".mp4"
            dst = self.config.assets_dir / f"intro{ext}"
            dst.write_bytes(raw_bytes)
            self.config.default_intro_path = dst
        else:
            raise ValueError(f"Unsupported asset kind: {kind}")

        self.config.save_to_env_file()
        branding = self.get_branding_info()
        self._broadcast({"type": "branding_updated", "branding": branding})
        return branding

    def install_local_asset(self, kind: str, source_file: Path) -> Dict[str, Any]:
        raw = source_file.read_bytes()
        return self.save_uploaded_asset(kind, source_file.name, raw)

    def get_history(self) -> List[Dict[str, Any]]:
        sessions = self.db.list_sessions(limit=50)
        result: List[Dict[str, Any]] = []
        for s in sessions:
            clips = self.db.get_session_clips(s.session_id)
            result.append(
                {
                    "session_id": s.session_id,
                    "device_label": s.device_label,
                    "device_serial": s.device_serial,
                    "source_path": s.source_path,
                    "status": s.status,
                    "video_count": s.video_count,
                    "clip_count": s.clip_count,
                    "ai_provider_used": s.ai_provider_used,
                    "encoder_used": s.encoder_used,
                    "created_at": s.created_at,
                    "completed_at": s.completed_at,
                    "output_dir": str(self.config.output_dir / s.session_id),
                    "clips": clips,
                }
            )
        return result

    def get_diagnostics(self) -> Dict[str, Any]:
        ffmpeg_p = check_binary(self.config.ffmpeg_bin)
        ffprobe_p = check_binary(self.config.ffprobe_bin)
        nvenc_ok = detect_nvenc_available(self.config.ffmpeg_bin) if ffmpeg_p else False
        overlay = resolve_overlay_asset(self.config)
        intro = resolve_default_intro(self.config)
        drives = list_connected_usb_drives()
        return {
            "items": [
                {
                    "name": "FFmpeg Binary",
                    "ok": bool(ffmpeg_p),
                    "detail": ffmpeg_p or "Belum terpasang — jalankan: winget install Gyan.FFmpeg",
                },
                {
                    "name": "FFprobe Binary",
                    "ok": bool(ffprobe_p),
                    "detail": ffprobe_p or "Belum terpasang",
                },
                {
                    "name": "NVIDIA NVENC GPU",
                    "ok": nvenc_ok,
                    "detail": "Aktif (h264_nvenc)" if nvenc_ok else "Fallback CPU libx264",
                },
                {
                    "name": "faster-whisper",
                    "ok": _has_module("faster_whisper"),
                    "detail": "Terpasang" if _has_module("faster_whisper") else "Fallback Audio Peak DSP",
                },
                {
                    "name": "google-genai SDK",
                    "ok": _has_module("google.genai"),
                    "detail": "Terpasang" if _has_module("google.genai") else "Belum terpasang",
                },
                {
                    "name": "GEMINI_API_KEY",
                    "ok": bool(self.config.gemini_api_key),
                    "detail": "Terkonfigurasi" if self.config.gemini_api_key else "Kosong (Mode Offline aktif)",
                },
                {
                    "name": "Overlay Nano Banana",
                    "ok": overlay is not None,
                    "detail": overlay.name if overlay else "Belum dipasang (assets/overlay.png)",
                },
                {
                    "name": "Intro Google Veo / Default",
                    "ok": intro is not None,
                    "detail": intro.name if intro else "Belum dipasang (assets/intro.mp4)",
                },
                {
                    "name": "Flashdisk Tercolok",
                    "ok": len(drives) > 0,
                    "detail": ", ".join(f"{d.mount_path} [{d.label}]" for d in drives)
                    if drives
                    else "Belum ada flashdisk tercolok",
                },
            ]
        }

    def get_full_state(self) -> Dict[str, Any]:
        with self._lock:
            snapshot = json.loads(json.dumps(self._state))
        snapshot["branding"] = self.get_branding_info()
        snapshot["settings"] = self.get_settings_dict()
        return snapshot

    def is_allowed_media_path(self, candidate: Path) -> bool:
        """Guard `/api/media` so only project assets, outputs, staging, or active USB videos can stream."""
        try:
            resolved = candidate.resolve()
        except OSError:
            return False
        if not resolved.exists() or not resolved.is_file():
            return False

        allowed_roots = [
            self.config.assets_dir.resolve(),
            self.config.output_dir.resolve(),
            self.config.staging_dir.resolve(),
        ]
        with self._lock:
            src = self._state.get("source")
            if src and src.get("path"):
                try:
                    allowed_roots.append(Path(src["path"]).resolve())
                except OSError:
                    pass

        for root in allowed_roots:
            if resolved == root:
                return True
            try:
                resolved.relative_to(root)
                return True
            except ValueError:
                continue
        return False


# ---------------------------------------------------------------------------
# HTTP Request Handler + Threaded Server Wrapper
# ---------------------------------------------------------------------------


def _build_handler_class(controller: StudioController):
    class StudioRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Suppress noisy per-request stderr logs
            return

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            body = self.rfile.read(length)
            return json.loads(body.decode("utf-8"))

        def _serve_static(self, rel_path: str) -> None:
            clean = rel_path.lstrip("/") or "index.html"
            target = (UI_DIR / clean).resolve()
            try:
                target.relative_to(UI_DIR.resolve())
            except ValueError:
                self._send_json({"error": "Forbidden"}, status=403)
                return
            if not target.exists() or not target.is_file():
                self._send_json({"error": "Not found"}, status=404)
                return

            ctype, _ = mimetypes.guess_type(str(target))
            if target.suffix == ".js":
                ctype = "application/javascript; charset=utf-8"
            elif target.suffix == ".css":
                ctype = "text/css; charset=utf-8"
            elif target.suffix == ".html":
                ctype = "text/html; charset=utf-8"
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _serve_media_stream(self, path_str: str) -> None:
            target = Path(path_str)
            if not controller.is_allowed_media_path(target):
                self._send_json({"error": "Media file not allowed or missing"}, status=404)
                return

            file_size = target.stat().st_size
            ctype, _ = mimetypes.guess_type(str(target))
            if target.suffix.lower() == ".mov":
                ctype = "video/mp4"  # Chromium plays H.264/AAC .mov smoothly when served as video/mp4
            elif target.suffix.lower() in {".mkv", ".mok"}:
                ctype = "video/x-matroska"
            ctype = ctype or "application/octet-stream"

            range_header = self.headers.get("Range")
            start = 0
            end = file_size - 1
            status = HTTPStatus.OK

            if range_header and range_header.startswith("bytes="):
                spec = range_header.replace("bytes=", "", 1).split(",")[0].strip()
                parts = spec.split("-", 1)
                if parts[0]:
                    start = max(0, int(parts[0]))
                if len(parts) > 1 and parts[1]:
                    end = min(file_size - 1, int(parts[1]))
                if start > end or start >= file_size:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = HTTPStatus.PARTIAL_CONTENT

            content_len = max(0, end - start + 1)
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(content_len))
            if status == HTTPStatus.PARTIAL_CONTENT:
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            try:
                with target.open("rb") as fh:
                    fh.seek(start)
                    remaining = content_len
                    while remaining > 0:
                        chunk = fh.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _serve_sse(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            q = controller.subscribe()
            try:
                init_msg = json.dumps({"type": "hello"}, ensure_ascii=False)
                self.wfile.write(f"data: {init_msg}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        event = q.get(timeout=15.0)
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        continue
                    encoded = json.dumps(event, ensure_ascii=False)
                    self.wfile.write(f"data: {encoded}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    if event.get("type") == "shutdown":
                        break
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                controller.unsubscribe(q)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                return self._serve_static("index.html")
            if path in {"/styles.css", "/app.js"}:
                return self._serve_static(path.lstrip("/"))
            if path == "/api/state":
                return self._send_json(controller.get_full_state())
            if path == "/api/events":
                return self._serve_sse()
            if path == "/api/history":
                return self._send_json({"sessions": controller.get_history()})
            if path == "/api/diagnostics":
                return self._send_json(controller.get_diagnostics())
            if path == "/api/media":
                media_path = unquote((qs.get("path") or [""])[0])
                return self._serve_media_stream(media_path)

            self._send_json({"error": f"Unknown route: {path}"}, status=404)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            try:
                if path == "/api/usb/scan":
                    body = self._read_json_body()
                    res = controller.scan_connected_usb(auto_trigger=bool(body.get("auto_trigger", False)))
                    return self._send_json(res)

                if path == "/api/usb/toggle":
                    if controller._watcher_active:
                        controller.stop_watcher()
                    else:
                        controller.start_watcher()
                    return self._send_json({"watcher_active": controller._watcher_active})

                if path == "/api/usb/autoprocess":
                    body = self._read_json_body()
                    controller.set_auto_process(bool(body.get("enabled", True)))
                    return self._send_json({"auto_process": controller._auto_process})

                if path == "/api/source/pick-folder":
                    chosen = _pick_folder_native()
                    if not chosen:
                        return self._send_json({"cancelled": True})
                    src = controller.load_manual_folder(chosen)
                    return self._send_json({"cancelled": False, "source": src})

                if path == "/api/source/load":
                    body = self._read_json_body()
                    folder = body.get("path", "")
                    if not folder or not Path(folder).exists():
                        return self._send_json({"error": "Folder tidak ditemukan"}, status=400)
                    src = controller.load_manual_folder(folder)
                    return self._send_json({"source": src})

                if path == "/api/source/run":
                    body = self._read_json_body()
                    ok, msg = controller.trigger_source_async(force=bool(body.get("force", False)))
                    return self._send_json({"started": ok, "message": msg}, status=200 if ok else 409)

                if path == "/api/settings":
                    body = self._read_json_body()
                    res = controller.update_settings(body)
                    return self._send_json(res)

                if path == "/api/assets/upload":
                    kind = (qs.get("kind") or ["overlay"])[0]
                    filename = unquote((qs.get("filename") or ["asset.bin"])[0])
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    if length <= 0 or length > 250 * 1024 * 1024:
                        return self._send_json({"error": "Ukuran file tidak valid (maks 250MB)"}, status=400)
                    raw_bytes = self.rfile.read(length)
                    branding = controller.save_uploaded_asset(kind, filename, raw_bytes)
                    return self._send_json({"ok": True, "branding": branding})

                if path == "/api/assets/pick":
                    body = self._read_json_body()
                    kind = str(body.get("kind", "overlay"))
                    if kind == "overlay":
                        chosen = _pick_file_native(
                            "Pilih Overlay Nano Banana (PNG / WebP)",
                            [("Image Overlay", "*.png *.webp"), ("All files", "*.*")],
                        )
                    else:
                        chosen = _pick_file_native(
                            "Pilih Klip Intro Default (.mp4 / .mov)",
                            [("Video Intro", "*.mp4 *.mov"), ("All files", "*.*")],
                        )
                    if not chosen:
                        return self._send_json({"cancelled": True})
                    branding = controller.install_local_asset(kind, Path(chosen))
                    return self._send_json({"cancelled": False, "branding": branding})

                if path == "/api/open-path":
                    body = self._read_json_body()
                    target = body.get("path") or str(controller.config.output_dir)
                    _open_os_path(target)
                    return self._send_json({"ok": True})

                self._send_json({"error": f"Unknown route: {path}"}, status=404)
            except Exception as exc:
                logger.exception("API error on %s: %s", path, exc)
                self._send_json({"error": str(exc)}, status=500)

    return StudioRequestHandler


class StudioServer:
    """Manages the local Studio HTTP/SSE server bound on localhost."""

    def __init__(self, config: AppConfig, host: str = "127.0.0.1", port: int = 0) -> None:
        self.config = config
        self.host = host
        self.controller = StudioController(config)
        handler_cls = _build_handler_class(self.controller)
        self._httpd = ThreadingHTTPServer((host, port), handler_cls)
        self._httpd.daemon_threads = True
        self.port = int(self._httpd.server_address[1])
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self, *, enable_watcher: bool = True, scan_existing: bool = True) -> str:
        self.controller.start(enable_watcher=enable_watcher, scan_existing=scan_existing)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.4},
            name="Ongojisin-StudioHTTP",
            daemon=True,
        )
        self._thread.start()
        logger.info("Ongojisin Studio Desktop UI server running at %s", self.url)
        return self.url

    def stop(self) -> None:
        self.controller.stop()
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
