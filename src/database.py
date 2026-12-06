"""SQLite history database (`history.db`) for Ongojisin Studio.

Prevents duplicate processing of already-ingested USB drives and tracks
every pipeline session and rendered `.mov` clip.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Dict, Iterator, List, Optional


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class SessionRecord:
    session_id: str
    fingerprint: str
    device_serial: str
    device_label: str
    source_path: str
    status: str
    video_count: int
    clip_count: int
    ai_provider_used: str
    encoder_used: str
    created_at: str
    completed_at: Optional[str]
    error_message: Optional[str]


class HistoryDB:
    """Thread-safe SQLite store for USB deduplication and session telemetry."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id       TEXT PRIMARY KEY,
                    fingerprint      TEXT NOT NULL,
                    device_serial    TEXT NOT NULL,
                    device_label     TEXT NOT NULL,
                    source_path      TEXT NOT NULL,
                    status           TEXT NOT NULL DEFAULT 'running',
                    video_count      INTEGER NOT NULL DEFAULT 0,
                    clip_count       INTEGER NOT NULL DEFAULT 0,
                    ai_provider_used TEXT NOT NULL DEFAULT '',
                    encoder_used     TEXT NOT NULL DEFAULT '',
                    created_at       TEXT NOT NULL,
                    completed_at     TEXT,
                    error_message    TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_sessions_fingerprint
                    ON sessions(fingerprint);
                CREATE INDEX IF NOT EXISTS idx_sessions_serial
                    ON sessions(device_serial);
                CREATE INDEX IF NOT EXISTS idx_sessions_status
                    ON sessions(status);

                CREATE TABLE IF NOT EXISTS clips (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id       TEXT NOT NULL,
                    clip_index       INTEGER NOT NULL,
                    title            TEXT NOT NULL,
                    start_sec        REAL NOT NULL,
                    end_sec          REAL NOT NULL,
                    promo_hook       TEXT NOT NULL DEFAULT '',
                    intro_source     TEXT NOT NULL DEFAULT '',
                    output_path      TEXT NOT NULL,
                    file_size_bytes  INTEGER NOT NULL DEFAULT 0,
                    status           TEXT NOT NULL DEFAULT 'completed',
                    created_at       TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_clips_session
                    ON clips(session_id);
                """
            )

    def is_processed(
        self,
        fingerprint: str,
        device_serial: str = "",
        dedupe_mode: str = "content_and_serial",
    ) -> bool:
        """Check whether a USB drive (or exact content snapshot) was already completed/running."""
        with self._connect() as conn:
            if dedupe_mode == "serial_only" and device_serial:
                row = conn.execute(
                    """
                    SELECT session_id FROM sessions
                    WHERE device_serial = ? AND status IN ('completed', 'running')
                    LIMIT 1
                    """,
                    (device_serial,),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT session_id FROM sessions
                    WHERE fingerprint = ? AND status IN ('completed', 'running')
                    LIMIT 1
                    """,
                    (fingerprint,),
                ).fetchone()
            return row is not None

    def create_session(
        self,
        session_id: str,
        fingerprint: str,
        device_serial: str,
        device_label: str,
        source_path: str,
        video_count: int = 0,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, fingerprint, device_serial, device_label,
                    source_path, status, video_count, created_at
                )
                VALUES (?, ?, ?, ?, ?, 'running', ?, ?)
                """,
                (
                    session_id,
                    fingerprint,
                    device_serial,
                    device_label,
                    source_path,
                    video_count,
                    _utc_now_iso(),
                ),
            )

    def update_session_progress(
        self,
        session_id: str,
        *,
        video_count: Optional[int] = None,
        ai_provider_used: Optional[str] = None,
        encoder_used: Optional[str] = None,
    ) -> None:
        updates = []
        params: List[object] = []
        if video_count is not None:
            updates.append("video_count = ?")
            params.append(video_count)
        if ai_provider_used is not None:
            updates.append("ai_provider_used = ?")
            params.append(ai_provider_used)
        if encoder_used is not None:
            updates.append("encoder_used = ?")
            params.append(encoder_used)
        if not updates:
            return
        params.append(session_id)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE sessions SET {', '.join(updates)} WHERE session_id = ?",
                params,
            )

    def complete_session(
        self,
        session_id: str,
        clip_count: int,
        ai_provider_used: str = "",
        encoder_used: str = "",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE sessions
                SET status = 'completed',
                    clip_count = ?,
                    ai_provider_used = CASE WHEN ? != '' THEN ? ELSE ai_provider_used END,
                    encoder_used = CASE WHEN ? != '' THEN ? ELSE encoder_used END,
                    completed_at = ?,
                    error_message = NULL
                WHERE session_id = ?
                """,
                (
                    clip_count,
                    ai_provider_used,
                    ai_provider_used,
                    encoder_used,
                    encoder_used,
                    _utc_now_iso(),
                    session_id,
                ),
            )

    def fail_session(self, session_id: str, error_message: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE sessions
                SET status = 'failed',
                    completed_at = ?,
                    error_message = ?
                WHERE session_id = ?
                """,
                (_utc_now_iso(), error_message[:2000], session_id),
            )

    def record_clip(
        self,
        session_id: str,
        clip_index: int,
        title: str,
        start_sec: float,
        end_sec: float,
        promo_hook: str,
        intro_source: str,
        output_path: Path | str,
        file_size_bytes: int,
        status: str = "completed",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO clips (
                    session_id, clip_index, title, start_sec, end_sec,
                    promo_hook, intro_source, output_path, file_size_bytes,
                    status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    clip_index,
                    title,
                    float(start_sec),
                    float(end_sec),
                    promo_hook,
                    intro_source,
                    str(output_path),
                    int(file_size_bytes),
                    status,
                    _utc_now_iso(),
                ),
            )

    def list_sessions(self, limit: int = 30) -> List[SessionRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM sessions
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [
                SessionRecord(
                    session_id=row["session_id"],
                    fingerprint=row["fingerprint"],
                    device_serial=row["device_serial"],
                    device_label=row["device_label"],
                    source_path=row["source_path"],
                    status=row["status"],
                    video_count=row["video_count"],
                    clip_count=row["clip_count"],
                    ai_provider_used=row["ai_provider_used"],
                    encoder_used=row["encoder_used"],
                    created_at=row["created_at"],
                    completed_at=row["completed_at"],
                    error_message=row["error_message"],
                )
                for row in rows
            ]

    def get_session_clips(self, session_id: str) -> List[Dict[str, object]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM clips
                WHERE session_id = ?
                ORDER BY clip_index ASC
                """,
                (session_id,),
            ).fetchall()
            return [dict(row) for row in rows]
