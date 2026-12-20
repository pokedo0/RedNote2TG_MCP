from __future__ import annotations

import asyncio
import json
import random
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from rednote2tg_mcp.adapters.xhs_mcp.cookie_store import CookieStore
from rednote2tg_mcp.config import parse_config_dict
from rednote2tg_mcp.exceptions import NoteUnavailableError, RiskVerificationError
from rednote2tg_mcp.keyword_rules import KeywordRuleEngine
from rednote2tg_mcp.models import (
    DownloadedMedia,
    FeedCandidate,
    InteractionStats,
    LoginStatus,
    MediaItem,
    MediaType,
    Note,
    ProviderHealth,
    PublishResult,
    PublishStatus,
    QrCodeSession,
    SearchFilters,
    SearchResult,
)
from rednote2tg_mcp.risk.controller import RiskController
from rednote2tg_mcp.runner import PublishJobRunner
from rednote2tg_mcp.scheduler import TaskScheduler, compute_next_run_time
from rednote2tg_mcp.storage.db import StateStore
from rednote2tg_mcp.telegram.bot import BotRuntime, reload_runtime_config


class _FakeProvider:
    def __init__(self, *, login_ok: bool = True, trigger_l1_on_detail: str | None = None) -> None:
        self.login_ok = login_ok
        self.trigger_l1_on_detail = trigger_l1_on_detail
        self.detail_calls: list[str] = []

    async def check_health(self) -> ProviderHealth:
        return ProviderHealth(healthy=True, service="xiaohongshu-mcp", version="test")

    async def check_login_status(self) -> LoginStatus:
        return LoginStatus(is_logged_in=self.login_ok, username="小号A", user_id="u001")

    async def get_login_qrcode(self) -> QrCodeSession:
        return QrCodeSession(is_logged_in=self.login_ok, timeout="4m", image_bytes=b"qr")

    async def delete_cookies(self) -> None:
        return None

    async def search_notes(
        self, keyword: str, *, max_results: int = 40, filters: SearchFilters | None = None
    ) -> SearchResult:
        return SearchResult(
            keyword=keyword,
            candidates=(
                FeedCandidate(
                    note_id="low_1",
                    xsec_token="t_low",
                    interactions=InteractionStats(0, 0, 1, 0),
                ),
                FeedCandidate(
                    note_id="unavail_1",
                    xsec_token="t_u",
                    interactions=InteractionStats(10, 5, 2, 1),
                ),
                FeedCandidate(
                    note_id="good_1",
                    xsec_token="t_g1",
                    interactions=InteractionStats(100, 50, 10, 5),
                ),
                FeedCandidate(
                    note_id="good_2",
                    xsec_token="t_g2",
                    interactions=InteractionStats(80, 40, 8, 2),
                ),
            ),
        )

    async def get_note_detail(self, note_id: str, xsec_token: str) -> Note:
        self.detail_calls.append(note_id)
        if note_id == self.trigger_l1_on_detail:
            raise RiskVerificationError("触发安全验证", code="VERIFICATION_REQUIRED", http_status=429)
        if note_id == "unavail_1":
            raise NoteUnavailableError("笔记已删除", code="NOTE_UNAVAILABLE", http_status=500)
        return Note(
            note_id=note_id,
            xsec_token=xsec_token,
            title=f"标题 {note_id}",
            description="正文",
            note_type="normal",
            url=f"https://www.xiaohongshu.com/explore/{note_id}?xsec_token={xsec_token}",
            media=(MediaItem(MediaType.IMAGE, "https://img/a.jpg"),),
        )

    async def close(self) -> None:
        return None


class _FakeDownloader:
    def __init__(self, dummy_file: Path) -> None:
        self.dummy_file = dummy_file
        self.cleaned: list[str] = []

    async def download_note_media(self, note: Note) -> list[DownloadedMedia]:
        return [DownloadedMedia(item=m, path=self.dummy_file) for m in note.media]

    def cleanup_note_dir(self, note_id: str) -> None:
        self.cleaned.append(note_id)


class _FakePublisher:
    def __init__(self, *, retry_after_first: float | None = None) -> None:
        self.telegram_retry_after_count = 0
        self.published_ids: list[str] = []
        self._retry_after_first = retry_after_first

    def update_options(self, **kwargs) -> None:
        return None

    async def publish_note(self, note: Note, media: list[DownloadedMedia], *, chat_id=None) -> PublishResult:
        if self._retry_after_first is not None:
            ra = self._retry_after_first
            self._retry_after_first = None
            return PublishResult(
                PublishStatus.FAILED,
                error_message="flood",
                retry_after_seconds=ra,
            )
        self.published_ids.append(note.note_id)
        return PublishResult(PublishStatus.SENT, (1000 + len(self.published_ids),))


def _make_cfg(tmp_path: Path) -> object:
    rule_file = tmp_path / "rule.yaml"
    rule_file.write_text(
        "joiner: ' '\nlength_weights:\n  2: 1.0\nrequired_pools:\n  - ['穿搭']\n  - ['春季']\ntime_weights:\n  unlimited: 1.0\n",
        encoding="utf-8",
    )
    return parse_config_dict(
        {
            "telegram": {"bot_token": "1:tok", "channel_id": "@c", "admin_user_ids": [1]},
            "xhs_mcp": {"cookies_path": str(tmp_path / "cookies.json")},
            "sources": {
                "keywords": {
                    "rules": [{"name": "r1", "weight": 1.0, "rules_path": str(rule_file)}],
                    "max_results_cycle": [40, 40, 20, 40, 60],
                }
            },
            "risk_control": {
                "pre_detail_min_delay_seconds": 0,
                "pre_detail_max_delay_seconds": 0,
                "detail_min_delay_seconds": 0,
                "detail_max_delay_seconds": 0,
                "min_request_gap_seconds": 0,
            },
            "publishing": {"notes_per_run": 6, "note_interval_seconds": 0},
            "storage": {
                "sqlite_path": str(tmp_path / "app.db"),
                "media_temp_dir": str(tmp_path / "media"),
            },
        }
    )


def test_runner_pipeline_and_l1_circuit_breaker(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    dummy = tmp_path / "d.jpg"
    dummy.write_bytes(b"jpg")

    store = StateStore(cfg.storage.sqlite_path)
    risk = RiskController(cfg.risk_control, store)
    rules = KeywordRuleEngine(cfg.keywords)
    dl = _FakeDownloader(dummy)
    pub = _FakePublisher()
    provider = _FakeProvider()
    cookie_store = CookieStore(cfg.xhs_mcp.cookies_path, fallback_seed=777)

    alerts: list[str] = []
    paused: list[str] = []

    async def on_alert(msg: str) -> None:
        alerts.append(msg)

    runner = PublishJobRunner(
        cfg,
        provider,
        store,
        risk,
        rules,
        dl,
        pub,
        cookie_store,
        on_alert=on_alert,
        on_pause_scheduler=lambda r: paused.append(r),
    )

    async def _run() -> None:
        s1 = await runner.run_once(trigger="test")
        assert s1.returned_count == 4
        assert s1.low_interaction_skipped == 1
        assert s1.note_unavailable == 1
        assert s1.published == 2
        assert pub.published_ids == ["good_1", "good_2"]
        assert store.is_note_active("low_1") is True
        assert store.is_note_active("unavail_1") is True
        assert store.is_note_active("good_1") is True
        assert not alerts and not paused

        # Next run hits L1 on good_2 after clearing dedup -> immediate halt + pause + alert
        store.cleanup_expired_notes(now=9_999_999_999.0)
        provider.trigger_l1_on_detail = "good_2"
        s2 = await runner.run_once(trigger="test_l1")
        assert s2.risk_halted is True
        assert len(paused) == 1
        assert len(alerts) == 1
        assert "安全验证" in alerts[0]

        # Cookie update rollback on failed login verification
        cookies_path = Path(cfg.xhs_mcp.cookies_path)
        cookies_path.write_text(
            json.dumps({"version": 2, "seed": 888, "cookies": [{"name": "web_session", "value": "orig"}]}),
            encoding="utf-8",
        )
        provider.login_ok = False
        with pytest.raises(ValueError, match="自动回滚"):
            await runner.update_cookie_and_verify("a1=a; web_session=bad_new")
        after_rollback = json.loads(cookies_path.read_text(encoding="utf-8"))
        assert after_rollback["cookies"][0]["value"] == "orig"
        assert after_rollback["seed"] == 888

        # Cookie update succeeds -> preserves seed & resets L1 breaker
        provider.login_ok = True
        status = await runner.update_cookie_and_verify("a1=a; web_session=good_new")
        assert status.is_logged_in is True
        assert risk.get_breaker_state() is None
        after_ok = json.loads(cookies_path.read_text(encoding="utf-8"))
        assert after_ok["seed"] == 888

    try:
        asyncio.run(_run())
    finally:
        store.close()


def test_scheduler_skips_quiet_window() -> None:
    cfg = parse_config_dict(
        {
            "telegram": {"bot_token": "1:t", "channel_id": "@c"},
            "sources": {"keywords": {"rules_path": "config/item_rules.example.yaml"}},
            "schedule": {
                "timezone": "Asia/Shanghai",
                "interval_minutes": 45,
                "jitter_minutes": 5,
                "quiet_window": {"start": "01:00", "end": "07:00"},
            },
        }
    )
    tz = ZoneInfo("Asia/Shanghai")
    # 00:40 + ~45m = ~01:25 (inside 01:00-07:00 quiet window) -> should jump past 07:00
    now = datetime(2026, 12, 20, 0, 40, tzinfo=tz)
    next_dt = compute_next_run_time(now, cfg.schedule, rng=random.Random(1))
    assert next_dt.hour == 7
    assert 1 <= next_dt.minute <= 10


def test_runner_debug_alert_and_retry_after_cooldown(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    # Enable debug mode and tiny retry padding to verify admin-only debug summary + cross-note cooldown
    cfg_debug = parse_config_dict(
        {
            "telegram": {"bot_token": "1:tok", "channel_id": "@c", "admin_user_ids": [1]},
            "xhs_mcp": {"cookies_path": str(tmp_path / "cookies.json")},
            "sources": {
                "keywords": {
                    "rules": [
                        {"name": "r1", "weight": 1.0, "rules_path": cfg.keywords.rules[0].rules_path}
                    ],
                }
            },
            "risk_control": {
                "pre_detail_min_delay_seconds": 0,
                "pre_detail_max_delay_seconds": 0,
                "detail_min_delay_seconds": 0,
                "detail_max_delay_seconds": 0,
                "min_request_gap_seconds": 0,
            },
            "publishing": {
                "notes_per_run": 6,
                "note_interval_seconds": 0,
                "telegram_retry_after_padding_seconds": 0.01,
            },
            "debug": {"enabled": True},
            "storage": {
                "sqlite_path": str(tmp_path / "debug.db"),
                "media_temp_dir": str(tmp_path / "media2"),
            },
        }
    )
    dummy = tmp_path / "d2.jpg"
    dummy.write_bytes(b"jpg")
    store = StateStore(cfg_debug.storage.sqlite_path)
    risk = RiskController(cfg_debug.risk_control, store)
    rules = KeywordRuleEngine(cfg_debug.keywords)
    dl = _FakeDownloader(dummy)
    pub = _FakePublisher(retry_after_first=0.01)
    provider = _FakeProvider()
    alerts: list[str] = []

    async def on_alert(msg: str) -> None:
        alerts.append(msg)

    runner = PublishJobRunner(
        cfg_debug,
        provider,
        store,
        risk,
        rules,
        dl,
        pub,
        CookieStore(cfg_debug.xhs_mcp.cookies_path),
        on_alert=on_alert,
    )
    try:
        summary = asyncio.run(runner.run_once(trigger="scheduled"))
        assert summary.failed == 1
        assert summary.published == 1
        assert len(alerts) == 1
        assert "[Debug 汇总" in alerts[0]
    finally:
        store.close()


def test_reload_atomic_rollback_and_restart_guard(tmp_path: Path) -> None:
    good_rule = tmp_path / "good.yaml"
    good_rule.write_text(
        "joiner: ' '\nlength_weights:\n  2: 1.0\nrequired_pools:\n  - ['穿搭']\n  - ['春季']\ntime_weights:\n  unlimited: 1.0\n",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"""
telegram:
  bot_token: "1:orig"
  channel_id: "@c"
  admin_user_ids: [1]
xhs_mcp:
  cookies_path: "{(tmp_path / 'cookies.json').as_posix()}"
sources:
  keywords:
    rules:
      - name: "r1"
        weight: 1.0
        rules_path: "{good_rule.as_posix()}"
publishing:
  notes_per_run: 6
storage:
  sqlite_path: "{(tmp_path / 'reload.db').as_posix()}"
  media_temp_dir: "{(tmp_path / 'm').as_posix()}"
""",
        encoding="utf-8",
    )
    from rednote2tg_mcp.config import load_config

    cfg = load_config(cfg_path)
    store = StateStore(cfg.storage.sqlite_path)
    risk = RiskController(cfg.risk_control, store)
    rules = KeywordRuleEngine(cfg.keywords)
    dummy = tmp_path / "x.jpg"
    dummy.write_bytes(b"x")
    runner = PublishJobRunner(
        cfg,
        _FakeProvider(),
        store,
        risk,
        rules,
        _FakeDownloader(dummy),
        _FakePublisher(),
        CookieStore(cfg.xhs_mcp.cookies_path),
    )
    sched = TaskScheduler(cfg.schedule, run_callback=lambda: runner.run_once())
    runtime = BotRuntime(config=cfg, config_path=cfg_path, runner=runner, scheduler=sched)

    try:
        # 1. Broken rule path must fail BEFORE mutating runtime.config
        cfg_path.write_text(
            cfg_path.read_text(encoding="utf-8")
            .replace("notes_per_run: 6", "notes_per_run: 9")
            .replace(good_rule.as_posix(), (tmp_path / "missing.yaml").as_posix()),
            encoding="utf-8",
        )
        with pytest.raises(FileNotFoundError):
            asyncio.run(reload_runtime_config(runtime))
        assert runtime.config.publishing.notes_per_run == 6  # untouched!

        # 2. Restart-required change (bot_token) must be rejected
        cfg_path.write_text(
            cfg_path.read_text(encoding="utf-8")
            .replace((tmp_path / "missing.yaml").as_posix(), good_rule.as_posix())
            .replace("1:orig", "2:changed"),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="telegram.bot_token"):
            asyncio.run(reload_runtime_config(runtime))
        assert runtime.config.telegram.bot_token == "1:orig"

        # 3. Valid hot-reloadable change commits cleanly
        cfg_path.write_text(
            cfg_path.read_text(encoding="utf-8").replace("2:changed", "1:orig"),
            encoding="utf-8",
        )
        new_cfg, count = asyncio.run(reload_runtime_config(runtime))
        assert count == 1
        assert new_cfg.publishing.notes_per_run == 9
        assert runtime.config.publishing.notes_per_run == 9
    finally:
        store.close()
