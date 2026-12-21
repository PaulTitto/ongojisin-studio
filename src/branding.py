"""Stage 3: Auto-Branding (Nano Banana Overlay + Google Veo Motion Intro).

Handles:
  - Resolving static/frame overlays from `./assets/overlay.png` (supports both
    transparent PNG alpha channels and `#00FF00` green-screen chromakey).
  - Optional `generate_veo_intro()` via the official Google GenAI SDK (`google-genai`)
    to generate an 8-second promotional motion intro from a clip's `promo_hook`.
  - Seamless offline/fallback resolution to `./assets/intro.mp4` (or `.mov`).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import time
from typing import Dict, Optional

from src.config import AppConfig
from src.logger import get_logger
from src.utils import sanitize_filename

logger = get_logger(__name__)


@dataclass
class BrandingPlan:
    """Resolved branding, color LUT, and dailies security plan for a rendered clip."""

    intro_path: Optional[Path]
    intro_source: str  # "veo" | "default_asset" | "none"
    overlay_path: Optional[Path]
    use_chromakey: bool
    chromakey_color: str
    chromakey_similarity: float
    chromakey_blend: float
    lut_path: Optional[Path] = None
    lut_interp: str = "tetrahedral"
    enable_timecode_burnin: bool = False
    timecode_position: str = "bottom_center"
    enable_watermark: bool = False
    watermark_text: str = ""
    watermark_opacity: float = 0.28
    watermark_position: str = "center"


def resolve_overlay_asset(config: AppConfig) -> Optional[Path]:
    """Locate the configured overlay image in `./assets/`."""
    candidates = [
        config.overlay_image_path,
        config.assets_dir / "overlay.png",
        config.assets_dir / "overlay_greenscreen.png",
        config.assets_dir / "overlay.webp",
    ]
    for candidate in candidates:
        if candidate and candidate.exists() and candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None


def resolve_default_intro(config: AppConfig) -> Optional[Path]:
    """Locate the default offline intro clip (`intro.mp4` or `intro.mov`) in `./assets/`."""
    candidates = [
        config.default_intro_path,
        config.assets_dir / "intro.mp4",
        config.assets_dir / "intro.mov",
    ]
    for candidate in candidates:
        if candidate and candidate.exists() and candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None


def resolve_lut_asset(config: AppConfig) -> Optional[Path]:
    """Locate the active `.cube` 3D LUT when `enable_lut` is enabled."""
    if not config.enable_lut:
        return None
    if config.lut_path and config.lut_path.strip():
        candidate = config.resolve_path(config.lut_path.strip())
        if candidate.exists() and candidate.is_file() and candidate.suffix.lower() == ".cube":
            return candidate
    # Fallback to first `.cube` file inside `./assets/luts/`
    if config.luts_dir.exists():
        for item in sorted(config.luts_dir.iterdir(), key=lambda p: p.name.lower()):
            if item.is_file() and item.suffix.lower() == ".cube" and item.stat().st_size > 0:
                return item
    return None


def detect_overlay_needs_chromakey(overlay_path: Path, mode: str = "auto") -> bool:
    """Determine whether an overlay PNG uses a `#00FF00` green screen instead of PNG alpha.

    - `mode="true"`  -> always apply chromakey.
    - `mode="false"` -> never apply chromakey (treat as transparent PNG).
    - `mode="auto"`  -> inspect pixels via Pillow: if the image has real transparency,
                        use alpha directly; otherwise check if green `#00FF00` regions dominate.
    """
    normalized = mode.strip().lower()
    if normalized in {"true", "1", "yes", "on"}:
        return True
    if normalized in {"false", "0", "no", "off"}:
        return False

    try:
        from PIL import Image  # type: ignore

        with Image.open(overlay_path) as img:
            rgba = img.convert("RGBA")
            # Downsample for fast inspection on 4K overlays
            rgba.thumbnail((160, 160))
            pixels = list(rgba.getdata())
            total = len(pixels)
            if total == 0:
                return False

            transparent_count = sum(1 for (_, _, _, a) in pixels if a < 245)
            # If more than 5% of the image already has transparency, prefer native PNG alpha
            if (transparent_count / float(total)) > 0.05:
                return False

            # Otherwise check for bright green-screen pixels (near #00FF00)
            green_count = sum(
                1 for (r, g, b, _a) in pixels if g >= 180 and r <= 110 and b <= 110
            )
            return (green_count / float(total)) >= 0.10
    except ImportError:
        logger.debug("Pillow not installed; inferring chromakey from filename.")
        lower_name = overlay_path.name.lower()
        return "green" in lower_name or "chroma" in lower_name
    except Exception as exc:
        logger.debug("Overlay inspection failed (%s); defaulting chromakey=False.", exc)
        return False


def _build_veo_prompt(promo_hook: str, clip_title: str = "") -> str:
    """Turn a highlight `promo_hook` into a cinematic 8-second motion intro prompt for Google Veo."""
    topic_hint = f"Theme: {clip_title}. " if clip_title else ""
    clean_hook = promo_hook.strip().replace('"', "'")
    return (
        "Cinematic high-energy 8-second broadcast intro bumper for a modern video studio. "
        f"{topic_hint}"
        f"Visual story inspired by: {clean_hook}. "
        "Dynamic sweeping camera motion, sleek volumetric neon rim lighting, crisp studio depth of field, "
        "energetic visual momentum building to a clean transition flash at the end. "
        "Ultra-clean 16:9 composition, vibrant colors, no distorted text, no watermarks."
    )


def generate_veo_intro(
    promo_hook: str,
    output_path: Path | str,
    config: AppConfig,
    *,
    clip_title: str = "",
    aspect_ratio: Optional[str] = None,
) -> Optional[Path]:
    """Generate an 8-second promotional intro clip via Google Veo (`google-genai` SDK).

    Returns the saved video `Path` on success, or `None` if Veo is disabled, offline,
    missing an API key, or encounters an API/network error (allowing clean fallback to
    `./assets/intro.mp4`).
    """
    if not config.enable_veo_intro:
        logger.debug("Veo intro generation disabled (ENABLE_VEO_INTRO=false).")
        return None
    if config.ai_provider.lower() == "offline":
        logger.info("[Stage 3] Offline mode active; skipping Veo intro generation.")
        return None
    if not config.gemini_api_key:
        logger.info(
            "[Stage 3] GEMINI_API_KEY not set; skipping Veo intro generation and using local asset."
        )
        return None

    try:
        from google import genai  # type: ignore
        from google.genai import types  # type: ignore
    except ImportError:
        logger.warning(
            "[Stage 3] 'google-genai' SDK is not installed; falling back to default local intro."
        )
        return None

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    veo_prompt = _build_veo_prompt(promo_hook, clip_title=clip_title)
    target_ar = aspect_ratio or config.veo_aspect_ratio
    logger.info(
        "[Stage 3] Requesting %ds promotional intro from Google Veo (%s, aspect=%s)...",
        config.veo_duration_seconds,
        config.veo_model,
        target_ar,
    )

    try:
        client = genai.Client(api_key=config.gemini_api_key)
        gen_config = types.GenerateVideosConfig(
            number_of_videos=1,
            duration_seconds=config.veo_duration_seconds,
            aspect_ratio=target_ar,
        )
        try:
            operation = client.models.generate_videos(
                model=config.veo_model,
                prompt=veo_prompt,
                config=gen_config,
            )
        except Exception as first_err:
            # Some Veo preview/GA model variants disallow explicit duration_seconds
            logger.debug(
                "Veo request with duration_seconds failed (%s); retrying with model default duration.",
                first_err,
            )
            fallback_config = types.GenerateVideosConfig(
                number_of_videos=1,
                aspect_ratio=target_ar,
            )
            operation = client.models.generate_videos(
                model=config.veo_model,
                prompt=veo_prompt,
                config=fallback_config,
            )

        deadline = time.monotonic() + config.veo_timeout_seconds
        while not getattr(operation, "done", False):
            if time.monotonic() >= deadline:
                logger.warning(
                    "[Stage 3] Veo generation timed out after %ds; falling back to default intro.",
                    config.veo_timeout_seconds,
                )
                return None
            logger.info(
                "[Stage 3] Waiting for Google Veo render (polling every %ds)...",
                config.veo_poll_interval,
            )
            time.sleep(config.veo_poll_interval)
            operation = client.operations.get(operation)

        if getattr(operation, "error", None):
            logger.warning(
                "[Stage 3] Google Veo returned operation error: %s",
                operation.error,
            )
            return None

        response = getattr(operation, "response", None) or getattr(operation, "result", None)
        generated_videos = getattr(response, "generated_videos", None) if response else None
        if not generated_videos:
            logger.warning("[Stage 3] Google Veo returned no video outputs; using fallback intro.")
            return None

        video_obj = generated_videos[0].video
        if getattr(video_obj, "video_bytes", None):
            out_path.write_bytes(video_obj.video_bytes)
        else:
            client.files.download(file=video_obj)
            video_obj.save(str(out_path))

        if out_path.exists() and out_path.stat().st_size > 0:
            logger.info("[Stage 3] Google Veo intro saved successfully: %s", out_path.name)
            return out_path

        logger.warning("[Stage 3] Downloaded Veo intro was empty; using fallback intro.")
        return None
    except Exception as exc:
        logger.warning(
            "[Stage 3] Google Veo intro generation failed (%s). Falling back to default local intro.",
            exc,
        )
        return None


class BrandingManager:
    """Resolves Nano Banana overlay and Google Veo / fallback intro clips across a session."""

    def __init__(self, config: AppConfig, session_staging_dir: Path) -> None:
        self.config = config
        self.session_staging_dir = Path(session_staging_dir)
        self.veo_cache_dir = self.session_staging_dir / "veo_intros"

        self.overlay_path = resolve_overlay_asset(config)
        self.use_chromakey = (
            detect_overlay_needs_chromakey(self.overlay_path, config.overlay_chromakey)
            if self.overlay_path
            else False
        )
        self.default_intro_path = resolve_default_intro(config)
        self.lut_path = resolve_lut_asset(config)
        self._session_veo_intro: Optional[Path] = None
        self._session_veo_attempted: bool = False
        self._clip_veo_cache: Dict[int, Optional[Path]] = {}

        if self.overlay_path:
            logger.info(
                "[Stage 3] Overlay ready: %s (chromakey=%s, color=%s)",
                self.overlay_path.name,
                self.use_chromakey,
                config.overlay_chromakey_color if self.use_chromakey else "alpha",
            )
        else:
            logger.warning(
                "[Stage 3] No overlay found at %s. Clips will render without frame overlay.",
                config.overlay_image_path,
            )

        if self.default_intro_path:
            logger.info("[Stage 3] Default intro asset ready: %s", self.default_intro_path.name)
        else:
            logger.info(
                "[Stage 3] No default intro found in %s (add intro.mp4 or enable Veo).",
                config.assets_dir,
            )

        if self.lut_path:
            logger.info("[Stage 3 / DIT] 3D LUT active: %s (interp=%s)", self.lut_path.name, config.lut_interp)
        if config.enable_timecode_burnin:
            logger.info("[Stage 3 / DIT] Timecode burn-in enabled (pos=%s)", config.timecode_position)
        if config.enable_watermark and config.watermark_text:
            logger.info("[Stage 3 / DIT] Dailies watermark enabled (%r, opacity=%.2f)", config.watermark_text, config.watermark_opacity)

    def resolve_for_clip(
        self,
        clip_index: int,
        clip_title: str,
        promo_hook: str,
        *,
        aspect_ratio: Optional[str] = None,
    ) -> BrandingPlan:
        """Return the resolved `BrandingPlan` (intro + overlay) for a given highlight clip."""
        intro_path: Optional[Path] = None
        intro_source = "none"

        if self.config.enable_veo_intro:
            if self.config.veo_per_clip:
                if clip_index not in self._clip_veo_cache:
                    slug = sanitize_filename(clip_title, max_length=32)
                    veo_target = self.veo_cache_dir / f"veo_intro_{clip_index:02d}_{slug}.mp4"
                    self._clip_veo_cache[clip_index] = generate_veo_intro(
                        promo_hook=promo_hook,
                        output_path=veo_target,
                        config=self.config,
                        clip_title=clip_title,
                        aspect_ratio=aspect_ratio,
                    )
                intro_path = self._clip_veo_cache[clip_index]
            else:
                if not self._session_veo_attempted:
                    self._session_veo_attempted = True
                    veo_target = self.veo_cache_dir / "veo_session_intro.mp4"
                    self._session_veo_intro = generate_veo_intro(
                        promo_hook=promo_hook,
                        output_path=veo_target,
                        config=self.config,
                        clip_title=clip_title,
                        aspect_ratio=aspect_ratio,
                    )
                intro_path = self._session_veo_intro

            if intro_path is not None:
                intro_source = "veo"

        if intro_path is None and self.default_intro_path is not None:
            intro_path = self.default_intro_path
            intro_source = "default_asset"

        return BrandingPlan(
            intro_path=intro_path,
            intro_source=intro_source,
            overlay_path=self.overlay_path,
            use_chromakey=self.use_chromakey,
            chromakey_color=self.config.overlay_chromakey_color,
            chromakey_similarity=self.config.overlay_chromakey_similarity,
            chromakey_blend=self.config.overlay_chromakey_blend,
            lut_path=self.lut_path,
            lut_interp=self.config.lut_interp,
            enable_timecode_burnin=self.config.enable_timecode_burnin,
            timecode_position=self.config.timecode_position,
            enable_watermark=self.config.enable_watermark,
            watermark_text=self.config.watermark_text,
            watermark_opacity=self.config.watermark_opacity,
            watermark_position=self.config.watermark_position,
        )
