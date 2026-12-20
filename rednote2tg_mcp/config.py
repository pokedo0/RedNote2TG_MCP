from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml


VALID_SORT_BY = {"综合", "最新", "最多点赞", "最多评论", "最多收藏"}
VALID_NOTE_TYPE = {"不限", "视频", "图文"}
VALID_SEARCH_SCOPE = {"不限", "已看过", "未看过", "已关注"}
VALID_LOCATION = {"不限", "同城", "附近"}

_LEGACY_SORT_TYPE_MAP = {
    "0": "综合",
    "1": "最新",
    "2": "最多点赞",
    "3": "最多评论",
    "4": "最多收藏",
}
_LEGACY_NOTE_TYPE_MAP = {
    "0": "不限",
    "1": "视频",
    "2": "图文",
}
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


@dataclass(frozen=True)
class TelegramConfig:
    bot_token: str
    channel_id: str
    admin_user_ids: tuple[int, ...] = ()
    proxy: str = ""


@dataclass(frozen=True)
class XhsMcpConfig:
    base_url: str = "http://xhs-mcp:18060"
    auth_token: str = ""
    cookies_path: str = "data/xhs_cookies/cookies.json"
    health_timeout_seconds: float = 15.0
    login_timeout_seconds: float = 90.0
    search_timeout_seconds: float = 180.0
    detail_timeout_seconds: float = 120.0
    qrcode_timeout_seconds: float = 60.0
    fallback_fp_seed: int | None = None


@dataclass(frozen=True)
class KeywordRuleEntry:
    name: str
    weight: float
    rules_path: str


@dataclass(frozen=True)
class KeywordSourceConfig:
    rules: tuple[KeywordRuleEntry, ...]
    sort_by: str = "综合"
    note_type: str = "不限"
    search_scope: str = "不限"
    location: str = "不限"
    max_results_cycle: tuple[int, ...] = (40, 40, 20, 40, 60)
    max_searches_per_run: int = 1
    remote_fetch_timeout_seconds: float = 20.0


@dataclass(frozen=True)
class RiskControlConfig:
    pre_detail_min_delay_seconds: float = 3.0
    pre_detail_max_delay_seconds: float = 6.0
    detail_min_delay_seconds: float = 10.0
    detail_max_delay_seconds: float = 15.0
    min_request_gap_seconds: float = 3.0
    max_requests_per_10m: int = 15
    max_requests_per_hour: int = 40
    daily_max_searches: int = 40
    daily_max_details: int = 200
    rate_limit_cooldown_minutes: int = 120
    max_consecutive_transient_errors: int = 2


@dataclass(frozen=True)
class PublishingConfig:
    notes_per_run: int = 6
    note_interval_seconds: float = 5.0
    telegram_retry_after_padding_seconds: float = 2.0
    preserve_xsec_token: bool = True
    upload_live_photo: bool = False  # True activates Live Photo hook once upstream returns stream URLs
    max_video_size_mb: int = 48


@dataclass(frozen=True)
class LoggingConfig:
    level: str = "INFO"
    console_enabled: bool = True
    file_enabled: bool = True
    file_path: str = "logs/rednote2tg_mcp.log"
    max_bytes: int = 5 * 1024 * 1024
    retention_days: int = 14
    max_files: int = 20
    compress_rotated: bool = True


@dataclass(frozen=True)
class DedupConfig:
    ttl_days: int = 14


@dataclass(frozen=True)
class QuietWindowConfig:
    start: str = "01:00"
    end: str = "07:00"

    def is_enabled(self) -> bool:
        return bool(self.start and self.end and self.start != self.end)

    def as_minutes(self) -> tuple[int, int] | None:
        if not self.is_enabled():
            return None
        return _parse_hhmm(self.start), _parse_hhmm(self.end)


@dataclass(frozen=True)
class ScheduleConfig:
    timezone: str = "Asia/Shanghai"
    interval_minutes: int = 45
    jitter_minutes: int = 10
    quiet_window: QuietWindowConfig = field(default_factory=QuietWindowConfig)


@dataclass(frozen=True)
class StorageConfig:
    sqlite_path: str = "data/rednote2tg_mcp.db"
    media_temp_dir: str = "data/tmp_media"


@dataclass(frozen=True)
class AppConfig:
    telegram: TelegramConfig
    xhs_mcp: XhsMcpConfig
    keywords: KeywordSourceConfig
    risk_control: RiskControlConfig
    publishing: PublishingConfig
    logging: LoggingConfig
    dedup: DedupConfig
    schedule: ScheduleConfig
    storage: StorageConfig
    debug_enabled: bool = False


def _parse_hhmm(raw: str) -> int:
    m = _HHMM_RE.match((raw or "").strip())
    if not m:
        raise ValueError(f"invalid HH:MM time format: {raw!r}")
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"time out of range: {raw!r}")
    return hour * 60 + minute


def _as_dict(value: Any, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"config section '{name}' must be a mapping")
    return value


def _parse_int_optional(value: Any) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    return int(value)


def _resolve_env(value: str, env_key: str) -> str:
    env_val = os.environ.get(env_key, "").strip()
    return env_val if env_val else value


def _resolve_rule_path(raw_path: str, base_dir: Path | None) -> str:
    text = (raw_path or "").strip()
    if not text or text.startswith(("http://", "https://")):
        return text
    direct = Path(text)
    if direct.is_absolute() or direct.exists() or base_dir is None:
        return text
    relative_to_cfg = base_dir / direct
    if relative_to_cfg.exists():
        return str(relative_to_cfg)
    return text


def load_config(config_path: str | Path) -> AppConfig:
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"config file not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("config root must be a YAML mapping")
    return parse_config_dict(raw, base_dir=path.parent)


def parse_config_dict(raw: dict[str, Any], *, base_dir: Path | None = None) -> AppConfig:
    tg_raw = _as_dict(raw.get("telegram"), "telegram")
    bot_token = _resolve_env(str(tg_raw.get("bot_token") or "").strip(), "TELEGRAM_BOT_TOKEN")
    channel_id = str(tg_raw.get("channel_id") or "").strip()
    if not bot_token:
        raise ValueError("telegram.bot_token is required")
    if not channel_id:
        raise ValueError("telegram.channel_id is required")
    admin_ids = tuple(int(uid) for uid in (tg_raw.get("admin_user_ids") or []))
    tg_proxy = _resolve_env(str(tg_raw.get("proxy") or "").strip(), "TELEGRAM_PROXY")
    telegram = TelegramConfig(
        bot_token=bot_token,
        channel_id=channel_id,
        admin_user_ids=admin_ids,
        proxy=tg_proxy,
    )

    mcp_raw = _as_dict(raw.get("xhs_mcp"), "xhs_mcp")
    base_url = _resolve_env(
        str(mcp_raw.get("base_url") or "http://xhs-mcp:18060").strip(),
        "XHS_MCP_BASE_URL",
    ).rstrip("/")
    auth_token = _resolve_env(
        str(mcp_raw.get("auth_token") or "").strip(),
        "XHS_MCP_AUTH_TOKEN",
    )
    cookies_path = _resolve_env(
        str(mcp_raw.get("cookies_path") or "data/xhs_cookies/cookies.json").strip(),
        "XHS_COOKIES_PATH",
    )
    fp_seed_env = os.environ.get("XHS_FP_SEED", "").strip()
    fallback_seed = (
        int(fp_seed_env)
        if fp_seed_env
        else _parse_int_optional(mcp_raw.get("fallback_fp_seed"))
    )
    xhs_mcp = XhsMcpConfig(
        base_url=base_url,
        auth_token=auth_token,
        cookies_path=cookies_path,
        health_timeout_seconds=float(mcp_raw.get("health_timeout_seconds", 15.0)),
        login_timeout_seconds=float(mcp_raw.get("login_timeout_seconds", 90.0)),
        search_timeout_seconds=float(mcp_raw.get("search_timeout_seconds", 180.0)),
        detail_timeout_seconds=float(mcp_raw.get("detail_timeout_seconds", 120.0)),
        qrcode_timeout_seconds=float(mcp_raw.get("qrcode_timeout_seconds", 60.0)),
        fallback_fp_seed=fallback_seed,
    )

    sources_raw = _as_dict(raw.get("sources"), "sources")
    kw_raw = _as_dict(sources_raw.get("keywords"), "sources.keywords")
    rules_entries: list[KeywordRuleEntry] = []
    if kw_raw.get("rules"):
        for item in kw_raw["rules"]:
            if not isinstance(item, dict):
                raise ValueError("each entry in sources.keywords.rules must be a mapping")
            r_name = str(item.get("name") or "").strip()
            r_path = _resolve_rule_path(str(item.get("rules_path") or "").strip(), base_dir)
            r_weight = float(item.get("weight", 1.0))
            if not r_name or not r_path:
                raise ValueError("keyword rule entry requires non-empty name and rules_path")
            if r_weight <= 0:
                raise ValueError(f"keyword rule '{r_name}' weight must be > 0")
            rules_entries.append(KeywordRuleEntry(name=r_name, weight=r_weight, rules_path=r_path))
    elif kw_raw.get("rules_path"):
        rules_entries.append(
            KeywordRuleEntry(
                name="default",
                weight=1.0,
                rules_path=_resolve_rule_path(str(kw_raw["rules_path"]).strip(), base_dir),
            )
        )
    if not rules_entries:
        raise ValueError("sources.keywords.rules (or rules_path) must define at least one rule")

    raw_sort = kw_raw.get("sort_by", kw_raw.get("sort_type", "综合"))
    raw_note_type = kw_raw.get("note_type", "不限")
    sort_by_str = str(raw_sort if raw_sort is not None else "综合").strip()
    note_type_str = str(raw_note_type if raw_note_type is not None else "不限").strip()
    sort_by = _LEGACY_SORT_TYPE_MAP.get(sort_by_str, sort_by_str)
    note_type = _LEGACY_NOTE_TYPE_MAP.get(note_type_str, note_type_str)
    search_scope = str(kw_raw.get("search_scope") or "不限").strip()
    location = str(kw_raw.get("location") or "不限").strip()
    if sort_by not in VALID_SORT_BY:
        raise ValueError(f"invalid sources.keywords.sort_by: {sort_by!r}")
    if note_type not in VALID_NOTE_TYPE:
        raise ValueError(f"invalid sources.keywords.note_type: {note_type!r}")
    if search_scope not in VALID_SEARCH_SCOPE:
        raise ValueError(f"invalid sources.keywords.search_scope: {search_scope!r}")
    if location not in VALID_LOCATION:
        raise ValueError(f"invalid sources.keywords.location: {location!r}")

    raw_cycle = kw_raw.get("max_results_cycle", [40, 40, 20, 40, 60])
    if isinstance(raw_cycle, int):
        cycle = (raw_cycle,)
    else:
        cycle = tuple(int(x) for x in raw_cycle)
    if not cycle or any(x < 1 or x > 80 for x in cycle):
        raise ValueError("sources.keywords.max_results_cycle items must be integers between 1 and 80")

    max_searches = int(kw_raw.get("max_searches_per_run", 1))
    if max_searches < 1 or max_searches > 3:
        raise ValueError("sources.keywords.max_searches_per_run must be between 1 and 3")

    keywords = KeywordSourceConfig(
        rules=tuple(rules_entries),
        sort_by=sort_by,
        note_type=note_type,
        search_scope=search_scope,
        location=location,
        max_results_cycle=cycle,
        max_searches_per_run=max_searches,
        remote_fetch_timeout_seconds=float(kw_raw.get("remote_fetch_timeout_seconds", 20.0)),
    )

    rc_raw = _as_dict(raw.get("risk_control"), "risk_control")
    pre_min = float(rc_raw.get("pre_detail_min_delay_seconds", 3.0))
    pre_max = float(rc_raw.get("pre_detail_max_delay_seconds", 6.0))
    det_min = float(rc_raw.get("detail_min_delay_seconds", 10.0))
    det_max = float(rc_raw.get("detail_max_delay_seconds", 15.0))
    if pre_min < 0 or pre_max < pre_min:
        raise ValueError("risk_control.pre_detail delay bounds are invalid")
    if det_min < 0 or det_max < det_min:
        raise ValueError("risk_control.detail delay bounds are invalid")
    risk_control = RiskControlConfig(
        pre_detail_min_delay_seconds=pre_min,
        pre_detail_max_delay_seconds=pre_max,
        detail_min_delay_seconds=det_min,
        detail_max_delay_seconds=det_max,
        min_request_gap_seconds=max(0.0, float(rc_raw.get("min_request_gap_seconds", 3.0))),
        max_requests_per_10m=max(1, int(rc_raw.get("max_requests_per_10m", 15))),
        max_requests_per_hour=max(1, int(rc_raw.get("max_requests_per_hour", 40))),
        daily_max_searches=max(0, int(rc_raw.get("daily_max_searches", 40))),
        daily_max_details=max(0, int(rc_raw.get("daily_max_details", 200))),
        rate_limit_cooldown_minutes=max(5, int(rc_raw.get("rate_limit_cooldown_minutes", 120))),
        max_consecutive_transient_errors=max(
            1, int(rc_raw.get("max_consecutive_transient_errors", 2))
        ),
    )

    pub_raw = _as_dict(raw.get("publishing"), "publishing")
    notes_per_run = int(pub_raw.get("notes_per_run", 6))
    if notes_per_run < 1:
        raise ValueError("publishing.notes_per_run must be >= 1")
    publishing = PublishingConfig(
        notes_per_run=notes_per_run,
        note_interval_seconds=max(0.0, float(pub_raw.get("note_interval_seconds", 5.0))),
        telegram_retry_after_padding_seconds=max(
            0.0, float(pub_raw.get("telegram_retry_after_padding_seconds", 2.0))
        ),
        preserve_xsec_token=bool(pub_raw.get("preserve_xsec_token", True)),
        upload_live_photo=bool(pub_raw.get("upload_live_photo", False)),
        max_video_size_mb=max(1, int(pub_raw.get("max_video_size_mb", 48))),
    )

    log_raw = _as_dict(raw.get("logging"), "logging")
    logging_cfg = LoggingConfig(
        level=str(log_raw.get("level", "INFO")).upper(),
        console_enabled=bool(log_raw.get("console_enabled", True)),
        file_enabled=bool(log_raw.get("file_enabled", True)),
        file_path=str(log_raw.get("file_path", "logs/rednote2tg_mcp.log")),
        max_bytes=max(1024, int(log_raw.get("max_bytes", 5 * 1024 * 1024))),
        retention_days=max(1, int(log_raw.get("retention_days", 14))),
        max_files=max(1, int(log_raw.get("max_files", 20))),
        compress_rotated=bool(log_raw.get("compress_rotated", True)),
    )

    dedup_raw = _as_dict(raw.get("dedup"), "dedup")
    dedup = DedupConfig(ttl_days=max(1, int(dedup_raw.get("ttl_days", 14))))

    sched_raw = _as_dict(raw.get("schedule"), "schedule")
    tz_name = str(sched_raw.get("timezone", "Asia/Shanghai")).strip()
    ZoneInfo(tz_name)  # Validate timezone
    interval_minutes = max(5, int(sched_raw.get("interval_minutes", 45)))
    jitter_minutes = max(0, int(sched_raw.get("jitter_minutes", 10)))
    qw_raw = _as_dict(sched_raw.get("quiet_window"), "schedule.quiet_window")
    quiet_window = QuietWindowConfig(
        start=str(qw_raw.get("start", "01:00")).strip(),
        end=str(qw_raw.get("end", "07:00")).strip(),
    )
    if quiet_window.is_enabled():
        quiet_window.as_minutes()  # Validate HH:MM bounds
    schedule = ScheduleConfig(
        timezone=tz_name,
        interval_minutes=interval_minutes,
        jitter_minutes=jitter_minutes,
        quiet_window=quiet_window,
    )

    storage_raw = _as_dict(raw.get("storage"), "storage")
    storage = StorageConfig(
        sqlite_path=str(storage_raw.get("sqlite_path", "data/rednote2tg_mcp.db")),
        media_temp_dir=str(storage_raw.get("media_temp_dir", "data/tmp_media")),
    )

    debug_raw = _as_dict(raw.get("debug"), "debug")
    debug_enabled = bool(debug_raw.get("enabled", False))

    return AppConfig(
        telegram=telegram,
        xhs_mcp=xhs_mcp,
        keywords=keywords,
        risk_control=risk_control,
        publishing=publishing,
        logging=logging_cfg,
        dedup=dedup,
        schedule=schedule,
        storage=storage,
        debug_enabled=debug_enabled,
    )
