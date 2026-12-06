"""Stage 2B: Hybrid AI Highlight Director (`ai_director.py`).

Generates 3-5 structured highlight segments (`title`, `start`, `end`, `promo_hook`)
using a multi-tier hybrid strategy:
  1. Online: Google Gemini API (`gemini-2.5-flash` via `google-genai` SDK)
  2. Online: OpenAI-compatible Chat Completions API (OpenAI / OpenRouter / Groq / etc.)
  3. Offline LLM: Local Ollama HTTP API (`http://localhost:11434`)
  4. Offline DSP Fallback: Zero-dependency 16kHz WAV RMS Audio Peak Detection
     (with uniform scene fallback if the video has no audio track)
"""

from __future__ import annotations

import array
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple
import urllib.error
import urllib.request
import wave

from src.config import AppConfig
from src.logger import get_logger
from src.transcriber import TranscriptResult
from src.utils import parse_timestamp

logger = get_logger(__name__)


@dataclass
class HighlightSegment:
    """One selected highlight clip returned by AI Director."""

    title: str
    start: float
    end: float
    promo_hook: str

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "title": self.title,
            "start": round(float(self.start), 2),
            "end": round(float(self.end), 2),
            "promo_hook": self.promo_hook,
        }


@dataclass
class DirectorResult:
    """Result returned by `detect_highlights`."""

    highlights: List[HighlightSegment]
    provider_used: str
    highlights_json_path: Optional[Path] = None


# ---------------------------------------------------------------------------
# Prompting & JSON parsing helpers
# ---------------------------------------------------------------------------


def _build_director_prompt(
    transcript_text: str,
    video_duration: float,
    config: AppConfig,
) -> Tuple[str, str]:
    """Return `(system_prompt, user_prompt)` for highlight selection."""
    effective_min_dur = min(config.min_clip_duration, max(3.0, video_duration / max(1, config.min_highlights)))
    effective_max_dur = min(config.max_clip_duration, video_duration)

    lang_instruction = (
        "Tulis `title` dan `promo_hook` dalam Bahasa Indonesia yang menarik, singkat, dan punchy."
        if config.promo_language.lower().startswith("id")
        else f"Write `title` and `promo_hook` in language `{config.promo_language}` with an engaging, punchy style."
    )

    system_prompt = (
        "You are an expert senior video producer and viral short-form highlight director. "
        "Your job is to inspect a timestamped transcript and pick the best, highest-retention "
        "highlight moments for promotional video clips. "
        "Always output valid JSON matching the exact requested schema."
    )

    user_prompt = f"""Analyze the following timestamped video transcript (total video duration: {video_duration:.1f} seconds).

Select between {config.min_highlights} and {config.max_highlights} of the BEST, non-overlapping highlight segments.

Strict Rules:
1. Every segment MUST satisfy: 0 <= start < end <= {video_duration:.1f}.
2. Each segment duration should be between {effective_min_dur:.0f}s and {effective_max_dur:.0f}s (ideal ~{config.target_clip_duration:.0f}s), starting and ending cleanly around complete sentences/thoughts.
3. Segments MUST NOT overlap each other.
4. {lang_instruction}
5. `title`: concise, clickable clip title (3 to 7 words, no emojis or filesystem-unsafe symbols).
6. `promo_hook`: a vivid 1-sentence promotional hook (max 22 words) describing why viewers must watch this moment (also used to prompt an 8-second motion intro).

Return ONLY a JSON object with this exact shape:
{{
  "segments": [
    {{
      "title": "Short Catchy Title",
      "start": 12.5,
      "end": 58.0,
      "promo_hook": "Punchy promotional hook sentence for the intro"
    }}
  ]
}}

TRANSCRIPT:
{transcript_text}
"""
    return system_prompt, user_prompt


def _extract_json_payload(raw_text: str) -> Any:
    """Parse JSON robustly even if wrapped in markdown code fences or prose."""
    cleaned = (raw_text or "").strip()
    if not cleaned:
        raise ValueError("Empty response from AI provider.")

    # Strip ```json ... ``` fences
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, flags=re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    # Locate outermost JSON object or array
    obj_start, obj_end = cleaned.find("{"), cleaned.rfind("}")
    arr_start, arr_end = cleaned.find("["), cleaned.rfind("]")

    candidates: List[str] = []
    if obj_start != -1 and obj_end > obj_start:
        candidates.append(cleaned[obj_start : obj_end + 1])
    if arr_start != -1 and arr_end > arr_start:
        candidates.append(cleaned[arr_start : arr_end + 1])

    for candidate in candidates:
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue

    raise ValueError(f"Could not parse JSON from AI response: {cleaned[:300]!r}")


def _parse_segments_from_payload(payload: Any) -> List[HighlightSegment]:
    """Convert raw parsed JSON (dict with `segments`/`highlights` or list) into HighlightSegment list."""
    if isinstance(payload, dict):
        items = (
            payload.get("segments")
            or payload.get("highlights")
            or payload.get("clips")
            or []
        )
    elif isinstance(payload, list):
        items = payload
    else:
        items = []

    results: List[HighlightSegment] = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        try:
            start = parse_timestamp(item.get("start", 0.0))
            end = parse_timestamp(item.get("end", 0.0))
        except ValueError:
            continue
        title = str(item.get("title") or f"Highlight {idx}").strip()
        promo_hook = str(
            item.get("promo_hook")
            or item.get("hook")
            or f"Saksikan momen terbaik: {title}"
        ).strip()
        results.append(
            HighlightSegment(
                title=title,
                start=start,
                end=end,
                promo_hook=promo_hook,
            )
        )
    return results


# ---------------------------------------------------------------------------
# Online & Local LLM Providers
# ---------------------------------------------------------------------------


def _call_gemini(
    system_prompt: str,
    user_prompt: str,
    config: AppConfig,
) -> List[HighlightSegment]:
    """Call Google Gemini API (`gemini-2.5-flash`) using `google-genai` SDK with Structured Output."""
    if not config.gemini_api_key:
        raise RuntimeError("GEMINI_API_KEY is not set.")

    try:
        from google import genai  # type: ignore
        from google.genai import types  # type: ignore
        from pydantic import BaseModel, Field  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "Missing 'google-genai' or 'pydantic' package. Run `pip install google-genai pydantic`."
        ) from exc

    class _SegmentSchema(BaseModel):
        title: str = Field(..., description="Short catchy clip title (3-7 words)")
        start: float = Field(..., description="Start timestamp in seconds")
        end: float = Field(..., description="End timestamp in seconds")
        promo_hook: str = Field(..., description="One-sentence promotional hook for intro")

    class _HighlightPlanSchema(BaseModel):
        segments: List[_SegmentSchema] = Field(..., description="3 to 5 selected highlight segments")

    client = genai.Client(api_key=config.gemini_api_key)
    response = client.models.generate_content(
        model=config.gemini_model,
        contents=user_prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.35,
            response_mime_type="application/json",
            response_schema=_HighlightPlanSchema,
        ),
    )

    raw_text = getattr(response, "text", None)
    if not raw_text and getattr(response, "parsed", None) is not None:
        parsed = response.parsed
        return [
            HighlightSegment(
                title=s.title,
                start=float(s.start),
                end=float(s.end),
                promo_hook=s.promo_hook,
            )
            for s in parsed.segments
        ]

    payload = _extract_json_payload(raw_text or "")
    return _parse_segments_from_payload(payload)


def _call_openai_compatible(
    system_prompt: str,
    user_prompt: str,
    config: AppConfig,
) -> List[HighlightSegment]:
    """Call OpenAI or any OpenAI-compatible API endpoint."""
    if not config.openai_api_key:
        raise RuntimeError("OPENAI_API_KEY is not set.")

    try:
        from openai import OpenAI  # type: ignore
    except ImportError as exc:
        raise RuntimeError("Missing 'openai' package. Run `pip install openai`.") from exc

    client = OpenAI(
        api_key=config.openai_api_key,
        base_url=config.openai_base_url,
        timeout=config.ai_timeout_seconds,
    )
    completion = client.chat.completions.create(
        model=config.openai_model,
        temperature=0.35,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    )
    content = completion.choices[0].message.content or ""
    payload = _extract_json_payload(content)
    return _parse_segments_from_payload(payload)


def _call_ollama(
    system_prompt: str,
    user_prompt: str,
    config: AppConfig,
) -> List[HighlightSegment]:
    """Call a local Ollama server via HTTP (`/api/chat`) without extra client dependencies."""
    url = f"{config.ollama_base_url}/api/chat"
    body = json.dumps(
        {
            "model": config.ollama_model,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.35},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=config.ai_timeout_seconds) as resp:
            resp_data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Ollama server unreachable at {url}: {exc}") from exc

    content = (resp_data.get("message") or {}).get("content") or resp_data.get("response") or ""
    payload = _extract_json_payload(content)
    return _parse_segments_from_payload(payload)


# ---------------------------------------------------------------------------
# Offline DSP Fallback: Audio Peak / RMS Energy Detection
# ---------------------------------------------------------------------------


def _compute_rms_per_second(wav_path: Path) -> Tuple[List[float], float]:
    """Compute per-second RMS audio energy from a 16-bit PCM WAV using Python stdlib only."""
    with wave.open(str(wav_path), "rb") as wf:
        sample_rate = wf.getframerate()
        n_channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        total_frames = wf.getnframes()

        if sample_rate <= 0 or total_frames <= 0:
            return [], 0.0
        if sampwidth != 2:
            raise ValueError(f"Expected 16-bit PCM WAV, got sampwidth={sampwidth}")

        duration = total_frames / float(sample_rate)
        energies: List[float] = []

        while True:
            raw_frames = wf.readframes(sample_rate)
            if not raw_frames:
                break
            samples = array.array("h")
            samples.frombytes(raw_frames)
            if not samples:
                continue
            # Average energy across all samples in this 1-second window
            sum_sq = sum(s * s for s in samples)
            rms = math.sqrt(sum_sq / float(len(samples))) / 32768.0
            energies.append(rms)

        return energies, duration


def _smooth_series(values: Sequence[float], radius: int = 1) -> List[float]:
    n = len(values)
    if n == 0:
        return []
    out: List[float] = []
    for i in range(n):
        lo = max(0, i - radius)
        hi = min(n, i + radius + 1)
        out.append(sum(values[lo:hi]) / float(hi - lo))
    return out


def _title_from_transcript_snippet(snippet: str, fallback_idx: int, lang: str) -> Tuple[str, str]:
    """Synthesize a clean title and promo hook from transcript text if available."""
    cleaned = re.sub(r"\s+", " ", snippet).strip()
    if not cleaned:
        if lang.lower().startswith("id"):
            return (
                f"Momen Puncak {fallback_idx}",
                f"Jangan lewatkan momen paling seru dan berenergi di klip #{fallback_idx}!",
            )
        return (
            f"Peak Highlight {fallback_idx}",
            f"Watch the most energetic highlight moment in clip #{fallback_idx}!",
        )

    words = re.findall(r"[\w']+", cleaned, flags=re.UNICODE)
    title_words = words[:6]
    title = " ".join(title_words).title() if title_words else f"Momen Puncak {fallback_idx}"

    first_sentence = re.split(r"[.!?]+", cleaned)[0].strip()
    hook_body = first_sentence[:110].strip()
    if lang.lower().startswith("id"):
        promo_hook = f"Saksikan momen seru: \"{hook_body}\""
    else:
        promo_hook = f"Catch this standout moment: \"{hook_body}\""
    return title, promo_hook


def detect_highlights_audio_peaks(
    wav_path: Optional[Path],
    video_duration: float,
    transcript: Optional[TranscriptResult],
    config: AppConfig,
) -> Tuple[List[HighlightSegment], str]:
    """Offline highlight detector using 1-second RMS audio energy peaks."""
    target_count = min(config.max_highlights, max(config.min_highlights, 4))
    clip_len = min(
        config.target_clip_duration,
        max(config.min_clip_duration, video_duration / max(1, target_count + 1)),
    )
    if video_duration < config.min_clip_duration * 2:
        clip_len = max(3.0, video_duration / max(1, min(target_count, 3)))

    if wav_path and wav_path.exists():
        try:
            energies, wav_dur = _compute_rms_per_second(wav_path)
            effective_dur = max(video_duration, wav_dur)
            if len(energies) >= 3:
                smoothed = _smooth_series(energies, radius=2)
                # Rank candidate peak seconds by descending RMS energy
                ranked_seconds = sorted(
                    range(len(smoothed)),
                    key=lambda sec: smoothed[sec],
                    reverse=True,
                )
                min_gap = max(clip_len * 0.9, 5.0)
                chosen_centers: List[int] = []
                for sec in ranked_seconds:
                    if len(chosen_centers) >= target_count:
                        break
                    if all(abs(sec - existing) >= min_gap for existing in chosen_centers):
                        chosen_centers.append(sec)

                chosen_centers.sort()
                if chosen_centers:
                    segments: List[HighlightSegment] = []
                    for idx, peak_sec in enumerate(chosen_centers, start=1):
                        # Capture lead-in (30%) before peak and payoff (70%) after peak
                        start = max(0.0, peak_sec - clip_len * 0.30)
                        end = min(effective_dur, start + clip_len)
                        start = max(0.0, end - clip_len)
                        snippet = (
                            transcript.snippet_between(start, end)
                            if transcript and transcript.segments
                            else ""
                        )
                        title, hook = _title_from_transcript_snippet(
                            snippet, idx, config.promo_language
                        )
                        segments.append(
                            HighlightSegment(
                                title=title,
                                start=round(start, 2),
                                end=round(end, 2),
                                promo_hook=hook,
                            )
                        )
                    return segments, "offline:audio_peak"
        except Exception as exc:
            logger.warning("Audio peak detection failed (%s); using uniform fallback.", exc)

    return _uniform_segments_fallback(video_duration, transcript, config), "offline:uniform_fallback"


def _uniform_segments_fallback(
    video_duration: float,
    transcript: Optional[TranscriptResult],
    config: AppConfig,
) -> List[HighlightSegment]:
    """Deterministic fallback that divides the video into evenly spaced highlights."""
    if video_duration <= 0:
        return []
    count = config.min_highlights
    if video_duration < count * 3.0:
        count = max(1, int(video_duration // 3.0))

    slice_span = video_duration / float(count)
    clip_len = min(config.target_clip_duration, slice_span * 0.92)
    clip_len = max(min(3.0, slice_span), clip_len)

    segments: List[HighlightSegment] = []
    for idx in range(count):
        window_start = idx * slice_span
        start = round(window_start + max(0.0, (slice_span - clip_len) / 2.0), 2)
        end = round(min(video_duration, start + clip_len), 2)
        if end <= start:
            continue
        snippet = (
            transcript.snippet_between(start, end)
            if transcript and transcript.segments
            else ""
        )
        title, hook = _title_from_transcript_snippet(snippet, idx + 1, config.promo_language)
        segments.append(
            HighlightSegment(title=title, start=start, end=end, promo_hook=hook)
        )
    return segments


# ---------------------------------------------------------------------------
# Validation, deduplication & top-level entry point
# ---------------------------------------------------------------------------


def _validate_and_normalize_highlights(
    raw_segments: List[HighlightSegment],
    video_duration: float,
    config: AppConfig,
) -> List[HighlightSegment]:
    """Clamp timestamps, enforce duration bounds, resolve overlaps, and keep 3-5 clips."""
    if video_duration <= 0:
        return []

    effective_min_dur = min(config.min_clip_duration, max(2.0, video_duration / max(1, config.min_highlights)))
    effective_max_dur = min(config.max_clip_duration, video_duration)

    cleaned: List[HighlightSegment] = []
    for idx, seg in enumerate(raw_segments, start=1):
        start = max(0.0, min(float(seg.start), video_duration))
        end = max(0.0, min(float(seg.end), video_duration))
        if end <= start:
            continue

        dur = end - start
        if dur < effective_min_dur:
            # Expand symmetrically around center if possible
            pad = (effective_min_dur - dur) / 2.0
            start = max(0.0, start - pad)
            end = min(video_duration, end + pad)
            if (end - start) < effective_min_dur:
                if start == 0.0:
                    end = min(video_duration, effective_min_dur)
                else:
                    start = max(0.0, end - effective_min_dur)
        elif dur > effective_max_dur:
            end = start + effective_max_dur

        if end - start < 1.5:
            continue

        title = re.sub(r"\s+", " ", seg.title).strip() or f"Highlight {idx}"
        hook = re.sub(r"\s+", " ", seg.promo_hook).strip() or f"Saksikan {title}"
        cleaned.append(
            HighlightSegment(
                title=title[:80],
                start=round(start, 2),
                end=round(end, 2),
                promo_hook=hook[:220],
            )
        )

    # Sort chronologically and resolve heavy overlaps
    cleaned.sort(key=lambda s: s.start)
    deduped: List[HighlightSegment] = []
    for seg in cleaned:
        if not deduped:
            deduped.append(seg)
            continue
        prev = deduped[-1]
        if seg.start < prev.end:
            # Trim minor overlap or skip nearly identical segment
            overlap = prev.end - seg.start
            if overlap > 0.5 * seg.duration:
                continue
            adjusted_start = round(prev.end + 0.1, 2)
            if seg.end - adjusted_start >= max(2.0, effective_min_dur * 0.5):
                seg = HighlightSegment(
                    title=seg.title,
                    start=adjusted_start,
                    end=seg.end,
                    promo_hook=seg.promo_hook,
                )
            else:
                continue
        deduped.append(seg)

    # Trim to max_highlights while preserving chronological order
    if len(deduped) > config.max_highlights:
        deduped = deduped[: config.max_highlights]

    return deduped


def detect_highlights(
    transcript: TranscriptResult,
    video_duration: float,
    staging_dir: Path | str,
    config: AppConfig,
) -> DirectorResult:
    """Select 3-5 highlight segments using configured Online or Offline AI Director mode."""
    staging = Path(staging_dir)
    staging.mkdir(parents=True, exist_ok=True)

    mode = config.ai_provider.lower()
    has_transcript = bool(transcript.segments)
    transcript_text = transcript.to_timestamped_text() if has_transcript else ""

    # Determine provider attempt order
    if mode == "auto":
        provider_chain = ["gemini", "openai", "ollama", "offline"]
    elif mode == "gemini":
        provider_chain = ["gemini", "offline"]
    elif mode == "openai":
        provider_chain = ["openai", "offline"]
    elif mode == "ollama":
        provider_chain = ["ollama", "offline"]
    elif mode == "offline":
        provider_chain = ["offline"]
    else:
        logger.warning("Unknown AI_PROVIDER=%r; defaulting to 'auto'.", mode)
        provider_chain = ["gemini", "openai", "ollama", "offline"]

    chosen_highlights: List[HighlightSegment] = []
    provider_used = "offline:audio_peak"

    for provider in provider_chain:
        if provider in {"gemini", "openai", "ollama"} and not has_transcript:
            logger.info(
                "[Stage 2] Skipping LLM provider '%s' because transcript is empty.",
                provider,
            )
            continue

        if provider == "gemini":
            if not config.gemini_api_key:
                logger.debug("Skipping Gemini: GEMINI_API_KEY not configured.")
                continue
            try:
                logger.info(
                    "[Stage 2] Sending transcript to Google Gemini (%s)...",
                    config.gemini_model,
                )
                sys_p, usr_p = _build_director_prompt(transcript_text, video_duration, config)
                raw = _call_gemini(sys_p, usr_p, config)
                normalized = _validate_and_normalize_highlights(raw, video_duration, config)
                if normalized:
                    chosen_highlights = normalized
                    provider_used = f"gemini:{config.gemini_model}"
                    break
                logger.warning("Gemini returned no usable highlights; trying next provider.")
            except Exception as exc:
                logger.warning("Gemini highlight detection failed (%s); falling back.", exc)

        elif provider == "openai":
            if not config.openai_api_key:
                logger.debug("Skipping OpenAI-compatible provider: OPENAI_API_KEY not configured.")
                continue
            try:
                logger.info(
                    "[Stage 2] Sending transcript to OpenAI-compatible API (%s)...",
                    config.openai_model,
                )
                sys_p, usr_p = _build_director_prompt(transcript_text, video_duration, config)
                raw = _call_openai_compatible(sys_p, usr_p, config)
                normalized = _validate_and_normalize_highlights(raw, video_duration, config)
                if normalized:
                    chosen_highlights = normalized
                    provider_used = f"openai:{config.openai_model}"
                    break
                logger.warning("OpenAI-compatible provider returned no usable highlights.")
            except Exception as exc:
                logger.warning("OpenAI-compatible highlight detection failed (%s); falling back.", exc)

        elif provider == "ollama":
            try:
                logger.info(
                    "[Stage 2] Sending transcript to local Ollama (%s @ %s)...",
                    config.ollama_model,
                    config.ollama_base_url,
                )
                sys_p, usr_p = _build_director_prompt(transcript_text, video_duration, config)
                raw = _call_ollama(sys_p, usr_p, config)
                normalized = _validate_and_normalize_highlights(raw, video_duration, config)
                if normalized:
                    chosen_highlights = normalized
                    provider_used = f"ollama:{config.ollama_model}"
                    break
                logger.warning("Ollama returned no usable highlights; trying offline DSP fallback.")
            except Exception as exc:
                logger.info("Local Ollama unavailable/failed (%s); falling back to audio peak detection.", exc)

        elif provider == "offline":
            logger.info("[Stage 2] Running offline audio peak highlight detection...")
            raw, offline_tag = detect_highlights_audio_peaks(
                transcript.wav_path,
                video_duration,
                transcript,
                config,
            )
            chosen_highlights = _validate_and_normalize_highlights(raw, video_duration, config)
            provider_used = offline_tag
            break

    # Final safety net: guarantee at least 1 highlight if video has positive duration
    if not chosen_highlights and video_duration > 0:
        fallback = _uniform_segments_fallback(video_duration, transcript, config)
        chosen_highlights = _validate_and_normalize_highlights(fallback, video_duration, config)
        provider_used = "offline:uniform_fallback"

    highlights_json = staging / "highlights.json"
    highlights_payload = {
        "provider_used": provider_used,
        "video_duration": round(video_duration, 2),
        "segments": [h.to_dict() for h in chosen_highlights],
    }
    highlights_json.write_text(
        json.dumps(highlights_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    logger.info(
        "[Stage 2] AI Director selected %d highlight(s) via [%s]:",
        len(chosen_highlights),
        provider_used,
    )
    for idx, h in enumerate(chosen_highlights, start=1):
        logger.info(
            "  #%02d | %6.1fs -> %6.1fs (%4.1fs) | %s",
            idx,
            h.start,
            h.end,
            h.duration,
            h.title,
        )

    return DirectorResult(
        highlights=chosen_highlights,
        provider_used=provider_used,
        highlights_json_path=highlights_json,
    )
