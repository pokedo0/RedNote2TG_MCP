from __future__ import annotations

import logging
import random
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger

from rednote2tg_mcp.config import QuietWindowConfig, ScheduleConfig

logger = logging.getLogger(__name__)

_JOB_ID = "rednote2tg_mcp_periodic_collect"


def compute_next_run_time(
    now: datetime,
    config: ScheduleConfig,
    *,
    rng: random.Random | None = None,
) -> datetime:
    """Compute next run timestamp with +/- jitter, skipping quiet_window if landed inside."""
    r = rng or random.Random()
    jitter = r.uniform(-config.jitter_minutes, config.jitter_minutes) if config.jitter_minutes > 0 else 0.0
    delay_minutes = max(5.0, config.interval_minutes + jitter)
    candidate = now + timedelta(minutes=delay_minutes)
    return _adjust_for_quiet_window(candidate, config.quiet_window, r)


def _adjust_for_quiet_window(
    dt_obj: datetime, quiet: QuietWindowConfig, rng: random.Random
) -> datetime:
    bounds = quiet.as_minutes()
    if bounds is None:
        return dt_obj
    start_min, end_min = bounds
    cur_min = dt_obj.hour * 60 + dt_obj.minute
    if start_min < end_min:
        in_quiet = start_min <= cur_min < end_min
    else:
        in_quiet = cur_min >= start_min or cur_min < end_min
    if not in_quiet:
        return dt_obj

    wake = dt_obj.replace(
        hour=end_min // 60, minute=end_min % 60, second=0, microsecond=0
    )
    if wake <= dt_obj:
        wake += timedelta(days=1)
    # Add 1~10 minutes wake-up jitter so the bot never fires right on the exact hour
    wake += timedelta(seconds=rng.uniform(60.0, 600.0))
    return wake


class TaskScheduler:
    """Self-rescheduling jittered scheduler with quiet-window support and clean pause/resume."""

    def __init__(
        self,
        config: ScheduleConfig,
        run_callback: Callable[[], Awaitable[object]],
        *,
        rng: random.Random | None = None,
    ) -> None:
        self._config = config
        self._run_callback = run_callback
        self._rng = rng or random.Random()
        self._tz = ZoneInfo(config.timezone)
        self._scheduler = AsyncIOScheduler(timezone=self._tz)
        self._paused = False
        self._pause_reason = ""
        self._started = False

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def pause_reason(self) -> str:
        return self._pause_reason

    @property
    def next_run_time(self) -> datetime | None:
        if self._paused or not self._started:
            return None
        job = self._scheduler.get_job(_JOB_ID)
        return job.next_run_time if job else None

    def start(self, *, paused: bool = False, pause_reason: str = "") -> None:
        self._paused = paused
        self._pause_reason = pause_reason if paused else ""
        if not self._started:
            self._scheduler.start()
            self._started = True
        if not self._paused:
            self._schedule_next()

    def pause(self, reason: str = "manual") -> None:
        self._paused = True
        self._pause_reason = reason
        if self._started and self._scheduler.get_job(_JOB_ID):
            self._scheduler.remove_job(_JOB_ID)
        logger.warning("定时采集任务已暂停: reason=%s", reason)

    def resume(self) -> datetime:
        self._paused = False
        self._pause_reason = ""
        next_dt = self._schedule_next()
        logger.info("定时采集任务已恢复，下次执行: %s", next_dt.strftime("%Y-%m-%d %H:%M:%S"))
        return next_dt

    def update_config(self, config: ScheduleConfig) -> None:
        self._config = config
        self._tz = ZoneInfo(config.timezone)
        if self._started and not self._paused:
            self._schedule_next()

    def shutdown(self) -> None:
        if self._started:
            try:
                self._scheduler.shutdown(wait=False)
            except Exception:
                logger.exception("关闭调度器失败")
            self._started = False

    def _schedule_next(self) -> datetime:
        now = datetime.now(tz=self._tz)
        next_dt = compute_next_run_time(now, self._config, rng=self._rng)
        self._scheduler.add_job(
            self._job_wrapper,
            trigger=DateTrigger(run_date=next_dt, timezone=self._tz),
            id=_JOB_ID,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        logger.info("已安排下一次定时采集: %s", next_dt.strftime("%Y-%m-%d %H:%M:%S"))
        return next_dt

    async def _job_wrapper(self) -> None:
        if self._paused:
            return
        try:
            await self._run_callback()
        except Exception:
            logger.exception("定时任务执行出现未捕获异常")
        finally:
            if not self._paused and self._started:
                self._schedule_next()
