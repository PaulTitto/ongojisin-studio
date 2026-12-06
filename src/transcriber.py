"""Stage 2A: Audio extraction (16kHz mono WAV) and local transcription via `faster-whisper`."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
from typing import List, Optional, Tuple

from src.config import AppConfig
from src.logger import get_logger
from src.utils import FFmpegError, run_subprocess

logger = get_logger(__name__)


@dataclass
class TranscriptSegment:
    """A single timestamped speech segment."""

    start: float
    end: float
    text: str


@dataclass
class TranscriptResult:
    """Output of audio extraction + Whisper transcription."""

    wav_path: Optional[Path]
    language: str
    segments: List[TranscriptSegment]
    transcript_json_path: Optional[Path] = None

    def to_timestamped_text(self, max_chars: int = 45000) -> str:
        """Render transcript lines as `[start - end] text` suitable for LLM prompting."""
        lines = [
            f"[{seg.start:.1f}s - {seg.end:.1f}s] {seg.text.strip()}"
            for seg in self.segments
            if seg.text.strip()
        ]
        full_text = "\n".join(lines)
        if len(full_text) <= max_chars:
            return full_text

        # Evenly sample segments across the full timeline so late highlights are never truncated
        stride = max(2, (len(lines) * len(full_text)) // max(1, max_chars * len(lines)) + 1)
        sampled: List[str] = []
        total_len = 0
        for idx, line in enumerate(lines):
            if idx % stride == 0 or idx == len(lines) - 1:
                if total_len + len(line) + 1 > max_chars:
                    break
                sampled.append(line)
                total_len += len(line) + 1
        return "\n".join(sampled)

    def snippet_between(self, start: float, end: float, max_chars: int = 180) -> str:
        """Return concatenated transcript text overlapping `[start, end]`."""
        parts = [
            seg.text.strip()
            for seg in self.segments
            if seg.end >= start and seg.start <= end and seg.text.strip()
        ]
        joined = " ".join(parts).strip()
        if len(joined) <= max_chars:
            return joined
        return joined[: max_chars - 3].rstrip() + "..."


def extract_audio_wav(
    video_path: Path | str,
    output_wav: Path | str,
    ffmpeg_bin: str = "ffmpeg",
) -> Optional[Path]:
    """Extract 16kHz mono 16-bit PCM `.wav` from `video_path`."""
    src = Path(video_path)
    dst = Path(output_wav)
    dst.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-i",
        str(src),
        "-vn",
        "-acodec",
        "pcm_s16le",
        "-ar",
        "16000",
        "-ac",
        "1",
        str(dst),
    ]
    try:
        run_subprocess(cmd, check=True)
    except FFmpegError as exc:
        logger.warning("Audio extraction failed (video may have no audio track): %s", exc)
        return None

    if not dst.exists() or dst.stat().st_size <= 44:
        logger.warning("Extracted WAV file is empty: %s", dst)
        return None
    return dst


def _resolve_whisper_runtime(
    requested_device: str,
    requested_compute_type: str,
) -> Tuple[str, str]:
    """Choose best device (`cuda` vs `cpu`) and compute type for CTranslate2 / faster-whisper."""
    device = requested_device.lower()
    compute_type = requested_compute_type.lower()

    if device == "auto":
        cuda_available = False
        try:
            import ctranslate2  # type: ignore

            cuda_available = ctranslate2.get_cuda_device_count() > 0
        except Exception:
            cuda_available = False
        device = "cuda" if cuda_available else "cpu"

    if compute_type == "auto":
        compute_type = "float16" if device == "cuda" else "int8"

    return device, compute_type


def transcribe_video(
    video_path: Path | str,
    staging_dir: Path | str,
    config: AppConfig,
    *,
    has_audio: bool = True,
) -> TranscriptResult:
    """Extract 16kHz WAV and transcribe locally with `faster-whisper`."""
    staging = Path(staging_dir)
    staging.mkdir(parents=True, exist_ok=True)
    wav_path = staging / "audio_16k.wav"

    if not has_audio:
        logger.warning("[Stage 2] Video has no audio stream; skipping Whisper transcription.")
        return TranscriptResult(wav_path=None, language="", segments=[])

    logger.info("[Stage 2] Extracting 16kHz mono WAV audio from %s...", Path(video_path).name)
    extracted = extract_audio_wav(video_path, wav_path, ffmpeg_bin=config.ffmpeg_bin)
    if extracted is None:
        return TranscriptResult(wav_path=None, language="", segments=[])

    try:
        from faster_whisper import WhisperModel  # type: ignore
    except ImportError:
        logger.warning(
            "[Stage 2] 'faster-whisper' is not installed. "
            "Proceeding with extracted WAV for offline audio peak detection."
        )
        return TranscriptResult(wav_path=extracted, language="", segments=[])

    device, compute_type = _resolve_whisper_runtime(
        config.whisper_device,
        config.whisper_compute_type,
    )
    logger.info(
        "[Stage 2] Loading faster-whisper model=%r (device=%s, compute_type=%s)...",
        config.whisper_model,
        device,
        compute_type,
    )

    model = None
    try:
        model = WhisperModel(config.whisper_model, device=device, compute_type=compute_type)
    except Exception as exc:
        if device == "cuda":
            logger.warning(
                "CUDA initialization for faster-whisper failed (%s). Falling back to CPU int8.",
                exc,
            )
            device, compute_type = "cpu", "int8"
            try:
                model = WhisperModel(config.whisper_model, device=device, compute_type=compute_type)
            except Exception as cpu_exc:
                logger.error("faster-whisper CPU fallback failed: %s", cpu_exc)
                return TranscriptResult(wav_path=extracted, language="", segments=[])
        else:
            logger.error("Failed to initialize faster-whisper: %s", exc)
            return TranscriptResult(wav_path=extracted, language="", segments=[])

    language_arg = config.whisper_language or None
    logger.info("[Stage 2] Transcribing audio locally with timestamps...")
    try:
        raw_segments, info = model.transcribe(
            str(extracted),
            beam_size=config.whisper_beam_size,
            vad_filter=config.whisper_vad_filter,
            language=language_arg,
        )
        segments: List[TranscriptSegment] = []
        for seg in raw_segments:
            text = (seg.text or "").strip()
            if not text:
                continue
            segments.append(
                TranscriptSegment(
                    start=round(float(seg.start), 2),
                    end=round(float(seg.end), 2),
                    text=text,
                )
            )
        detected_lang = getattr(info, "language", "") or (language_arg or "")
    except Exception as exc:
        logger.error(
            "Whisper transcription failed (%s). Falling back to audio peak analysis.",
            exc,
        )
        return TranscriptResult(wav_path=extracted, language="", segments=[])

    transcript_json = staging / "transcript.json"
    transcript_payload = {
        "language": detected_lang,
        "segment_count": len(segments),
        "segments": [asdict(s) for s in segments],
    }
    transcript_json.write_text(
        json.dumps(transcript_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    logger.info(
        "[Stage 2] Transcription complete: %d segment(s), detected language=%r.",
        len(segments),
        detected_lang or "unknown",
    )
    return TranscriptResult(
        wav_path=extracted,
        language=detected_lang,
        segments=segments,
        transcript_json_path=transcript_json,
    )
