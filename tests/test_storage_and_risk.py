from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from rednote2tg_mcp.config import RiskControlConfig
from rednote2tg_mcp.exceptions import (
    CircuitBreakerOpenError,
    NoteUnavailableError,
    ProviderTransientError,
    RateLimitedError,
    RiskQuotaExceededError,
    RiskVerificationError,
)
from rednote2tg_mcp.models import PublishStatus
from rednote2tg_mcp.risk.controller import RiskController
from rednote2tg_mcp.storage.db import StateStore


def test_state_store_dedup_ttl_and_ledger(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    try:
        t0 = 1_700_000_000.0
        store.mark_note("n1", PublishStatus.SENT, ttl_days=14, now=t0)
        assert store.is_note_active("n1", now=t0 + 100) is True
        assert store.is_note_active("n1", now=t0 + 15 * 86400) is False

        cleaned = store.cleanup_expired_notes(now=t0 + 15 * 86400)
        assert cleaned == 1

        store.record_request("search", success=True, now=t0)
        store.record_request("detail", success=True, now=t0 + 10)
        assert store.count_recent_requests(600, now=t0 + 20) == 2
        assert store.count_daily_requests("search", now=t0 + 20) == 1
        assert store.count_daily_requests("detail", now=t0 + 20) == 1
    finally:
        store.close()


def test_state_store_migrates_legacy_published_notes(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy.db"
    now = datetime.now(timezone.utc)
    future_iso = (now + timedelta(days=7)).isoformat()
    past_iso = (now - timedelta(days=2)).isoformat()

    conn = sqlite3.connect(str(db_file))
    conn.execute(
        """
        CREATE TABLE published_notes (
            note_id TEXT PRIMARY KEY,
            source_type TEXT NOT NULL,
            source_key TEXT NOT NULL,
            note_url TEXT NOT NULL,
            title TEXT,
            first_seen_at TEXT NOT NULL,
            sent_at TEXT,
            expire_at TEXT NOT NULL,
            status TEXT NOT NULL,
            telegram_message_ids TEXT NOT NULL DEFAULT '[]',
            error_message TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO published_notes VALUES (?, 'keyword', 'kw', 'url', 't', ?, ?, ?, 'sent', '[10,11]', NULL)",
        ("legacy_active", now.isoformat(), now.isoformat(), future_iso),
    )
    conn.execute(
        "INSERT INTO published_notes VALUES (?, 'keyword', 'kw', 'url', 't', ?, NULL, ?, 'sent', '[]', NULL)",
        ("legacy_expired", past_iso, past_iso),
    )
    conn.commit()
    conn.close()

    store = StateStore(db_file)
    try:
        assert store.is_note_active("legacy_active", now=time.time()) is True
        assert store.is_note_active("legacy_expired", now=time.time()) is False
    finally:
        store.close()


def test_risk_controller_four_tiers_and_cycle(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "risk.db")
    cfg = RiskControlConfig(
        max_requests_per_10m=3,
        max_requests_per_hour=10,
        daily_max_searches=5,
        daily_max_details=20,
        rate_limit_cooldown_minutes=60,
        max_consecutive_transient_errors=2,
    )
    risk = RiskController(cfg, store)
    try:
        # Cycle persistence
        cycle = (40, 40, 20, 40, 60)
        seq = [risk.next_max_results(cycle) for _ in range(6)]
        assert seq == [40, 40, 20, 40, 60, 40]

        # L3 note unavailable does not halt or increment consecutive errors
        d3 = risk.record_error("detail", NoteUnavailableError("deleted", code="NOTE_UNAVAILABLE"))
        assert d3.halt_run is False
        assert d3.pause_scheduler is False

        # L4 consecutive threshold
        d4_1 = risk.record_error("search", ProviderTransientError("timeout", code="TIMEOUT"))
        assert d4_1.halt_run is False
        d4_2 = risk.record_error("search", ProviderTransientError("timeout", code="TIMEOUT"))
        assert d4_2.halt_run is True
        assert d4_2.pause_scheduler is True

        # Success resets consecutive errors
        risk.record_success("search")
        assert store.get_kv("risk_consecutive_transient_errors") == 0

        # L2 cooldown breaker auto-expires
        t_now = 1_800_000_000.0
        d2 = risk.record_error("search", RateLimitedError("429", code="RATE_LIMITED"), now=t_now)
        assert d2.halt_run is True
        with pytest.raises(CircuitBreakerOpenError):
            risk.ensure_can_request("search", now=t_now + 60)
        # After 60 minutes cooldown, breaker clears automatically
        risk.ensure_can_request("search", now=t_now + 3601)

        # L1 critical requires manual reset
        d1 = risk.record_error(
            "search", RiskVerificationError("captcha", code="VERIFICATION_REQUIRED"), now=t_now
        )
        assert d1.halt_run is True
        assert d1.pause_scheduler is True
        with pytest.raises(CircuitBreakerOpenError):
            risk.ensure_can_request("search", now=t_now + 86400)
        risk.reset_breaker()

        # Sliding 10m quota check
        t_q = 1_900_000_000.0
        for i in range(3):
            risk.record_success("detail", now=t_q + i)
        with pytest.raises(RiskQuotaExceededError):
            risk.ensure_can_request("detail", now=t_q + 10)
    finally:
        store.close()
