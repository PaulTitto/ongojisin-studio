"""Stage 5: Automated Production Delivery & Notifications (Director / Client).

Pure-stdlib implementation (zero extra dependencies) supporting:
  1. Auto-Sync to local Google Drive Desktop / OneDrive / Dropbox / NAS folder.
  2. Telegram Bot API (summary text + optional DIT HTML Report document attachment).
  3. Webhook URL (auto-detects Discord Rich Embed, Slack, or Generic JSON / n8n / Make).
  4. WhatsApp delivery via Fonnte Gateway API (`https://api.fonnte.com/send`).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import shutil
from typing import Any, Dict, List, Optional, Sequence
import urllib.error
import urllib.parse
import urllib.request
import uuid

from src.config import AppConfig
from src.logger import get_logger

logger = get_logger(__name__)


@dataclass
class ChannelResult:
    channel: str
    ok: bool
    detail: str


@dataclass
class DeliveryReport:
    cloud_sync_path: str = ""
    channels: List[ChannelResult] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cloud_sync_path": self.cloud_sync_path,
            "channels": [asdict(c) for c in self.channels],
        }


def build_production_summary_message(
    *,
    session_id: str,
    device_label: str,
    camera_profile_label: str,
    raw_count: int,
    verified_count: int,
    clips: Sequence[Dict[str, Any]],
    output_dir: Path | str,
    cloud_sync_path: str = "",
    lut_name: str = "",
    timecode_enabled: bool = False,
    watermark_enabled: bool = False,
    elapsed_seconds: float = 0.0,
) -> str:
    """Format a crisp studio production report ready for Telegram, WhatsApp, Discord, or Slack."""
    dit_badge = (
        f"VERIFIED ({verified_count}/{raw_count} SHA-256 — Aman format kartu)"
        if raw_count > 0 and verified_count == raw_count
        else f"{verified_count}/{raw_count} terverifikasi"
    )
    lines = [
        "🎬 ONGOJISIN STUDIO — PRODUKSI SELESAI",
        f"Sesi       : {session_id}",
        f"Kamera     : {camera_profile_label or device_label}",
        f"DIT Check  : {dit_badge}",
        f"Color/Sec  : LUT={lut_name or 'Off'} | TC={'ON' if timecode_enabled else 'OFF'} | WM={'ON' if watermark_enabled else 'OFF'}",
        f"Waktu      : {elapsed_seconds:.1f} detik",
        "",
        f"🎞️ Klip .MOV Siap Tayang ({len(clips)}):",
    ]
    for c in clips:
        idx = int(c.get("clip_index", 0))
        title = str(c.get("title", "Clip"))
        start = float(c.get("start", 0.0))
        end = float(c.get("end", 0.0))
        size_mb = float(c.get("file_size_bytes", 0)) / (1024 * 1024)
        lines.append(f"  {idx:02d}. {title} ({start:.0f}s–{end:.0f}s • {size_mb:.1f} MB)")

    lines.append("")
    lines.append(f"📂 Output Lokal : {output_dir}")
    if cloud_sync_path:
        lines.append(f"☁️ Cloud / NAS  : {cloud_sync_path}")
    return "\n".join(lines)


def sync_to_cloud_folder(
    *,
    session_id: str,
    source_output_dir: Path,
    cloud_sync_root: str,
) -> Optional[Path]:
    """Copy rendered `.mov` files and DIT Offload Report into a local Google Drive / NAS sync folder."""
    if not cloud_sync_root or not cloud_sync_root.strip():
        return None
    root = Path(cloud_sync_root.strip())
    dest_dir = root / session_id
    dest_dir.mkdir(parents=True, exist_ok=True)

    copied = 0
    for item in source_output_dir.iterdir():
        if item.is_file():
            shutil.copy2(item, dest_dir / item.name)
            copied += 1
    logger.info("[Delivery] Synced %d file(s) to Cloud/NAS folder -> %s", copied, dest_dir)
    return dest_dir


def _http_post_json(
    url: str,
    payload: Dict[str, Any],
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 20,
) -> Tuple[int, str]:
    req_headers = {"Content-Type": "application/json", "User-Agent": "OngojisinStudio/2.0"}
    if headers:
        req_headers.update(headers)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return int(resp.status), resp.read().decode("utf-8", errors="replace")


def _http_post_multipart_file(
    url: str,
    fields: Dict[str, str],
    file_field: str,
    file_path: Path,
    *,
    timeout: int = 30,
) -> Tuple[int, str]:
    boundary = f"----OngojisinBoundary{uuid.uuid4().hex}"
    chunks: List[bytes] = []

    for k, v in fields.items():
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
        chunks.append(f"{v}\r\n".encode("utf-8"))

    file_bytes = file_path.read_bytes()
    chunks.append(f"--{boundary}\r\n".encode("utf-8"))
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{file_path.name}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
    )
    chunks.append(file_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))

    body = b"".join(chunks)
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": "OngojisinStudio/2.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return int(resp.status), resp.read().decode("utf-8", errors="replace")


def send_telegram_notification(
    *,
    bot_token: str,
    chat_id: str,
    message: str,
    report_html_path: Optional[Path] = None,
    send_report: bool = True,
) -> ChannelResult:
    """Send production summary (and optional DIT Offload Report HTML) to a Telegram chat/group."""
    if not bot_token or not chat_id:
        return ChannelResult("telegram", False, "Token atau Chat ID belum diisi")
    try:
        msg_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        status, _ = _http_post_json(
            msg_url,
            {"chat_id": chat_id, "text": message},
        )
        detail = f"Pesan terkirim (HTTP {status})"

        if send_report and report_html_path and report_html_path.exists():
            doc_url = f"https://api.telegram.org/bot{bot_token}/sendDocument"
            _http_post_multipart_file(
                doc_url,
                fields={"chat_id": chat_id, "caption": f"📄 DIT Offload Report — {report_html_path.name}"},
                file_field="document",
                file_path=report_html_path,
            )
            detail += " + lampiran DIT Report"

        logger.info("[Delivery] Telegram notification sent: %s", detail)
        return ChannelResult("telegram", True, detail)
    except Exception as exc:
        logger.warning("[Delivery] Telegram notification failed: %s", exc)
        return ChannelResult("telegram", False, str(exc))


def send_webhook_notification(
    *,
    webhook_url: str,
    message: str,
    session_payload: Dict[str, Any],
) -> ChannelResult:
    """Send notification to Discord, Slack, n8n, Make, or any generic JSON webhook."""
    if not webhook_url or not webhook_url.strip():
        return ChannelResult("webhook", False, "Webhook URL kosong")
    url = webhook_url.strip()
    try:
        lower = url.lower()
        if "discord.com/api/webhooks" in lower or "discordapp.com/api/webhooks" in lower:
            payload: Dict[str, Any] = {
                "username": "Ongojisin Studio DIT",
                "embeds": [
                    {
                        "title": f"🎬 Produksi Selesai — {session_payload.get('session_id', 'Studio')}",
                        "description": message[:3900],
                        "color": 58836,  # #00E5D4 cyan
                    }
                ],
            }
        elif "hooks.slack.com" in lower:
            payload = {"text": message}
        else:
            payload = {
                "studio": "Ongojisin Studio",
                "message": message,
                **session_payload,
            }
        status, _ = _http_post_json(url, payload)
        logger.info("[Delivery] Webhook delivered (HTTP %d)", status)
        return ChannelResult("webhook", True, f"Terkirim (HTTP {status})")
    except Exception as exc:
        logger.warning("[Delivery] Webhook delivery failed: %s", exc)
        return ChannelResult("webhook", False, str(exc))


def send_whatsapp_fonnte(
    *,
    token: str,
    target: str,
    message: str,
) -> ChannelResult:
    """Send WhatsApp summary via Fonnte API (`https://api.fonnte.com/send`)."""
    if not token or not target:
        return ChannelResult("whatsapp", False, "Token atau target WhatsApp belum diisi")
    try:
        encoded = urllib.parse.urlencode({"target": target, "message": message}).encode("utf-8")
        req = urllib.request.Request(
            "https://api.fonnte.com/send",
            data=encoded,
            headers={
                "Authorization": token.strip(),
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "OngojisinStudio/2.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            status = int(resp.status)
        logger.info("[Delivery] WhatsApp (Fonnte) notification sent (HTTP %d)", status)
        return ChannelResult("whatsapp", True, f"Terkirim ke {target} (HTTP {status})")
    except Exception as exc:
        logger.warning("[Delivery] WhatsApp (Fonnte) delivery failed: %s", exc)
        return ChannelResult("whatsapp", False, str(exc))


def deliver_session_outputs(
    *,
    config: AppConfig,
    session_id: str,
    device_label: str,
    camera_profile_label: str,
    raw_count: int,
    verified_count: int,
    clips: Sequence[Dict[str, Any]],
    output_dir: Path,
    dit_report_path: Optional[Path] = None,
    lut_name: str = "",
    elapsed_seconds: float = 0.0,
) -> DeliveryReport:
    """Execute all configured Stage 5 delivery & notification channels without failing the pipeline."""
    report = DeliveryReport()

    # 1. Auto-Sync to local Cloud / NAS folder
    if config.cloud_sync_dir.strip():
        try:
            synced = sync_to_cloud_folder(
                session_id=session_id,
                source_output_dir=output_dir,
                cloud_sync_root=config.cloud_sync_dir,
            )
            if synced:
                report.cloud_sync_path = str(synced)
                report.channels.append(
                    ChannelResult("cloud_sync", True, f"Tersinkron ke {synced}")
                )
        except Exception as exc:
            logger.warning("[Delivery] Cloud/NAS sync failed: %s", exc)
            report.channels.append(ChannelResult("cloud_sync", False, str(exc)))

    summary_text = build_production_summary_message(
        session_id=session_id,
        device_label=device_label,
        camera_profile_label=camera_profile_label,
        raw_count=raw_count,
        verified_count=verified_count,
        clips=clips,
        output_dir=output_dir,
        cloud_sync_path=report.cloud_sync_path,
        lut_name=lut_name,
        timecode_enabled=config.enable_timecode_burnin,
        watermark_enabled=config.enable_watermark,
        elapsed_seconds=elapsed_seconds,
    )

    # 2. Telegram Bot
    if config.telegram_bot_token.strip() and config.telegram_chat_id.strip():
        report.channels.append(
            send_telegram_notification(
                bot_token=config.telegram_bot_token.strip(),
                chat_id=config.telegram_chat_id.strip(),
                message=summary_text,
                report_html_path=dit_report_path,
                send_report=config.telegram_send_report,
            )
        )

    # 3. Discord / Slack / Generic Webhook
    if config.webhook_url.strip():
        report.channels.append(
            send_webhook_notification(
                webhook_url=config.webhook_url.strip(),
                message=summary_text,
                session_payload={
                    "session_id": session_id,
                    "camera_profile": camera_profile_label,
                    "raw_count": raw_count,
                    "verified_count": verified_count,
                    "clip_count": len(clips),
                    "output_dir": str(output_dir),
                    "cloud_sync_path": report.cloud_sync_path,
                    "clips": list(clips),
                },
            )
        )

    # 4. WhatsApp via Fonnte
    if config.whatsapp_fonnte_token.strip() and config.whatsapp_target.strip():
        report.channels.append(
            send_whatsapp_fonnte(
                token=config.whatsapp_fonnte_token.strip(),
                target=config.whatsapp_target.strip(),
                message=summary_text,
            )
        )

    return report


def send_test_notification(config: AppConfig) -> DeliveryReport:
    """Trigger a quick test message on every configured delivery channel from the UI."""
    report = DeliveryReport()
    test_msg = (
        "🎬 ONGOJISIN STUDIO — TEST NOTIFIKASI\n"
        "Koneksi notifikasi otomatis untuk sutradara & klien berhasil terhubung!\n"
        "Setiap kali kartu kamera/flashdisk selesai diproduksi, laporan DIT & daftar klip .mov akan dikirim otomatis ke sini."
    )

    if config.cloud_sync_dir.strip():
        p = Path(config.cloud_sync_dir.strip())
        ok = p.exists() and p.is_dir()
        report.channels.append(
            ChannelResult(
                "cloud_sync",
                ok,
                f"Folder sync siap: {p}" if ok else f"Folder tidak ditemukan: {p}",
            )
        )

    if config.telegram_bot_token.strip() and config.telegram_chat_id.strip():
        report.channels.append(
            send_telegram_notification(
                bot_token=config.telegram_bot_token.strip(),
                chat_id=config.telegram_chat_id.strip(),
                message=test_msg,
                send_report=False,
            )
        )

    if config.webhook_url.strip():
        report.channels.append(
            send_webhook_notification(
                webhook_url=config.webhook_url.strip(),
                message=test_msg,
                session_payload={"session_id": "TEST_PING", "status": "ok"},
            )
        )

    if config.whatsapp_fonnte_token.strip() and config.whatsapp_target.strip():
        report.channels.append(
            send_whatsapp_fonnte(
                token=config.whatsapp_fonnte_token.strip(),
                target=config.whatsapp_target.strip(),
                message=test_msg,
            )
        )

    return report
