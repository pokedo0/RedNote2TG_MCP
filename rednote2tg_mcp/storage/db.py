from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from rednote2tg_mcp.models import PublishStatus

logger = logging.getLogger(__name__)


class StateStore:
    """SQLite persistence for 14-day note dedup, sliding-window rate ledger, and risk state."""

    def __init__(self, sqlite_path: str | Path) -> None:
        self.path = Path(sqlite_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;

                CREATE TABLE IF NOT EXISTS seen_notes (
                    note_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    keyword TEXT NOT NULL DEFAULT '',
                    telegram_message_ids TEXT NOT NULL DEFAULT '',
                    first_seen_ts REAL NOT NULL,
                    updated_ts REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_seen_notes_expires ON seen_notes(expires_at);

                CREATE TABLE IF NOT EXISTS request_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    local_day TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    success INTEGER NOT NULL,
                    http_status INTEGER,
                    error_code TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_ledger_ts ON request_ledger(ts);
                CREATE INDEX IF NOT EXISTS idx_ledger_day_kind ON request_ledger(local_day, kind);

                CREATE TABLE IF NOT EXISTS runtime_kv (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_ts REAL NOT NULL
                );
                """
            )
            self._conn.commit()
            self._import_legacy_published_notes()

    def _import_legacy_published_notes(self) -> int:
        """Non-destructively import unexpired dedup records from legacy RedNote2TG `published_notes` table."""
        exists = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='published_notes'"
        ).fetchone()
        if not exists:
            return 0

        now = time.time()
        rows = self._conn.execute(
            """
            SELECT note_id, status, source_key, error_message, telegram_message_ids, first_seen_at, expire_at
            FROM published_notes
            WHERE status IN ('sent', 'sent_degraded', 'failed', 'filtered')
            """
        ).fetchall()

        imported = 0
        for row in rows:
            expire_ts = _parse_iso_ts(row["expire_at"])
            if expire_ts is None or expire_ts <= now:
                continue
            first_ts = _parse_iso_ts(row["first_seen_at"]) or now
            raw_status = str(row["status"] or "sent").lower()
            mapped_status = "sent" if raw_status == "sent_degraded" else raw_status
            msg_ids = _normalize_legacy_msg_ids(row["telegram_message_ids"])
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO seen_notes (
                    note_id, status, reason, keyword, telegram_message_ids,
                    first_seen_ts, updated_ts, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(row["note_id"]),
                    mapped_status,
                    str(row["error_message"] or ""),
                    str(row["source_key"] or ""),
                    msg_ids,
                    first_ts,
                    now,
                    expire_ts,
                ),
            )
            imported += cur.rowcount
        if imported > 0:
            self._conn.commit()
            logger.info("已从旧版 published_notes 表无损导入 %d 条有效去重记录", imported)
        return imported

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- Note Dedup (14-day TTL) ----------

    def cleanup_expired_notes(self, now: float | None = None) -> int:
        ts = time.time() if now is None else now
        with self._lock:
            cur = self._conn.execute("DELETE FROM seen_notes WHERE expires_at <= ?", (ts,))
            self._conn.commit()
            return cur.rowcount

    def active_note_ids(self, now: float | None = None) -> set[str]:
        ts = time.time() if now is None else now
        with self._lock:
            rows = self._conn.execute(
                "SELECT note_id FROM seen_notes WHERE expires_at > ?", (ts,)
            ).fetchall()
            return {row["note_id"] for row in rows}

    def is_note_active(self, note_id: str, now: float | None = None) -> bool:
        ts = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM seen_notes WHERE note_id = ? AND expires_at > ?",
                (note_id, ts),
            ).fetchone()
            return row is not None

    def mark_note(
        self,
        note_id: str,
        status: PublishStatus,
        *,
        ttl_days: int = 14,
        reason: str = "",
        keyword: str = "",
        telegram_message_ids: tuple[int, ...] = (),
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        expires = ts + max(1, ttl_days) * 86400
        msg_ids = ",".join(str(x) for x in telegram_message_ids)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO seen_notes (
                    note_id, status, reason, keyword, telegram_message_ids,
                    first_seen_ts, updated_ts, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(note_id) DO UPDATE SET
                    status = excluded.status,
                    reason = excluded.reason,
                    keyword = CASE WHEN excluded.keyword != '' THEN excluded.keyword ELSE seen_notes.keyword END,
                    telegram_message_ids = excluded.telegram_message_ids,
                    updated_ts = excluded.updated_ts,
                    expires_at = excluded.expires_at
                """,
                (note_id, status.value, reason, keyword, msg_ids, ts, ts, expires),
            )
            self._conn.commit()

    def count_notes_by_status(self, now: float | None = None) -> dict[str, int]:
        ts = time.time() if now is None else now
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM seen_notes WHERE expires_at > ? GROUP BY status",
                (ts,),
            ).fetchall()
            return {row["status"]: int(row["cnt"]) for row in rows}

    # ---------- Request Rate Ledger ----------

    def record_request(
        self,
        kind: str,
        *,
        success: bool,
        tz_name: str = "Asia/Shanghai",
        http_status: int | None = None,
        error_code: str = "",
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        local_day = datetime.fromtimestamp(ts, tz=ZoneInfo(tz_name)).date().isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO request_ledger (ts, local_day, kind, success, http_status, error_code)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (ts, local_day, kind, 1 if success else 0, http_status, error_code),
            )
            # Prune ledger records older than 30 days to keep DB compact
            self._conn.execute("DELETE FROM request_ledger WHERE ts < ?", (ts - 30 * 86400,))
            self._conn.commit()

    def count_recent_requests(self, window_seconds: float, now: float | None = None) -> int:
        ts = time.time() if now is None else now
        cutoff = ts - window_seconds
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM request_ledger WHERE ts >= ? AND kind IN ('search', 'detail')",
                (cutoff,),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def count_daily_requests(
        self,
        kind: str,
        *,
        tz_name: str = "Asia/Shanghai",
        now: float | None = None,
    ) -> int:
        ts = time.time() if now is None else now
        local_day = datetime.fromtimestamp(ts, tz=ZoneInfo(tz_name)).date().isoformat()
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM request_ledger WHERE local_day = ? AND kind = ?",
                (local_day, kind),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def last_request_ts(self) -> float | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(ts) AS max_ts FROM request_ledger WHERE kind IN ('search', 'detail')"
            ).fetchone()
            if row and row["max_ts"] is not None:
                return float(row["max_ts"])
            return None

    # ---------- Persistent Key-Value Runtime State ----------

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM runtime_kv WHERE key = ?", (key,)
            ).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["value"])
            except json.JSONDecodeError:
                return row["value"]

    def set_kv(self, key: str, value: Any, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        encoded = json.dumps(value, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO runtime_kv (key, value, updated_ts)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_ts = excluded.updated_ts
                """,
                (key, encoded, ts),
            )
            self._conn.commit()

    def delete_kv(self, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM runtime_kv WHERE key = ?", (key,))
            self._conn.commit()


def _parse_iso_ts(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt.timestamp()
    except ValueError:
        return None


def _normalize_legacy_msg_ids(value: Any) -> str:
    if not value:
        return ""
    text = str(value).strip()
    if text.startswith("["):
        try:
            arr = json.loads(text)
            if isinstance(arr, list):
                return ",".join(str(x) for x in arr)
        except json.JSONDecodeError:
            pass
    return text
