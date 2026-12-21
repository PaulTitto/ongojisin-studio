"""DIT Offload Pro — Film Industry Camera Detection, Checksum Verification & Reporting.

Brings cinema Digital Imaging Technician (DIT) reliability into Ongojisin Studio:
  - Automatic detection of cinema / mirrorless / drone / action camera cards
    (Sony M4ROOT/XDROOT, Canon, Blackmagic, Panasonic, DJI, GoPro, ARRI/RED).
  - Bit-for-bit streaming checksum verification (`SHA-256` / optional `XXHash64`)
    during offload, with optional Dual-Copy Archive backup before formatting cards.
  - Self-contained HTML DIT Offload Report (`DIT_Offload_Report_<session_id>.html`)
    with embedded contact-sheet frame thumbnails, hashes, camera roles, and dailies log.
  - Built-in `.cube` 3D LUT discovery & starter cinematic LUT generator.
"""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib
import html
import json
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.logger import get_logger
from src.utils import MediaInfo, probe_media

logger = get_logger(__name__)

CHUNK_SIZE = 1024 * 1024  # 1 MB streaming buffer for multi-GB cinema footage


class DITChecksumMismatchError(RuntimeError):
    """Raised when a copied footage file fails bit-for-bit checksum verification."""


@dataclass
class CameraCardProfile:
    """Detected camera card brand, folder layout, role, and color profile hint."""

    brand: str
    card_structure: str
    default_role: str
    suggested_color_space: str
    sidecar_count: int = 0

    @property
    def display_label(self) -> str:
        return f"{self.brand} ({self.card_structure}) • {self.default_role}"

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["display_label"] = self.display_label
        return d


@dataclass
class OffloadFileRecord:
    """Verified checksum & camera metadata for a single offloaded raw clip."""

    index: int
    source_path: Path
    dest_path: Path
    archive_path: Optional[Path]
    camera_brand: str
    camera_role: str
    file_size_bytes: int
    source_checksum: str
    dest_checksum: str
    archive_checksum: str
    checksum_algo: str
    verified: bool
    duration_sec: float = 0.0
    resolution: str = ""
    fps: float = 0.0
    video_codec: str = ""
    thumbnail_data_uri: str = ""

    def to_manifest_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "source_file": str(self.source_path),
            "dest_file": str(self.dest_path),
            "archive_file": str(self.archive_path) if self.archive_path else "",
            "camera_brand": self.camera_brand,
            "camera_role": self.camera_role,
            "file_size_bytes": self.file_size_bytes,
            "file_size_mb": round(self.file_size_bytes / (1024 * 1024), 2),
            "source_checksum": self.source_checksum,
            "dest_checksum": self.dest_checksum,
            "archive_checksum": self.archive_checksum,
            "checksum_algo": self.checksum_algo,
            "verified": self.verified,
            "duration_sec": round(self.duration_sec, 2),
            "resolution": self.resolution,
            "fps": self.fps,
            "video_codec": self.video_codec,
        }


# ---------------------------------------------------------------------------
# Camera Card Auto-Detection
# ---------------------------------------------------------------------------


def detect_camera_card(
    source_path: Path | str,
    video_files: Sequence[Path] = (),
) -> CameraCardProfile:
    """Inspect directory layout and clip naming conventions to detect pro camera cards."""
    root = Path(source_path)
    rel_paths_upper: List[str] = []
    filenames_upper: List[str] = []

    for vf in video_files:
        filenames_upper.append(vf.name.upper())
        try:
            rel_paths_upper.append(vf.relative_to(root).as_posix().upper())
        except ValueError:
            rel_paths_upper.append(vf.as_posix().upper())

    sidecar_count = 0
    if root.is_dir():
        try:
            for p in root.rglob("*"):
                if p.is_file() and p.suffix.lower() in {".xml", ".srt", ".thm", ".lrf", ".cpi"}:
                    sidecar_count += 1
        except OSError:
            pass

    def _has_dir(*parts: str) -> bool:
        if not root.is_dir():
            return False
        return (root.joinpath(*parts)).exists()

    joined_rel = "\n".join(rel_paths_upper)

    # 1. Sony Cinema Line / Alpha (FX3, FX6, FX30, A7S III, A7 IV, XDCAM)
    if (
        _has_dir("PRIVATE", "M4ROOT", "CLIP")
        or _has_dir("XDROOT", "Clip")
        or "M4ROOT/CLIP" in joined_rel
        or "XDROOT/" in joined_rel
        or any(re.match(r"^C\d{4}\.(MP4|MXF|MOV)$", n) for n in filenames_upper)
    ):
        return CameraCardProfile(
            brand="Sony Cinema / Alpha",
            card_structure="PRIVATE/M4ROOT",
            default_role="CAM_A",
            suggested_color_space="S-Log3 / S-Gamut3.Cine",
            sidecar_count=sidecar_count,
        )

    # 2. DJI Drone / Osmo Pocket / Ronin 4D
    if (
        "DCIM/DJI" in joined_rel
        or "100MEDIA" in joined_rel
        or any(n.startswith("DJI_") for n in filenames_upper)
    ):
        return CameraCardProfile(
            brand="DJI Drone / Osmo",
            card_structure="DCIM/DJI_MEDIA",
            default_role="DRONE",
            suggested_color_space="D-Log M / D-Cinelike",
            sidecar_count=sidecar_count,
        )

    # 3. GoPro Action Camera
    if (
        "GOPRO" in joined_rel
        or any(re.match(r"^(GX|GH|GOPR)\d{4,}\.MP4$", n) for n in filenames_upper)
    ):
        return CameraCardProfile(
            brand="GoPro Action",
            card_structure="DCIM/100GOPRO",
            default_role="ACTION",
            suggested_color_space="GP-Log / Flat",
            sidecar_count=sidecar_count,
        )

    # 4. Blackmagic Design (BMPCC / Cinema Camera / URSA)
    if (
        any(n.endswith(".BRAW") for n in filenames_upper)
        or "BLACKMAGIC" in joined_rel
        or any(re.match(r"^[A-Z]\d{3}_\d{8}_C\d{3}\.(MOV|BRAW)$", n) for n in filenames_upper)
    ):
        return CameraCardProfile(
            brand="Blackmagic Design",
            card_structure="BMD Reel",
            default_role="CAM_A",
            suggested_color_space="Blackmagic Film Gen 5",
            sidecar_count=sidecar_count,
        )

    # 5. Canon Cinema / EOS (C70, R5C, R6, XF-AVC)
    if (
        _has_dir("CONTENTS", "CLIPS001")
        or "CANON" in joined_rel
        or any(re.match(r"^(MVI_|AA\d{2}|A\d{3}C\d{3}).*\.(MP4|MOV|MXF)$", n) for n in filenames_upper)
    ):
        return CameraCardProfile(
            brand="Canon Cinema / EOS",
            card_structure="DCIM / CONTENTS",
            default_role="CAM_A",
            suggested_color_space="Canon Log 3",
            sidecar_count=sidecar_count,
        )

    # 6. Panasonic Lumix / Varicam
    if (
        _has_dir("PRIVATE", "PANA_GRP")
        or "PANA_GRP" in joined_rel
        or any(re.match(r"^P\d{6,}\.(MOV|MP4)$", n) for n in filenames_upper)
    ):
        return CameraCardProfile(
            brand="Panasonic Lumix",
            card_structure="PRIVATE/PANA_GRP",
            default_role="CAM_B",
            suggested_color_space="V-Log / V-Gamut",
            sidecar_count=sidecar_count,
        )

    # 7. ARRI / RED Cinema Card
    if ".RDC/" in joined_rel or any(re.match(r"^[A-Z]\d{3}R[A-Z0-9]{3}", n) for n in filenames_upper):
        return CameraCardProfile(
            brand="ARRI / RED Cinema",
            card_structure="Cinema Mag",
            default_role="CAM_A",
            suggested_color_space="LogC4 / REDWideGamutRGB",
            sidecar_count=sidecar_count,
        )

    return CameraCardProfile(
        brand="Generic Media",
        card_structure="USB / Local Folder",
        default_role="CAM_A",
        suggested_color_space="Rec.709",
        sidecar_count=sidecar_count,
    )


def classify_file_camera_role(
    file_path: Path,
    card_profile: CameraCardProfile,
) -> Tuple[str, str]:
    """Infer per-file `(camera_brand, camera_role)` for mixed multi-camera cards."""
    name = file_path.name.upper()
    path_u = file_path.as_posix().upper()

    if name.startswith("DJI_") or "DJI" in path_u:
        return ("DJI Drone / Osmo", "DRONE")
    if re.match(r"^(GX|GH|GOPR)\d{4,}", name) or "GOPRO" in path_u:
        return ("GoPro Action", "ACTION")
    if re.match(r"^C\d{4}\.(MP4|MXF|MOV)$", name) or "M4ROOT" in path_u:
        return ("Sony Cinema / Alpha", "CAM_A")
    if re.match(r"^MVI_\d+", name) or "CANON" in path_u:
        return ("Canon Cinema / EOS", "CAM_A")
    if re.match(r"^P\d{6,}\.", name) or "PANA_GRP" in path_u:
        return ("Panasonic Lumix", "CAM_B")
    if "CAM_B" in path_u or "CAMB" in name:
        return (card_profile.brand, "CAM_B")
    if "DRONE" in path_u:
        return (card_profile.brand, "DRONE")

    return (card_profile.brand, card_profile.default_role)


# ---------------------------------------------------------------------------
# Bit-for-Bit Streaming Checksum & Verified Dual-Copy Offload
# ---------------------------------------------------------------------------


def _new_hasher(requested_algo: str) -> Tuple[Any, str]:
    algo = (requested_algo or "sha256").strip().lower()
    if algo in {"xxhash", "xxhash64", "xxh64"}:
        try:
            import xxhash  # type: ignore

            return xxhash.xxh64(), "xxhash64"
        except ImportError:
            logger.debug("Optional 'xxhash' package not installed; using stdlib SHA-256.")
    return hashlib.sha256(), "sha256"


def compute_file_checksum(file_path: Path | str, algo: str = "sha256") -> Tuple[str, str]:
    """Compute streaming checksum for `file_path` and return `(hex_digest, actual_algo)`."""
    hasher, actual_algo = _new_hasher(algo)
    with Path(file_path).open("rb") as fh:
        while True:
            chunk = fh.read(CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest(), actual_algo


def _stream_copy_and_hash(
    src: Path,
    dst: Path,
    *,
    algo: str = "sha256",
    archive_dst: Optional[Path] = None,
) -> Tuple[str, str, int]:
    """Copy `src` to `dst` (and optional `archive_dst`) while hashing source bytes."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if archive_dst is not None:
        archive_dst.parent.mkdir(parents=True, exist_ok=True)

    hasher, actual_algo = _new_hasher(algo)
    total_bytes = 0

    with src.open("rb") as fin, dst.open("wb") as fout:
        farch = archive_dst.open("wb") if archive_dst is not None else None
        try:
            while True:
                chunk = fin.read(CHUNK_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
                fout.write(chunk)
                if farch is not None:
                    farch.write(chunk)
                total_bytes += len(chunk)
        finally:
            if farch is not None:
                farch.close()

    try:
        shutil.copystat(src, dst)
        if archive_dst is not None:
            shutil.copystat(src, archive_dst)
    except OSError:
        pass

    return hasher.hexdigest(), actual_algo, total_bytes


def verified_offload_copy(
    *,
    index: int,
    src: Path,
    dst: Path,
    algo: str = "sha256",
    verify: bool = True,
    archive_dst: Optional[Path] = None,
    camera_brand: str = "Generic Media",
    camera_role: str = "CAM_A",
) -> OffloadFileRecord:
    """Copy raw camera footage with bit-for-bit checksum verification (auto-retries once on mismatch)."""
    max_attempts = 2 if verify else 1
    last_src_hash = ""
    last_dst_hash = ""
    last_arch_hash = ""
    actual_algo = "sha256"
    size_bytes = 0

    for attempt in range(1, max_attempts + 1):
        last_src_hash, actual_algo, size_bytes = _stream_copy_and_hash(
            src,
            dst,
            algo=algo,
            archive_dst=archive_dst,
        )
        if not verify:
            return OffloadFileRecord(
                index=index,
                source_path=src,
                dest_path=dst,
                archive_path=archive_dst,
                camera_brand=camera_brand,
                camera_role=camera_role,
                file_size_bytes=size_bytes,
                source_checksum=last_src_hash,
                dest_checksum=last_src_hash,
                archive_checksum=last_src_hash if archive_dst else "",
                checksum_algo=actual_algo,
                verified=False,
            )

        # Read back destination(s) from disk to confirm zero write corruption
        last_dst_hash, _ = compute_file_checksum(dst, algo=actual_algo)
        arch_ok = True
        last_arch_hash = ""
        if archive_dst is not None:
            last_arch_hash, _ = compute_file_checksum(archive_dst, algo=actual_algo)
            arch_ok = last_arch_hash == last_src_hash

        if last_dst_hash == last_src_hash and arch_ok:
            return OffloadFileRecord(
                index=index,
                source_path=src,
                dest_path=dst,
                archive_path=archive_dst,
                camera_brand=camera_brand,
                camera_role=camera_role,
                file_size_bytes=size_bytes,
                source_checksum=last_src_hash,
                dest_checksum=last_dst_hash,
                archive_checksum=last_arch_hash,
                checksum_algo=actual_algo,
                verified=True,
            )

        logger.warning(
            "[DIT] Checksum mismatch on attempt %d/%d for %s (src=%s, dst=%s, arch=%s). Retrying...",
            attempt,
            max_attempts,
            src.name,
            last_src_hash[:12],
            last_dst_hash[:12],
            last_arch_hash[:12] if last_arch_hash else "-",
        )

    raise DITChecksumMismatchError(
        f"DIT checksum verification FAILED for '{src.name}': "
        f"source={last_src_hash} vs dest={last_dst_hash} (archive={last_arch_hash or 'n/a'}). "
        "DO NOT FORMAT CAMERA CARD!"
    )


# ---------------------------------------------------------------------------
# Contact-Sheet Thumbnails & DIT HTML/JSON Report Generator
# ---------------------------------------------------------------------------


def extract_thumbnail_data_uri(
    video_path: Path | str,
    ffmpeg_bin: str = "ffmpeg",
    seek_sec: float = 0.5,
) -> str:
    """Extract a compact 320px JPEG frame from `video_path` as an inline Base64 data URI."""
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{max(0.0, seek_sec):.2f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-vf",
        "scale=320:-2",
        "-q:v",
        "5",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
        )
        if proc.returncode == 0 and proc.stdout:
            b64 = base64.b64encode(proc.stdout).decode("ascii")
            return f"data:image/jpeg;base64,{b64}"
    except Exception:
        pass
    return ""


def enrich_offload_records_with_media(
    records: List[OffloadFileRecord],
    *,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
) -> None:
    """Populate duration, resolution, FPS, codec, and inline thumbnail on offload records."""
    for rec in records:
        target = rec.dest_path if rec.dest_path.exists() else rec.source_path
        if not target.exists():
            continue
        try:
            info: MediaInfo = probe_media(target, ffprobe_bin=ffprobe_bin)
            rec.duration_sec = info.duration
            rec.resolution = f"{info.width}x{info.height}"
            rec.fps = info.fps
            rec.video_codec = info.video_codec
            seek = min(1.0, max(0.0, info.duration * 0.2))
            rec.thumbnail_data_uri = extract_thumbnail_data_uri(
                target, ffmpeg_bin=ffmpeg_bin, seek_sec=seek
            )
        except Exception as exc:
            logger.debug("Skipping DIT thumbnail/probe enrichment for %s: %s", target.name, exc)


def generate_dit_offload_report(
    *,
    session_id: str,
    device_label: str,
    device_serial: str,
    source_path: Path,
    output_dir: Path,
    camera_profile: CameraCardProfile,
    offload_records: List[OffloadFileRecord],
    rendered_clips: Sequence[Dict[str, Any]] = (),
    lut_name: str = "",
    timecode_enabled: bool = False,
    watermark_text: str = "",
) -> Tuple[Path, Path]:
    """Generate a self-contained HTML DIT Offload Report + JSON manifest inside `output_dir`."""
    output_dir.mkdir(parents=True, exist_ok=True)
    html_path = output_dir / f"DIT_Offload_Report_{session_id}.html"
    manifest_path = output_dir / "dit_manifest.json"

    total_bytes = sum(r.file_size_bytes for r in offload_records)
    total_mb = total_bytes / (1024 * 1024)
    verified_count = sum(1 for r in offload_records if r.verified)
    all_verified = len(offload_records) > 0 and verified_count == len(offload_records)
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    algo_label = (offload_records[0].checksum_algo.upper() if offload_records else "SHA256")

    manifest_payload = {
        "studio": "Ongojisin Studio",
        "session_id": session_id,
        "generated_at": generated_at,
        "device_label": device_label,
        "device_serial": device_serial,
        "source_path": str(source_path),
        "camera_profile": camera_profile.to_dict(),
        "total_files": len(offload_records),
        "verified_files": verified_count,
        "all_verified": all_verified,
        "total_size_bytes": total_bytes,
        "total_size_mb": round(total_mb, 2),
        "lut_applied": lut_name,
        "timecode_burnin": timecode_enabled,
        "watermark_text": watermark_text,
        "offloaded_files": [r.to_manifest_dict() for r in offload_records],
        "rendered_clips": list(rendered_clips),
    }
    manifest_path.write_text(
        json.dumps(manifest_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    offload_rows_html: List[str] = []
    for r in offload_records:
        thumb = (
            f'<img src="{r.thumbnail_data_uri}" class="thumb" alt="thumb" />'
            if r.thumbnail_data_uri
            else '<div class="thumb-empty">NO PREVIEW</div>'
        )
        badge = (
            '<span class="badge ok">✔ VERIFIED</span>'
            if r.verified
            else '<span class="badge warn">UNVERIFIED</span>'
        )
        arch_line = (
            f'<div class="sub">Archive: {html.escape(str(r.archive_path))}</div>'
            if r.archive_path
            else ""
        )
        offload_rows_html.append(
            f"""
            <tr>
              <td>{r.index:02d}</td>
              <td>{thumb}</td>
              <td>
                <div class="fname">{html.escape(r.source_path.name)}</div>
                <div class="sub">{html.escape(r.camera_brand)} • <strong>{html.escape(r.camera_role)}</strong></div>
                {arch_line}
              </td>
              <td>{html.escape(r.resolution or '-')}<br/><span class="sub">{r.fps:.2f} fps • {html.escape(r.video_codec or '-')}</span></td>
              <td>{r.duration_sec:.1f}s<br/><span class="sub">{r.file_size_bytes / (1024 * 1024):.2f} MB</span></td>
              <td class="hash"><code>{html.escape(r.source_checksum[:24])}…</code><br/><span class="sub">{html.escape(r.checksum_algo.upper())}</span></td>
              <td>{badge}</td>
            </tr>
            """
        )

    clip_rows_html: List[str] = []
    for c in rendered_clips:
        size_mb = float(c.get("file_size_bytes", 0)) / (1024 * 1024)
        clip_rows_html.append(
            f"""
            <tr>
              <td>#{int(c.get('clip_index', 0)):02d}</td>
              <td><strong>{html.escape(str(c.get('title', '')))}</strong><div class="sub">{html.escape(str(c.get('promo_hook', '')))}</div></td>
              <td>{float(c.get('start', 0)):.1f}s – {float(c.get('end', 0)):.1f}s</td>
              <td>{html.escape(str(c.get('intro_source', '-')))}</td>
              <td>{html.escape(str(c.get('encoder_used', '-')))}</td>
              <td>{size_mb:.2f} MB</td>
            </tr>
            """
        )

    status_banner = (
        f"✅ 100% BIT-VERIFIED ({verified_count}/{len(offload_records)} files via {algo_label}) — SAFE TO FORMAT CAMERA CARD"
        if all_verified
        else f"⚠️ PARTIAL / UNVERIFIED OFFLOAD ({verified_count}/{len(offload_records)} verified) — CHECK BEFORE FORMATTING"
    )
    status_cls = "status-ok" if all_verified else "status-warn"

    report_html = f"""<!DOCTYPE html>
<html lang="id">
<head>
  <meta charset="UTF-8" />
  <title>DIT Offload Report — {html.escape(session_id)} | Ongojisin Studio</title>
  <style>
    body {{ font-family: 'Segoe UI', system-ui, sans-serif; background: #0b0c10; color: #f4f6fb; margin: 0; padding: 28px; }}
    .wrap {{ max-width: 1120px; margin: 0 auto; }}
    .hdr {{ display: flex; justify-content: space-between; align-items: flex-end; border-bottom: 2px solid #00e5d4; padding-bottom: 14px; margin-bottom: 18px; }}
    .studio {{ font-size: 22px; font-weight: 800; color: #00e5d4; letter-spacing: 0.4px; }}
    .subtitle {{ color: #94a3b8; font-size: 13px; margin-top: 3px; }}
    .meta-right {{ text-align: right; font-size: 12px; color: #cbd5e1; }}
    .banner {{ padding: 12px 16px; border-radius: 10px; font-weight: 700; font-size: 13px; margin-bottom: 18px; }}
    .status-ok {{ background: rgba(16,185,129,0.16); border: 1px solid #10b981; color: #6ee7b7; }}
    .status-warn {{ background: rgba(245,158,11,0.16); border: 1px solid #f59e0b; color: #fde68a; }}
    .grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 22px; }}
    .card {{ background: #14161d; border: 1px solid rgba(255,255,255,0.08); border-radius: 10px; padding: 12px 14px; }}
    .card-k {{ font-size: 10.5px; text-transform: uppercase; letter-spacing: 0.8px; color: #94a3b8; }}
    .card-v {{ font-size: 15px; font-weight: 700; margin-top: 4px; color: #f8fafc; }}
    h2 {{ font-size: 14px; text-transform: uppercase; letter-spacing: 0.8px; color: #00e5d4; margin: 22px 0 10px; }}
    table {{ width: 100%; border-collapse: collapse; background: #14161d; border-radius: 10px; overflow: hidden; font-size: 12px; }}
    th {{ background: #1c1f29; color: #00e5d4; text-align: left; padding: 10px; font-size: 11px; text-transform: uppercase; }}
    td {{ padding: 10px; border-top: 1px solid rgba(255,255,255,0.06); vertical-align: middle; }}
    .thumb {{ width: 112px; height: 63px; object-fit: cover; border-radius: 6px; border: 1px solid rgba(255,255,255,0.14); }}
    .thumb-empty {{ width: 112px; height: 63px; border-radius: 6px; background: #0e1016; color: #64748b; font-size: 9px; display: grid; place-items: center; }}
    .fname {{ font-weight: 700; color: #f8fafc; }}
    .sub {{ color: #94a3b8; font-size: 11px; margin-top: 2px; }}
    .hash code {{ font-family: Consolas, monospace; font-size: 11px; color: #38bdf8; }}
    .badge {{ display: inline-block; padding: 3px 8px; border-radius: 999px; font-size: 10.5px; font-weight: 700; }}
    .badge.ok {{ background: rgba(16,185,129,0.18); color: #6ee7b7; }}
    .badge.warn {{ background: rgba(245,158,11,0.18); color: #fcd34d; }}
    .footer {{ margin-top: 24px; color: #64748b; font-size: 11px; text-align: center; }}
    @media print {{
      body {{ background: #ffffff; color: #111827; }}
      .card, table {{ background: #ffffff; border: 1px solid #cbd5e1; }}
      th {{ background: #f1f5f9; color: #0f172a; }}
      td {{ border-top: 1px solid #e2e8f0; }}
      .studio, h2 {{ color: #0f172a; }}
      .fname, .card-v {{ color: #0f172a; }}
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="hdr">
      <div>
        <div class="studio">🎬 ONGOJISIN STUDIO — DIT OFFLOAD REPORT</div>
        <div class="subtitle">Automated Cinema Offload, Checksum Verification &amp; Dailies Log</div>
      </div>
      <div class="meta-right">
        <div><strong>Session:</strong> {html.escape(session_id)}</div>
        <div><strong>Generated:</strong> {html.escape(generated_at)}</div>
      </div>
    </div>

    <div class="banner {status_cls}">{html.escape(status_banner)}</div>

    <div class="grid">
      <div class="card">
        <div class="card-k">Camera Card Profile</div>
        <div class="card-v">{html.escape(camera_profile.brand)}</div>
        <div class="sub">{html.escape(camera_profile.card_structure)} • {html.escape(camera_profile.suggested_color_space)}</div>
      </div>
      <div class="card">
        <div class="card-k">Drive / Serial</div>
        <div class="card-v">{html.escape(device_label)}</div>
        <div class="sub">Serial: {html.escape(device_serial)}</div>
      </div>
      <div class="card">
        <div class="card-k">Raw Footage Offloaded</div>
        <div class="card-v">{len(offload_records)} File • {total_mb:.2f} MB</div>
        <div class="sub">Sidecar Metadata: {camera_profile.sidecar_count} file(s)</div>
      </div>
      <div class="card">
        <div class="card-k">Dailies Color &amp; Security</div>
        <div class="card-v">{html.escape(lut_name or 'Rec.709 Direct')}</div>
        <div class="sub">TC Burn-In: {'ON' if timecode_enabled else 'OFF'} • Watermark: {'ON' if watermark_text else 'OFF'}</div>
      </div>
    </div>

    <h2>1. Contact Sheet &amp; Verified Checksums (Raw Camera Media)</h2>
    <table>
      <thead>
        <tr>
          <th>#</th>
          <th>Preview</th>
          <th>Clip &amp; Camera Role</th>
          <th>Specs</th>
          <th>Dur / Size</th>
          <th>Checksum ({html.escape(algo_label)})</th>
          <th>Integrity</th>
        </tr>
      </thead>
      <tbody>
        {''.join(offload_rows_html) or '<tr><td colspan="7">No raw files recorded.</td></tr>'}
      </tbody>
    </table>

    <h2>2. Rendered Dailies &amp; Promo Clips (.MOV)</h2>
    <table>
      <thead>
        <tr>
          <th>Clip</th>
          <th>Title &amp; Promo Hook</th>
          <th>Timestamp</th>
          <th>Intro</th>
          <th>Encoder</th>
          <th>Size</th>
        </tr>
      </thead>
      <tbody>
        {''.join(clip_rows_html) or '<tr><td colspan="6">No rendered clips recorded.</td></tr>'}
      </tbody>
    </table>

    <div class="footer">Generated automatically by Ongojisin Studio DIT Offload Pro • Print or Save as PDF (Ctrl+P)</div>
  </div>
</body>
</html>
"""
    html_path.write_text(report_html, encoding="utf-8")
    logger.info("[DIT] Generated DIT Offload Report -> %s", html_path.name)
    return html_path, manifest_path


# ---------------------------------------------------------------------------
# .cube 3D LUT Discovery & Starter Cinematic LUT Generator
# ---------------------------------------------------------------------------


def list_available_luts(luts_dir: Path) -> List[Path]:
    """List all `.cube` 3D LUT files inside `./assets/luts/`."""
    if not luts_dir.exists():
        return []
    return sorted(
        (p for p in luts_dir.iterdir() if p.is_file() and p.suffix.lower() == ".cube"),
        key=lambda p: p.name.lower(),
    )


def ensure_starter_cinematic_lut(luts_dir: Path) -> Path:
    """Create a valid built-in 17x17x17 cinematic Rec.709 `.cube` 3D LUT if `luts_dir` is empty."""
    luts_dir.mkdir(parents=True, exist_ok=True)
    target = luts_dir / "Ongojisin_Rec709_Cinematic.cube"
    if target.exists() and target.stat().st_size > 1000:
        return target

    size = 17
    lines = [
        'TITLE "Ongojisin Studio Rec709 Cinematic"',
        f"LUT_3D_SIZE {size}",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
    ]
    # Subtle filmic S-curve + warm highlights / cool teal shadows
    for b_i in range(size):
        b = b_i / float(size - 1)
        for g_i in range(size):
            g = g_i / float(size - 1)
            for r_i in range(size):
                r = r_i / float(size - 1)
                # Gentle S-curve contrast
                def _scurve(x: float) -> float:
                    return max(0.0, min(1.0, x + 0.06 * (x * (1.0 - x) * (2.0 * x - 1.0))))

                rr = _scurve(r)
                gg = _scurve(g)
                bb = _scurve(b)
                luma = 0.2126 * rr + 0.7152 * gg + 0.0722 * bb
                # Warm push in highlights, cool teal push in shadows
                rr = max(0.0, min(1.0, rr + 0.035 * luma - 0.015 * (1.0 - luma)))
                gg = max(0.0, min(1.0, gg + 0.010 * (1.0 - luma)))
                bb = max(0.0, min(1.0, bb + 0.030 * (1.0 - luma) - 0.015 * luma))
                lines.append(f"{rr:.6f} {gg:.6f} {bb:.6f}")

    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target
