"""Comprehensive unit and end-to-end integration tests for Ongojisin Studio."""

from __future__ import annotations

import array
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

from src.ai_director import (
    DirectorResult,
    HighlightSegment,
    _extract_json_payload,
    _validate_and_normalize_highlights,
    detect_highlights,
    detect_highlights_audio_peaks,
)
from src.branding import (
    BrandingManager,
    BrandingPlan,
    detect_overlay_needs_chromakey,
    generate_veo_intro,
)
from src.compositor import VideoCompositor, build_compositor_command
from src.config import AppConfig
from src.database import HistoryDB
from src.ingest_stitcher import compute_source_fingerprint, discover_video_files
from src.pipeline import AutoClipPipeline
from src.transcriber import TranscriptResult, TranscriptSegment
from src.utils import MediaInfo, escape_ffmpeg_concat_path, parse_timestamp, sanitize_filename


def _write_synthetic_wav_with_peaks(
    wav_path: Path,
    duration_sec: int = 120,
    peak_seconds: tuple[int, ...] = (18, 55, 96),
) -> None:
    """Create a 16kHz mono 16-bit PCM WAV with loud energy bursts at `peak_seconds`."""
    sr = 16000
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        for sec in range(duration_sec):
            is_peak = any(abs(sec - p) <= 2 for p in peak_seconds)
            amp = 24000 if is_peak else 400
            samples = array.array(
                "h",
                (int(amp * math.sin(2.0 * math.pi * 440.0 * i / sr)) for i in range(sr)),
            )
            wf.writeframes(samples.tobytes())


class TestCoreUtilitiesAndDB(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="autoclip_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_sanitize_and_timestamps(self) -> None:
        self.assertEqual(sanitize_filename('Momen: Paling "Seru" #1!'), "Momen_Paling_Seru_1")
        self.assertEqual(sanitize_filename("   ???   "), "Highlight_Clip")
        self.assertAlmostEqual(parse_timestamp("01:02:03.5"), 3723.5)
        self.assertAlmostEqual(parse_timestamp("02:15"), 135.0)
        self.assertAlmostEqual(parse_timestamp(42.25), 42.25)

    def test_escape_ffmpeg_concat_path(self) -> None:
        sample = self.tmp / "clip's_01.mp4"
        sample.write_bytes(b"0" * 2048)
        escaped = escape_ffmpeg_concat_path(sample)
        self.assertIn(r"'\''", escaped)
        self.assertNotIn("\\", escaped.replace(r"'\''", ""))

    def test_history_db_deduplication_modes(self) -> None:
        db = HistoryDB(self.tmp / "history.db")
        self.assertFalse(db.is_processed("fp_1", "SER123", "content_and_serial"))

        db.create_session("sess_001", "fp_1", "SER123", "CAM_USB", "/mnt/usb", video_count=3)
        self.assertTrue(db.is_processed("fp_1", "SER123", "content_and_serial"))
        self.assertFalse(db.is_processed("fp_2", "SER123", "content_and_serial"))
        self.assertTrue(db.is_processed("fp_2", "SER123", "serial_only"))

        db.record_clip(
            session_id="sess_001",
            clip_index=1,
            title="Judul Test",
            start_sec=10.0,
            end_sec=40.0,
            promo_hook="Hook promo!",
            intro_source="default_asset",
            output_path=self.tmp / "01_Judul_Test.mov",
            file_size_bytes=123456,
        )
        db.complete_session("sess_001", clip_count=1, ai_provider_used="gemini:gemini-2.5-flash", encoder_used="h264_nvenc")

        sessions = db.list_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0].status, "completed")
        self.assertEqual(sessions[0].clip_count, 1)
        self.assertEqual(len(db.get_session_clips("sess_001")), 1)


class TestIngestDiscovery(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="autoclip_ingest_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_discovers_all_supported_extensions_in_chronological_order(self) -> None:
        usb_dir = self.tmp / "usb_drive"
        (usb_dir / "DCIM").mkdir(parents=True)
        (usb_dir / "System Volume Information").mkdir(parents=True)

        # Should be ignored
        (usb_dir / "System Volume Information" / "ignored.mp4").write_bytes(b"x" * 2048)
        (usb_dir / "DCIM" / "._appledouble.mov").write_bytes(b"x" * 2048)
        (usb_dir / "DCIM" / "notes.txt").write_bytes(b"x" * 2048)
        (usb_dir / "DCIM" / "tiny.mp4").write_bytes(b"x" * 10)  # below min size

        # Valid files across all 4 required extensions (.mkv, .mok, .mp4, .mov)
        created = []
        for idx, name in enumerate(["part1.mkv", "part2.mok", "part3.MP4", "part4.mov"]):
            f = usb_dir / "DCIM" / name
            f.write_bytes(b"V" * 4096)
            ts = 1700000000 + idx * 60
            os.utime(f, (ts, ts))
            created.append(f)
            time.sleep(0.02)

        discovered = discover_video_files(
            usb_dir,
            extensions=(".mkv", ".mok", ".mp4", ".mov"),
            min_size_bytes=1024,
        )
        self.assertEqual([p.name for p in discovered], ["part1.mkv", "part2.mok", "part3.MP4", "part4.mov"])

        fp1 = compute_source_fingerprint("USB001", usb_dir, discovered)
        fp2 = compute_source_fingerprint("USB001", usb_dir, discovered)
        self.assertEqual(fp1, fp2)


class TestAIDirector(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="autoclip_ai_"))
        self.config = AppConfig.load(base_dir=self.tmp)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_extract_json_payload_with_code_fences(self) -> None:
        raw = 'Here is the plan:\n```json\n{"segments": [{"title": "Opening", "start": 5, "end": 30, "promo_hook": "Must watch!"}]}\n```'
        parsed = _extract_json_payload(raw)
        self.assertEqual(len(parsed["segments"]), 1)
        self.assertEqual(parsed["segments"][0]["title"], "Opening")

    def test_validate_and_normalize_resolves_overlaps_and_bounds(self) -> None:
        raw = [
            HighlightSegment("Clip A", -5.0, 25.0, "Hook A"),
            HighlightSegment("Clip B Overlap", 20.0, 55.0, "Hook B"),
            HighlightSegment("Clip C", 70.0, 120.0, "Hook C"),
            HighlightSegment("Clip D OutOfRange", 180.0, 240.0, "Hook D"),
        ]
        normalized = _validate_and_normalize_highlights(raw, video_duration=150.0, config=self.config)
        self.assertGreaterEqual(len(normalized), 3)
        for seg in normalized:
            self.assertGreaterEqual(seg.start, 0.0)
            self.assertLessEqual(seg.end, 150.0)
            self.assertGreater(seg.end, seg.start)
        for prev, curr in zip(normalized, normalized[1:]):
            self.assertGreaterEqual(curr.start, prev.end)

    def test_offline_audio_peak_detection_finds_peaks(self) -> None:
        wav_path = self.tmp / "audio_16k.wav"
        _write_synthetic_wav_with_peaks(wav_path, duration_sec=140, peak_seconds=(20, 65, 110))

        transcript = TranscriptResult(
            wav_path=wav_path,
            language="id",
            segments=[
                TranscriptSegment(15.0, 28.0, "Ini momen pembukaan yang sangat mengejutkan semua penonton!"),
                TranscriptSegment(60.0, 72.0, "Rahasia produksi video otomatis akhirnya terungkap di sini."),
                TranscriptSegment(105.0, 118.0, "Penutupan paling epik dengan hasil render super cepat!"),
            ],
        )
        self.config.ai_provider = "offline"
        result = detect_highlights(transcript, video_duration=140.0, staging_dir=self.tmp, config=self.config)

        self.assertEqual(result.provider_used, "offline:audio_peak")
        self.assertGreaterEqual(len(result.highlights), 3)
        self.assertLessEqual(len(result.highlights), 5)
        self.assertTrue((self.tmp / "highlights.json").exists())

        # Verify detected windows cover the synthetic peaks
        for peak in (20, 65, 110):
            covered = any(h.start <= peak <= h.end for h in result.highlights)
            self.assertTrue(covered, f"Expected audio peak at {peak}s to be covered by {result.highlights}")


class TestBrandingAndCompositor(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="autoclip_brand_"))
        self.config = AppConfig.load(base_dir=self.tmp)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_veo_fallback_when_offline_or_no_key(self) -> None:
        self.config.enable_veo_intro = True
        self.config.gemini_api_key = ""
        res = generate_veo_intro("Promo super seru!", self.tmp / "veo.mp4", self.config)
        self.assertIsNone(res)

        default_intro = self.config.assets_dir / "intro.mp4"
        default_intro.write_bytes(b"FAKE_MP4_INTRO" * 100)
        mgr = BrandingManager(self.config, self.tmp / "staging_sess")
        plan = mgr.resolve_for_clip(1, "Clip 1", "Hook 1")
        self.assertEqual(plan.intro_source, "default_asset")
        self.assertEqual(plan.intro_path, default_intro)

    def test_chromakey_explicit_modes(self) -> None:
        ov = self.config.assets_dir / "overlay.png"
        ov.write_bytes(b"PNG_STUB")
        self.assertTrue(detect_overlay_needs_chromakey(ov, "true"))
        self.assertFalse(detect_overlay_needs_chromakey(ov, "false"))

    def test_build_compositor_command_chromakey_intro_nvenc_and_cpu(self) -> None:
        main_vid = self.tmp / "stitched.mkv"
        intro_vid = self.config.assets_dir / "intro.mp4"
        overlay_png = self.config.assets_dir / "overlay.png"
        out_mov = self.tmp / "01_Test_Clip.mov"
        for p in (main_vid, intro_vid, overlay_png):
            p.write_bytes(b"DATA" * 100)

        main_info = MediaInfo(main_vid, 180.0, 1920, 1080, 30.0, True, True)
        intro_info = MediaInfo(intro_vid, 8.0, 1280, 720, 24.0, True, False)  # Mute Veo intro!
        hl = HighlightSegment("Test Clip", 12.5, 52.5, "Watch now!")
        branding = BrandingPlan(
            intro_path=intro_vid,
            intro_source="default_asset",
            overlay_path=overlay_png,
            use_chromakey=True,
            chromakey_color="0x00FF00",
            chromakey_similarity=0.28,
            chromakey_blend=0.08,
        )

        nvenc_cmd = build_compositor_command(
            main_video=main_vid,
            main_info=main_info,
            highlight=hl,
            branding=branding,
            output_path=out_mov,
            config=self.config,
            use_nvenc=True,
            intro_info=intro_info,
        )
        joined = " ".join(nvenc_cmd)
        self.assertIn("h264_nvenc", joined)
        self.assertIn("chromakey=0x00FF00:0.28:0.08", joined)
        self.assertIn("anullsrc=r=48000:cl=stereo", joined)  # Auto silent audio for mute intro
        self.assertIn("concat=n=2:v=1:a=1[out_v][out_a]", joined)
        self.assertIn("-f mov", joined)

        cpu_cmd = build_compositor_command(
            main_video=main_vid,
            main_info=main_info,
            highlight=hl,
            branding=branding,
            output_path=out_mov,
            config=self.config,
            use_nvenc=False,
            intro_info=intro_info,
        )
        self.assertIn("libx264", " ".join(cpu_cmd))

    def test_veo_intro_generation_mocked_sdk(self) -> None:
        import sys
        import types as pytypes

        self.config.enable_veo_intro = True
        self.config.gemini_api_key = "test-api-key"
        self.config.veo_poll_interval = 1

        class FakeVideo:
            def save(self, dst: str) -> None:
                Path(dst).write_bytes(b"FAKE_VEO_8S_VIDEO" * 64)

        fake_video = FakeVideo()
        poll_count = {"n": 0}

        class FakeOp:
            def __init__(self, done: bool) -> None:
                self.done = done
                self.error = None
                self.response = SimpleNamespace(
                    generated_videos=[SimpleNamespace(video=fake_video)]
                ) if done else None

        class FakeClient:
            def __init__(self, api_key: str) -> None:
                self.api_key = api_key
                self.models = SimpleNamespace(
                    generate_videos=lambda **kwargs: FakeOp(done=False)
                )
                self.operations = SimpleNamespace(get=self._poll)
                self.files = SimpleNamespace(download=lambda file: None)

            def _poll(self, _op):
                poll_count["n"] += 1
                return FakeOp(done=True)

        fake_types = pytypes.SimpleNamespace(
            GenerateVideosConfig=lambda **kwargs: kwargs
        )
        fake_genai = pytypes.ModuleType("google.genai")
        fake_genai.Client = FakeClient  # type: ignore[attr-defined]
        fake_genai.types = fake_types  # type: ignore[attr-defined]
        fake_google = pytypes.ModuleType("google")
        fake_google.genai = fake_genai  # type: ignore[attr-defined]

        veo_out = self.tmp / "veo_generated.mp4"
        with (
            patch.dict(
                sys.modules,
                {
                    "google": fake_google,
                    "google.genai": fake_genai,
                    "google.genai.types": fake_types,
                },
            ),
            patch("src.branding.time.sleep", return_value=None),
        ):
            saved = generate_veo_intro(
                promo_hook="Saksikan trik editing paling cepat tahun ini!",
                output_path=veo_out,
                config=self.config,
                clip_title="Trik Editing Cepat",
            )

        self.assertEqual(saved, veo_out)
        self.assertTrue(veo_out.exists())
        self.assertGreater(veo_out.stat().st_size, 0)
        self.assertEqual(poll_count["n"], 1)

    def test_compositor_runtime_nvenc_fallback_to_cpu(self) -> None:
        from src.utils import FFmpegError

        main_vid = self.tmp / "stitched.mp4"
        main_vid.write_bytes(b"MAIN" * 100)
        main_info = MediaInfo(main_vid, 60.0, 1920, 1080, 30.0, True, True)
        hl = HighlightSegment("Fallback Clip", 5.0, 25.0, "Hook!")
        branding = BrandingPlan(None, "none", None, False, "0x00FF00", 0.28, 0.08)

        calls = []

        def fake_run(cmd, check=True, timeout=None):
            calls.append(cmd)
            if "h264_nvenc" in cmd:
                raise FFmpegError("Simulated NVENC session limit")
            Path(cmd[-1]).write_bytes(b"MOV_CPU_FALLBACK" * 128)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with (
            patch("src.compositor.detect_nvenc_available", return_value=True),
            patch("src.compositor.run_subprocess", side_effect=fake_run),
        ):
            comp = VideoCompositor(self.config)
            clip = comp.render_clip(
                clip_index=1,
                main_video=main_vid,
                main_info=main_info,
                highlight=hl,
                branding=branding,
                session_output_dir=self.tmp / "out_sess",
            )

        self.assertEqual(len(calls), 2)
        self.assertEqual(clip.encoder_used, "libx264")
        self.assertEqual(clip.output_path.name, "01_Fallback_Clip.mov")
        self.assertTrue(clip.output_path.exists())


class TestEndToEndPipelineMockedFFmpeg(unittest.TestCase):
    """Simulates the complete USB -> Ingest -> AI -> Branding -> .mov -> Cleanup flow."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="autoclip_e2e_"))
        self.config = AppConfig.load(base_dir=self.tmp)
        self.config.ai_provider = "offline"
        self.config.cleanup_staging = True
        self.config.enable_veo_intro = False

        # Place local branding assets
        (self.config.assets_dir / "overlay.png").write_bytes(b"OVERLAY_PNG" * 20)
        (self.config.assets_dir / "intro.mp4").write_bytes(b"INTRO_MP4" * 50)

        # Create simulated flashdrive with 2 raw clips (.mkv and .mok)
        self.usb_dir = self.tmp / "fake_usb"
        self.usb_dir.mkdir()
        (self.usb_dir / "rec_01.mkv").write_bytes(b"RAW_MKV_DATA" * 300)
        (self.usb_dir / "rec_02.mok").write_bytes(b"RAW_MOK_DATA" * 300)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_full_pipeline_and_auto_cleanup_and_dedupe(self) -> None:
        def fake_run_subprocess(cmd, timeout=None, check=True):
            out_file = Path(cmd[-1])
            # Distinguish NVENC probe (`-f null -`) vs real output creation
            if str(out_file) == "-":
                return SimpleNamespace(returncode=1, stdout="", stderr="nvenc unavailable")
            out_file.parent.mkdir(parents=True, exist_ok=True)
            if out_file.suffix.lower() == ".wav":
                _write_synthetic_wav_with_peaks(out_file, duration_sec=120, peak_seconds=(18, 55, 95))
            else:
                out_file.write_bytes(b"RENDERED_MEDIA_PAYLOAD" * 256)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def fake_probe_media(media_path, ffprobe_bin="ffprobe"):
            p = Path(media_path)
            dur = 8.0 if "intro" in p.name else 120.0
            return MediaInfo(p, dur, 1920, 1080, 30.0, True, True, "h264", "aac")

        with (
            patch("src.pipeline.check_binary", return_value="/usr/bin/ffmpeg"),
            patch("src.utils.check_binary", return_value="/usr/bin/ffmpeg"),
            patch("src.ingest_stitcher.run_subprocess", side_effect=fake_run_subprocess),
            patch("src.ingest_stitcher.probe_media", side_effect=fake_probe_media),
            patch("src.transcriber.run_subprocess", side_effect=fake_run_subprocess),
            patch("src.compositor.run_subprocess", side_effect=fake_run_subprocess),
            patch("src.compositor.probe_media", side_effect=fake_probe_media),
            patch("src.compositor.detect_nvenc_available", return_value=False),
        ):
            pipeline = AutoClipPipeline(self.config)

            # 1st run: should produce 3-5 .mov clips and automatically delete ./staging/<session_id>/
            summary = pipeline.process_source(
                self.usb_dir,
                device_serial="USB_SERIAL_999",
                device_label="STUDIO_CAM",
            )
            self.assertIsNotNone(summary)
            assert summary is not None
            self.assertEqual(summary.raw_video_count, 2)
            self.assertGreaterEqual(len(summary.rendered_clips), 3)
            self.assertTrue(summary.staging_cleaned)
            self.assertFalse((self.config.staging_dir / summary.session_id).exists())

            for clip in summary.rendered_clips:
                self.assertEqual(clip.output_path.suffix, ".mov")
                self.assertTrue(clip.output_path.exists())
                self.assertGreater(clip.file_size_bytes, 0)

            report_json = self.config.logs_dir / f"{summary.session_id}_summary.json"
            self.assertTrue(report_json.exists())
            parsed_report = json.loads(report_json.read_text(encoding="utf-8"))
            self.assertEqual(len(parsed_report["clips"]), len(summary.rendered_clips))

            # 2nd run with same flashdrive: MUST be skipped automatically via history.db!
            duplicate = pipeline.process_source(
                self.usb_dir,
                device_serial="USB_SERIAL_999",
                device_label="STUDIO_CAM",
            )
            self.assertIsNone(duplicate)

    def test_pipeline_emits_realtime_gui_events_and_env_save(self) -> None:
        events = []

        def fake_run_subprocess(cmd, timeout=None, check=True):
            out_file = Path(cmd[-1])
            if str(out_file) == "-":
                return SimpleNamespace(returncode=1, stdout="", stderr="no nvenc")
            out_file.parent.mkdir(parents=True, exist_ok=True)
            if out_file.suffix.lower() == ".wav":
                _write_synthetic_wav_with_peaks(out_file, duration_sec=120, peak_seconds=(18, 55, 95))
            else:
                out_file.write_bytes(b"MOV_STREAM" * 128)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def fake_probe_media(media_path, ffprobe_bin="ffprobe"):
            p = Path(media_path)
            return MediaInfo(p, 8.0 if "intro" in p.name else 120.0, 1920, 1080, 30.0, True, True)

        with (
            patch("src.pipeline.check_binary", return_value="/usr/bin/ffmpeg"),
            patch("src.utils.check_binary", return_value="/usr/bin/ffmpeg"),
            patch("src.ingest_stitcher.run_subprocess", side_effect=fake_run_subprocess),
            patch("src.ingest_stitcher.probe_media", side_effect=fake_probe_media),
            patch("src.transcriber.run_subprocess", side_effect=fake_run_subprocess),
            patch("src.compositor.run_subprocess", side_effect=fake_run_subprocess),
            patch("src.compositor.probe_media", side_effect=fake_probe_media),
            patch("src.compositor.detect_nvenc_available", return_value=False),
        ):
            pipeline = AutoClipPipeline(self.config, on_event=events.append)
            pipeline.process_source(self.usb_dir, device_serial="USB_EVT_01", device_label="EVENT_USB")
            pipeline.process_source(self.usb_dir, device_serial="USB_EVT_01", device_label="EVENT_USB")

        kinds = [e.kind for e in events]
        for expected in ("source_scanned", "session_started", "stage_update", "highlights_ready", "clip_rendered", "session_completed", "source_skipped"):
            self.assertIn(expected, kinds)

        # Verify save_to_env_file persists settings cleanly
        self.config.ai_provider = "gemini"
        self.config.enable_veo_intro = True
        saved_env = self.config.save_to_env_file(self.tmp / ".env")
        text = saved_env.read_text(encoding="utf-8")
        self.assertIn("AI_PROVIDER=gemini", text)
        self.assertIn("ENABLE_VEO_INTRO=true", text)


class TestStudioWebServerAndAPI(unittest.TestCase):
    """Tests the CapCut-style Studio HTTP server, REST endpoints, HTTP 206 media streaming, and SSE bus."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="autoclip_studio_api_"))
        self.config = AppConfig.load(base_dir=self.tmp)
        self.usb_dir = self.tmp / "plugged_usb"
        self.usb_dir.mkdir()
        self.vid1 = self.usb_dir / "cam_001.mp4"
        self.vid2 = self.usb_dir / "cam_002.mok"
        self.vid1.write_bytes(b"MP4DATA_" * 512)
        self.vid2.write_bytes(b"MOKDATA_" * 512)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_studio_server_ui_assets_usb_detection_and_range_streaming(self) -> None:
        import urllib.parse
        import urllib.request
        from src.web_server import StudioServer

        server = StudioServer(self.config, host="127.0.0.1", port=0)
        base_url = server.start(enable_watcher=False, scan_existing=False)
        try:
            # 1. Static UI shell, CSS, and JS load cleanly
            for path, needle in (
                ("/", "Ongojisin Studio"),
                ("/styles.css", "--cyan"),
                ("/app.js", "EventSource"),
            ):
                with urllib.request.urlopen(f"{base_url}{path}", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = resp.read().decode("utf-8")
                    self.assertIn(needle, body)

            # 2. Subscribe to real-time SSE queue and simulate USB flashdrive folder load
            sub_q = server.controller.subscribe()
            req = urllib.request.Request(
                f"{base_url}/api/source/load",
                data=json.dumps({"path": str(self.usb_dir)}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                load_data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(load_data["source"]["video_count"], 2)

            # Verify real-time `usb_populated` event was broadcast for the dashboard
            received_types = []
            while not sub_q.empty():
                received_types.append(sub_q.get_nowait().get("type"))
            self.assertIn("usb_populated", received_types)
            server.controller.unsubscribe(sub_q)

            # 3. Verify Byte-Range (HTTP 206) streaming of raw video from detected USB
            encoded = urllib.parse.quote(str(self.vid1), safe="")
            range_req = urllib.request.Request(
                f"{base_url}/api/media?path={encoded}",
                headers={"Range": "bytes=0-127"},
            )
            with urllib.request.urlopen(range_req, timeout=5) as resp:
                self.assertEqual(resp.status, 206)
                self.assertEqual(len(resp.read()), 128)

            # 4. Verify drag-and-drop Branding overlay upload
            upload_req = urllib.request.Request(
                f"{base_url}/api/assets/upload?kind=overlay&filename=nano_frame.png",
                data=b"\x89PNG\r\n\x1a\nFAKE_OVERLAY_BYTES",
                method="POST",
            )
            with urllib.request.urlopen(upload_req, timeout=5) as resp:
                up_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(up_data["ok"])
                self.assertTrue(up_data["branding"]["overlay_exists"])

            # 5. Verify Settings save + State + Diagnostics endpoints
            set_req = urllib.request.Request(
                f"{base_url}/api/settings",
                data=json.dumps({"ai_provider": "offline", "enable_veo_intro": False}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(set_req, timeout=5) as resp:
                set_data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(set_data["settings"]["ai_provider"], "offline")

            with urllib.request.urlopen(f"{base_url}/api/state", timeout=5) as resp:
                st = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(st["raw_videos"]), 2)
                self.assertTrue(st["branding"]["overlay_exists"])

            with urllib.request.urlopen(f"{base_url}/api/diagnostics", timeout=5) as resp:
                diag = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(len(diag["items"]), 7)
        finally:
            server.stop()


class TestDITOffloadProAndNotifier(unittest.TestCase):
    """Tests camera card detection, SHA-256 bit verification, LUT/TC/Watermark filters, and Stage 5 delivery."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ongojisin_dit_"))
        self.config = AppConfig.load(base_dir=self.tmp)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_detect_camera_cards_and_roles(self) -> None:
        from src.dit_offload import classify_file_camera_role, detect_camera_card

        # Sony Cinema M4ROOT
        sony_card = self.tmp / "sony_sd"
        clip_sony = sony_card / "PRIVATE" / "M4ROOT" / "CLIP" / "C0001.MP4"
        clip_sony.parent.mkdir(parents=True)
        clip_sony.write_bytes(b"SONY" * 512)
        (clip_sony.parent / "C0001M01.XML").write_text("<xml/>", encoding="utf-8")
        prof_sony = detect_camera_card(sony_card, [clip_sony])
        self.assertIn("Sony", prof_sony.brand)
        self.assertEqual(prof_sony.default_role, "CAM_A")
        self.assertEqual(prof_sony.sidecar_count, 1)

        # DJI Drone
        dji_card = self.tmp / "dji_sd"
        clip_dji = dji_card / "DCIM" / "DJI_001" / "DJI_0042.MP4"
        clip_dji.parent.mkdir(parents=True)
        clip_dji.write_bytes(b"DJI" * 512)
        prof_dji = detect_camera_card(dji_card, [clip_dji])
        self.assertIn("DJI", prof_dji.brand)
        self.assertEqual(prof_dji.default_role, "DRONE")
        self.assertEqual(classify_file_camera_role(clip_dji, prof_sony)[1], "DRONE")

        # GoPro
        gp_card = self.tmp / "gopro_sd"
        clip_gp = gp_card / "DCIM" / "100GOPRO" / "GX010123.MP4"
        clip_gp.parent.mkdir(parents=True)
        clip_gp.write_bytes(b"GP" * 512)
        prof_gp = detect_camera_card(gp_card, [clip_gp])
        self.assertIn("GoPro", prof_gp.brand)
        self.assertEqual(prof_gp.default_role, "ACTION")

    def test_verified_offload_copy_dual_archive_and_report(self) -> None:
        from src.dit_offload import (
            CameraCardProfile,
            DITChecksumMismatchError,
            generate_dit_offload_report,
            verified_offload_copy,
        )

        src = self.tmp / "C0001.MP4"
        src.write_bytes(b"CINEMA_RAW_PAYLOAD_123456" * 400)
        dst = self.tmp / "staging" / "C0001.MP4"
        arch = self.tmp / "archive" / "CAM_A" / "C0001.MP4"

        rec = verified_offload_copy(
            index=1,
            src=src,
            dst=dst,
            algo="sha256",
            verify=True,
            archive_dst=arch,
            camera_brand="Sony Cinema / Alpha",
            camera_role="CAM_A",
        )
        self.assertTrue(rec.verified)
        self.assertEqual(rec.source_checksum, rec.dest_checksum)
        self.assertEqual(rec.source_checksum, rec.archive_checksum)
        self.assertTrue(arch.exists())

        html_path, manifest_path = generate_dit_offload_report(
            session_id="20261221_SONY_TEST",
            device_label="FX3_CARD_A",
            device_serial="SONY999",
            source_path=self.tmp,
            output_dir=self.tmp / "out",
            camera_profile=CameraCardProfile("Sony Cinema / Alpha", "PRIVATE/M4ROOT", "CAM_A", "S-Log3"),
            offload_records=[rec],
            lut_name="Ongojisin_Rec709_Cinematic.cube",
            timecode_enabled=True,
            watermark_text="CONFIDENTIAL",
        )
        self.assertTrue(html_path.exists())
        self.assertTrue(manifest_path.exists())
        html_body = html_path.read_text(encoding="utf-8")
        self.assertIn("SAFE TO FORMAT CAMERA CARD", html_body)
        self.assertIn(rec.source_checksum[:24], html_body)

        # Simulate bit corruption mismatch -> must raise DITChecksumMismatchError
        with patch("src.dit_offload.compute_file_checksum", return_value=("0" * 64, "sha256")):
            with self.assertRaises(DITChecksumMismatchError):
                verified_offload_copy(index=1, src=src, dst=self.tmp / "corrupt.mp4", verify=True)

    def test_compositor_command_includes_lut_timecode_and_watermark(self) -> None:
        from src.dit_offload import ensure_starter_cinematic_lut

        lut_file = ensure_starter_cinematic_lut(self.config.luts_dir)
        self.assertTrue(lut_file.exists())

        main_vid = self.tmp / "stitched.mp4"
        main_vid.write_bytes(b"VID" * 100)
        main_info = MediaInfo(main_vid, 120.0, 1920, 1080, 29.97, True, True)
        hl = HighlightSegment("Scene 01 Take 3", 12.0, 42.0, "Emotional climax!")
        branding = BrandingPlan(
            intro_path=None,
            intro_source="none",
            overlay_path=None,
            use_chromakey=False,
            chromakey_color="0x00FF00",
            chromakey_similarity=0.28,
            chromakey_blend=0.08,
            lut_path=lut_file,
            lut_interp="tetrahedral",
            enable_timecode_burnin=True,
            timecode_position="bottom_center",
            enable_watermark=True,
            watermark_text="CONFIDENTIAL — ONGOJISIN STUDIO",
            watermark_opacity=0.30,
            watermark_position="center",
        )
        cmd = build_compositor_command(
            main_video=main_vid,
            main_info=main_info,
            highlight=hl,
            branding=branding,
            output_path=self.tmp / "01_Scene.mov",
            config=self.config,
            use_nvenc=False,
        )
        joined = " ".join(cmd)
        self.assertIn("lut3d=file=", joined)
        self.assertIn("interp=tetrahedral", joined)
        self.assertIn("timecode='00\\:00\\:12\\:00':rate=30", joined)
        self.assertIn("CONFIDENTIAL — ONGOJISIN STUDIO", joined)

    def test_stage5_delivery_cloud_sync_and_mocked_notifiers(self) -> None:
        from src.notifier import deliver_session_outputs

        out_dir = self.tmp / "out_sess"
        out_dir.mkdir()
        (out_dir / "01_Clip.mov").write_bytes(b"MOVDATA" * 100)
        rep_html = out_dir / "DIT_Offload_Report_S1.html"
        rep_html.write_text("<html>DIT</html>", encoding="utf-8")

        sync_root = self.tmp / "cloud_drive_sync"
        self.config.cloud_sync_dir = str(sync_root)
        self.config.telegram_bot_token = "123:FAKE_TOKEN"
        self.config.telegram_chat_id = "-100999"
        self.config.webhook_url = "https://discord.com/api/webhooks/123/abc"
        self.config.whatsapp_fonnte_token = "FONNTE_FAKE"
        self.config.whatsapp_target = "08123456789"

        class _FakeResp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"ok":true}'

        with (
            patch("src.notifier._http_post_json", return_value=(200, '{"ok":true}')),
            patch("src.notifier._http_post_multipart_file", return_value=(200, '{"ok":true}')),
            patch("src.notifier.urllib.request.urlopen", return_value=_FakeResp()),
        ):
            delivery = deliver_session_outputs(
                config=self.config,
                session_id="S1",
                device_label="FX3_A",
                camera_profile_label="Sony Cinema / Alpha • CAM_A",
                raw_count=2,
                verified_count=2,
                clips=[{"clip_index": 1, "title": "Scene 1", "start": 0, "end": 30, "file_size_bytes": 1048576}],
                output_dir=out_dir,
                dit_report_path=rep_html,
                lut_name="Ongojisin_Rec709_Cinematic.cube",
                elapsed_seconds=4.5,
            )

        self.assertTrue((sync_root / "S1" / "01_Clip.mov").exists())
        self.assertTrue((sync_root / "S1" / "DIT_Offload_Report_S1.html").exists())
        ok_channels = {c.channel for c in delivery.channels if c.ok}
        self.assertEqual(ok_channels, {"cloud_sync", "telegram", "webhook", "whatsapp"})


if __name__ == "__main__":
    unittest.main()
