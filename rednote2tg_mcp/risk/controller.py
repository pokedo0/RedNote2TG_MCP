from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from rednote2tg_mcp.config import RiskControlConfig
from rednote2tg_mcp.exceptions import (
    CircuitBreakerOpenError,
    LoginRequiredError,
    ProviderError,
    RiskLevel,
    RiskQuotaExceededError,
    RiskVerificationError,
)
from rednote2tg_mcp.storage.db import StateStore

logger = logging.getLogger(__name__)

_KV_BREAKER = "risk_circuit_breaker"
_KV_CONSECUTIVE_ERRORS = "risk_consecutive_transient_errors"
_KV_MAX_RESULTS_CURSOR = "keyword_max_results_cursor"


@dataclass(frozen=True)
class RiskDecision:
    halt_run: bool
    pause_scheduler: bool
    alert_message: str = ""


class RiskController:
    """Five-layer risk manager tailored for xiaohongshu-mcp's single persistent browser pool."""

    def __init__(
        self,
        config: RiskControlConfig,
        store: StateStore,
        *,
        timezone_name: str = "Asia/Shanghai",
        rng: random.Random | None = None,
    ) -> None:
        self._config = config
        self._store = store
        self._tz_name = timezone_name
        self._rng = rng or random.Random()
        self._browser_lock = asyncio.Lock()

    def update_config(self, config: RiskControlConfig, *, timezone_name: str) -> None:
        self._config = config
        self._tz_name = timezone_name

    @property
    def browser_lock(self) -> asyncio.Lock:
        return self._browser_lock

    # ---------- Circuit Breaker ----------

    def get_breaker_state(self, now: float | None = None) -> dict[str, Any] | None:
        state = self._store.get_kv(_KV_BREAKER)
        if not isinstance(state, dict) or not state.get("open"):
            return None
        ts = time.time() if now is None else now
        until_ts = state.get("until_ts")
        if until_ts is not None and not state.get("manual_reset_required") and ts >= float(until_ts):
            self._store.delete_kv(_KV_BREAKER)
            logger.info("风控冷却期已结束，自动解除 L2 熔断")
            return None
        return state

    def reset_breaker(self) -> None:
        self._store.delete_kv(_KV_BREAKER)
        self._store.set_kv(_KV_CONSECUTIVE_ERRORS, 0)
        logger.info("已重置风控熔断状态与连续错误计数")

    def _trip_breaker(
        self,
        *,
        level: RiskLevel,
        reason: str,
        manual_reset_required: bool,
        cooldown_seconds: float | None = None,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        until_ts = (ts + cooldown_seconds) if cooldown_seconds is not None else None
        self._store.set_kv(
            _KV_BREAKER,
            {
                "open": True,
                "level": level.value,
                "reason": reason,
                "manual_reset_required": manual_reset_required,
                "tripped_at": ts,
                "until_ts": until_ts,
            },
            now=ts,
        )

    # ---------- Quota & Pre-flight Checks ----------

    def ensure_can_request(self, kind: str, *, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        breaker = self.get_breaker_state(now=ts)
        if breaker is not None:
            reason = str(breaker.get("reason") or "风控熔断生效中")
            until_ts = breaker.get("until_ts")
            raise CircuitBreakerOpenError(
                f"风控熔断生效中 ({breaker.get('level')}): {reason}",
                reason=reason,
                until_ts=float(until_ts) if until_ts is not None else None,
            )

        if kind not in ("search", "detail"):
            return

        req_10m = self._store.count_recent_requests(600, now=ts)
        if req_10m >= self._config.max_requests_per_10m:
            raise RiskQuotaExceededError(
                f"10 分钟内请求已达上限 ({req_10m}/{self._config.max_requests_per_10m})",
                wait_seconds=600.0,
                reason="quota_10m",
            )

        req_1h = self._store.count_recent_requests(3600, now=ts)
        if req_1h >= self._config.max_requests_per_hour:
            raise RiskQuotaExceededError(
                f"1 小时内请求已达上限 ({req_1h}/{self._config.max_requests_per_hour})",
                wait_seconds=1800.0,
                reason="quota_1h",
            )

        if kind == "search" and self._config.daily_max_searches > 0:
            daily_searches = self._store.count_daily_requests(
                "search", tz_name=self._tz_name, now=ts
            )
            if daily_searches >= self._config.daily_max_searches:
                raise RiskQuotaExceededError(
                    f"当日搜索次数已达上限 ({daily_searches}/{self._config.daily_max_searches})",
                    reason="daily_max_searches",
                )

        if kind == "detail" and self._config.daily_max_details > 0:
            daily_details = self._store.count_daily_requests(
                "detail", tz_name=self._tz_name, now=ts
            )
            if daily_details >= self._config.daily_max_details:
                raise RiskQuotaExceededError(
                    f"当日详情抓取已达上限 ({daily_details}/{self._config.daily_max_details})",
                    reason="daily_max_details",
                )

    async def wait_min_request_gap(self) -> None:
        gap = self._config.min_request_gap_seconds
        if gap <= 0:
            return
        last_ts = self._store.last_request_ts()
        if last_ts is None:
            return
        remaining = gap - (time.time() - last_ts)
        if remaining > 0:
            await asyncio.sleep(remaining)

    async def sleep_pre_detail(self) -> float:
        delay = self._rng.uniform(
            self._config.pre_detail_min_delay_seconds,
            self._config.pre_detail_max_delay_seconds,
        )
        if delay > 0:
            logger.debug("搜索后阅读停顿 %.1fs 再打开首篇详情", delay)
            await asyncio.sleep(delay)
        return delay

    async def sleep_between_details(self) -> float:
        delay = self._rng.uniform(
            self._config.detail_min_delay_seconds,
            self._config.detail_max_delay_seconds,
        )
        if delay > 0:
            logger.debug("详情间拟人间隔 %.1fs", delay)
            await asyncio.sleep(delay)
        return delay

    # ---------- max_results Cycle ----------

    def next_max_results(self, cycle: tuple[int, ...]) -> int:
        if not cycle:
            return 40
        cursor = int(self._store.get_kv(_KV_MAX_RESULTS_CURSOR, 0) or 0)
        chosen = cycle[cursor % len(cycle)]
        self._store.set_kv(_KV_MAX_RESULTS_CURSOR, (cursor + 1) % len(cycle))
        return chosen

    def peek_next_max_results(self, cycle: tuple[int, ...]) -> int:
        if not cycle:
            return 40
        cursor = int(self._store.get_kv(_KV_MAX_RESULTS_CURSOR, 0) or 0)
        return cycle[cursor % len(cycle)]

    # ---------- Post-Call Outcome Recording ----------

    def record_success(self, kind: str, *, now: float | None = None) -> None:
        self._store.record_request(
            kind,
            success=True,
            tz_name=self._tz_name,
            http_status=200,
            now=now,
        )
        self._store.set_kv(_KV_CONSECUTIVE_ERRORS, 0, now=now)

    def record_error(
        self,
        kind: str,
        exc: ProviderError,
        *,
        now: float | None = None,
    ) -> RiskDecision:
        ts = time.time() if now is None else now
        self._store.record_request(
            kind,
            success=False,
            tz_name=self._tz_name,
            http_status=exc.http_status,
            error_code=exc.code,
            now=ts,
        )

        if exc.risk_level is RiskLevel.L1_CRITICAL:
            self._trip_breaker(
                level=RiskLevel.L1_CRITICAL,
                reason=f"{exc.code}: {exc}",
                manual_reset_required=True,
                now=ts,
            )
            if isinstance(exc, RiskVerificationError):
                tip = (
                    "🚨 触发小红书安全验证（L1 熔断），已立即停止本轮并暂停定时任务！\n"
                    f"原因: {exc}\n"
                    "处理建议：暂停操作一段时间，用手机 App 确认小号状态后，使用 /login_qr 或 /update_cookie 重新登录，再发 /start_tasks 恢复。"
                )
            elif isinstance(exc, LoginRequiredError):
                tip = (
                    "⚠️ 小红书登录态已失效（L1 熔断），已暂停定时任务。\n"
                    f"原因: {exc}\n"
                    "请发送 /login_qr 扫码登录，或发送 /update_cookie 粘贴新 Cookie，再发 /start_tasks 恢复。"
                )
            else:
                tip = f"🚨 触发严重风控（L1 熔断），已暂停定时任务：{exc}"
            return RiskDecision(halt_run=True, pause_scheduler=True, alert_message=tip)

        if exc.risk_level is RiskLevel.L2_RATE_LIMIT:
            cooldown_min = self._config.rate_limit_cooldown_minutes
            self._trip_breaker(
                level=RiskLevel.L2_RATE_LIMIT,
                reason=f"{exc.code}: {exc}",
                manual_reset_required=False,
                cooldown_seconds=cooldown_min * 60,
                now=ts,
            )
            tip = (
                f"⏸️ 触发小红书频率限制（L2 熔断），已暂停定时任务并进入 {cooldown_min} 分钟冷却。\n"
                f"原因: {exc}\n"
                "冷却结束后可发送 /start_tasks 恢复（或发 /risk_reset 提前解除冷却）。"
            )
            return RiskDecision(halt_run=True, pause_scheduler=True, alert_message=tip)

        if exc.risk_level is RiskLevel.L3_SKIP_NOTE:
            # Single note unavailable does not count as systemic risk
            return RiskDecision(halt_run=False, pause_scheduler=False)

        # L4 transient error
        consecutive = int(self._store.get_kv(_KV_CONSECUTIVE_ERRORS, 0) or 0) + 1
        self._store.set_kv(_KV_CONSECUTIVE_ERRORS, consecutive, now=ts)
        if consecutive >= self._config.max_consecutive_transient_errors:
            tip = (
                f"⚠️ 连续 {consecutive} 次请求异常（L4 瞬时错误），为防止盲打已自动暂停定时任务。\n"
                f"最近报错: {exc}\n"
                "请先发 /ping 检查 xiaohongshu-mcp 服务状态，确认正常后发 /start_tasks 恢复。"
            )
            return RiskDecision(halt_run=True, pause_scheduler=True, alert_message=tip)
        return RiskDecision(halt_run=False, pause_scheduler=False)

    # ---------- Status Reporting ----------

    def status_snapshot(self, max_results_cycle: tuple[int, ...], *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        breaker = self.get_breaker_state(now=ts)
        breaker_desc = "正常"
        if breaker is not None:
            level = breaker.get("level", "")
            until_ts = breaker.get("until_ts")
            if until_ts is not None:
                until_str = datetime.fromtimestamp(
                    float(until_ts), tz=ZoneInfo(self._tz_name)
                ).strftime("%H:%M:%S")
                breaker_desc = f"已熔断({level}, 冷却至 {until_str})"
            else:
                breaker_desc = f"已熔断({level}, 需人工恢复)"

        return {
            "breaker": breaker_desc,
            "breaker_open": breaker is not None,
            "breaker_reason": (breaker or {}).get("reason", ""),
            "consecutive_transient_errors": int(
                self._store.get_kv(_KV_CONSECUTIVE_ERRORS, 0) or 0
            ),
            "requests_last_10m": self._store.count_recent_requests(600, now=ts),
            "limit_10m": self._config.max_requests_per_10m,
            "requests_last_1h": self._store.count_recent_requests(3600, now=ts),
            "limit_1h": self._config.max_requests_per_hour,
            "daily_searches": self._store.count_daily_requests(
                "search", tz_name=self._tz_name, now=ts
            ),
            "daily_max_searches": self._config.daily_max_searches,
            "daily_details": self._store.count_daily_requests(
                "detail", tz_name=self._tz_name, now=ts
            ),
            "daily_max_details": self._config.daily_max_details,
            "next_max_results": self.peek_next_max_results(max_results_cycle),
        }
