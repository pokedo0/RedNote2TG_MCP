from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from rednote2tg_mcp.adapters.xhs_mcp.cookie_store import CookieStore, parse_cookies_input
from rednote2tg_mcp.adapters.xhs_mcp.url_parser import resolve_note_url
from rednote2tg_mcp.config import AppConfig
from rednote2tg_mcp.exceptions import (
    CircuitBreakerOpenError,
    NoteUnavailableError,
    ProviderError,
    RiskQuotaExceededError,
)
from rednote2tg_mcp.keyword_rules import KeywordRuleEngine
from rednote2tg_mcp.media import MediaDownloader
from rednote2tg_mcp.models import (
    FeedCandidate,
    LoginStatus,
    Note,
    ProviderHealth,
    PublishResult,
    PublishStatus,
    QrCodeSession,
    RunSummary,
    SearchFilters,
)
from rednote2tg_mcp.ports.note_provider import NoteProvider
from rednote2tg_mcp.risk.controller import RiskController
from rednote2tg_mcp.storage.db import StateStore
from rednote2tg_mcp.telegram.publisher import TelegramPublisher

logger = logging.getLogger(__name__)

AlertCallback = Callable[[str], Awaitable[None]]
PauseCallback = Callable[[str], None]


class PublishJobRunner:
    """Core pipeline: Search -> Dedup/Filter -> Rate-limited Detail -> Download -> TG Publish."""

    def __init__(
        self,
        config: AppConfig,
        provider: NoteProvider,
        store: StateStore,
        risk: RiskController,
        rules: KeywordRuleEngine,
        downloader: MediaDownloader,
        publisher: TelegramPublisher,
        cookie_store: CookieStore,
        *,
        on_alert: AlertCallback | None = None,
        on_pause_scheduler: PauseCallback | None = None,
    ) -> None:
        self.config = config
        self.provider = provider
        self.store = store
        self.risk = risk
        self.rules = rules
        self.downloader = downloader
        self.publisher = publisher
        self.cookie_store = cookie_store
        self._on_alert = on_alert
        self._on_pause_scheduler = on_pause_scheduler
        self._run_lock = asyncio.Lock()
        self.last_summary: RunSummary | None = None

    def set_callbacks(
        self,
        *,
        on_alert: AlertCallback | None = None,
        on_pause_scheduler: PauseCallback | None = None,
    ) -> None:
        if on_alert is not None:
            self._on_alert = on_alert
        if on_pause_scheduler is not None:
            self._on_pause_scheduler = on_pause_scheduler

    def update_config(
        self,
        new_config: AppConfig,
        *,
        preloaded_rules_cache: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.config = new_config
        self.risk.update_config(
            new_config.risk_control, timezone_name=new_config.schedule.timezone
        )
        self.rules.update_config(
            new_config.keywords, preloaded_cache=preloaded_rules_cache
        )
        self.publisher.update_options(
            channel_id=new_config.telegram.channel_id,
            retry_after_padding_seconds=new_config.publishing.telegram_retry_after_padding_seconds,
            preserve_xsec_token=new_config.publishing.preserve_xsec_token,
        )
        if hasattr(self.provider, "update_options"):
            self.provider.update_options(
                new_config.xhs_mcp,
                upload_live_photo=new_config.publishing.upload_live_photo,
                max_video_size_mb=new_config.publishing.max_video_size_mb,
            )
        if hasattr(self.downloader, "update_options"):
            self.downloader.update_options(
                max_video_size_mb=new_config.publishing.max_video_size_mb,
            )
        self.cookie_store = CookieStore(
            new_config.xhs_mcp.cookies_path,
            fallback_seed=new_config.xhs_mcp.fallback_fp_seed,
        )

    async def _handle_risk_decision(self, decision: Any) -> None:
        if decision.pause_scheduler and self._on_pause_scheduler is not None:
            self._on_pause_scheduler(decision.alert_message or "risk_control")
        if decision.alert_message and self._on_alert is not None:
            try:
                await self._on_alert(decision.alert_message)
            except Exception:
                logger.exception("发送管理员风控告警失败")

    # ---------- Health / Login / QR / Cookie ----------

    async def ping(self) -> tuple[ProviderHealth, LoginStatus]:
        health = await self.provider.check_health()
        async with self.risk.browser_lock:
            login = await self.provider.check_login_status()
        return health, login

    async def request_login_qrcode(self) -> QrCodeSession:
        async with self.risk.browser_lock:
            return await self.provider.get_login_qrcode()

    async def update_cookie_and_verify(self, raw_cookie_input: str) -> LoginStatus:
        """Parse cookies, atomically write v2 cookies.json preserving seed, and verify live reload."""
        parsed = parse_cookies_input(raw_cookie_input)
        async with self.risk.browser_lock:
            seed, had_previous = self.cookie_store.write_atomic(parsed)
            logger.info(
                "已原子写入 cookies.json (entries=%d, seed=%d)，开始触发 MCP 热重载校验",
                len(parsed),
                seed,
            )
            try:
                status = await self.provider.check_login_status()
            except Exception as exc:
                self.cookie_store.restore_backup(had_previous)
                logger.warning("新 Cookie 校验调用异常，已自动回滚旧 Cookie: %s", exc)
                raise RuntimeError(f"新 Cookie 校验失败（已自动回滚旧文件）: {exc}") from exc

            if not status.is_logged_in:
                self.cookie_store.restore_backup(had_previous)
                logger.warning("新 Cookie 校验未登录，已自动回滚旧 Cookie")
                raise ValueError(
                    "新 Cookie 校验结果为【未登录】，已自动回滚到原来的 cookies.json，请重新复制有效 Cookie。"
                )

            self.cookie_store.clear_backup()
            self.risk.reset_breaker()
            logger.info("新 Cookie 校验通过: username=%s user_id=%s", status.username, status.user_id)
            return status

    # ---------- Single Note Fetch (/note) ----------

    async def fetch_and_publish_single_note(
        self, url_or_text: str, *, target_chat_id: str | int
    ) -> tuple[Note, PublishResult]:
        parsed = await resolve_note_url(url_or_text)
        self.risk.ensure_can_request("detail")

        async with self.risk.browser_lock:
            await self.risk.wait_min_request_gap()
            try:
                note = await self.provider.get_note_detail(parsed.note_id, parsed.xsec_token)
            except ProviderError as exc:
                decision = self.risk.record_error("detail", exc)
                await self._handle_risk_decision(decision)
                raise
            self.risk.record_success("detail")

        try:
            downloaded = await self.downloader.download_note_media(note)
            result = await self.publisher.publish_note(note, downloaded, chat_id=target_chat_id)
            return note, result
        finally:
            self.downloader.cleanup_note_dir(note.note_id)

    # ---------- Scheduled / Manual Collection Run ----------

    async def run_once(self, *, trigger: str = "scheduled") -> RunSummary:
        if self._run_lock.locked():
            logger.info("已有采集任务正在运行，跳过本次触发 (trigger=%s)", trigger)
            summary = RunSummary(quota_skipped=True, quota_reason="已有任务正在运行中")
            return summary

        async with self._run_lock:
            return await self._execute_run(trigger=trigger)

    async def _execute_run(self, *, trigger: str) -> RunSummary:
        started = time.monotonic()
        retry_before = self.publisher.telegram_retry_after_count
        summary = RunSummary()

        self.store.cleanup_expired_notes()
        active_ids = self.store.active_note_ids()
        target_notes = self.config.publishing.notes_per_run
        ttl_days = self.config.dedup.ttl_days

        logger.info("开始执行采集任务: trigger=%s target=%d", trigger, target_notes)

        for search_idx in range(self.config.keywords.max_searches_per_run):
            if summary.published >= target_notes or summary.risk_halted:
                break

            try:
                self.risk.ensure_can_request("search")
            except CircuitBreakerOpenError as exc:
                summary.risk_halted = True
                summary.risk_reason = str(exc)
                logger.warning("风控熔断生效中，跳过本轮采集: %s", exc)
                break
            except RiskQuotaExceededError as exc:
                summary.quota_skipped = True
                summary.quota_reason = str(exc)
                logger.info("触发本地配额保护，跳过本轮采集: %s", exc)
                break

            query = await self.rules.generate_query()
            max_results = self.risk.next_max_results(self.config.keywords.max_results_cycle)
            filters = SearchFilters(
                sort_by=self.config.keywords.sort_by,
                note_type=self.config.keywords.note_type,
                publish_time=query.publish_time,
                search_scope=self.config.keywords.search_scope,
                location=self.config.keywords.location,
            )

            summary.rule_name = query.rule_name
            summary.keyword = query.keyword
            summary.publish_time = query.publish_time
            summary.max_results = max_results

            logger.info(
                "发起关键词搜索 (%d/%d): rule=%s keyword=%r time=%s max_results=%d",
                search_idx + 1,
                self.config.keywords.max_searches_per_run,
                query.rule_name,
                query.keyword,
                query.publish_time,
                max_results,
            )

            async with self.risk.browser_lock:
                await self.risk.wait_min_request_gap()
                try:
                    search_res = await self.provider.search_notes(
                        query.keyword, max_results=max_results, filters=filters
                    )
                except ProviderError as exc:
                    decision = self.risk.record_error("search", exc)
                    await self._handle_risk_decision(decision)
                    if decision.halt_run:
                        summary.risk_halted = True
                        summary.risk_reason = f"{exc.code}: {exc}"
                    logger.warning("关键词搜索失败: code=%s err=%s", exc.code, exc)
                    break
                self.risk.record_success("search")

            summary.returned_count += len(search_res.candidates)
            eligible: list[FeedCandidate] = []
            for cand in search_res.candidates:
                if cand.note_id in active_ids:
                    summary.dedup_skipped += 1
                    continue
                if cand.interactions.is_low_interaction():
                    summary.low_interaction_skipped += 1
                    self.store.mark_note(
                        cand.note_id,
                        PublishStatus.FILTERED,
                        ttl_days=ttl_days,
                        reason="low_interaction",
                        keyword=query.keyword,
                    )
                    active_ids.add(cand.note_id)
                    continue
                if not cand.xsec_token:
                    logger.debug("候选笔记缺少 xsec_token，跳过: note_id=%s", cand.note_id)
                    continue
                eligible.append(cand)

            logger.info(
                "搜索筛选完成: returned=%d dedup=%d low_interact=%d eligible=%d scrolls=%d stop=%s",
                len(search_res.candidates),
                summary.dedup_skipped,
                summary.low_interaction_skipped,
                len(eligible),
                search_res.scroll_rounds,
                search_res.stop_reason or "-",
            )

            if not eligible:
                continue

            await self.risk.sleep_pre_detail()

            fetched_in_search = 0
            pending_retry_after: float | None = None
            for cand in eligible:
                if summary.published >= target_notes or summary.risk_halted:
                    break

                try:
                    self.risk.ensure_can_request("detail")
                except CircuitBreakerOpenError as exc:
                    summary.risk_halted = True
                    summary.risk_reason = str(exc)
                    break
                except RiskQuotaExceededError as exc:
                    summary.quota_skipped = True
                    summary.quota_reason = str(exc)
                    logger.info("详情抓取触发本地配额保护，提前结束本轮: %s", exc)
                    break

                if pending_retry_after is not None:
                    cooldown = (
                        pending_retry_after
                        + self.config.publishing.telegram_retry_after_padding_seconds
                    )
                    logger.warning(
                        "上一篇触发 Telegram 限流，进入跨笔记冷却 %.1fs 再继续", cooldown
                    )
                    await asyncio.sleep(cooldown)
                    pending_retry_after = None

                if fetched_in_search > 0:
                    await self.risk.sleep_between_details()

                async with self.risk.browser_lock:
                    await self.risk.wait_min_request_gap()
                    try:
                        note = await self.provider.get_note_detail(cand.note_id, cand.xsec_token)
                    except NoteUnavailableError as exc:
                        self.risk.record_error("detail", exc)
                        summary.note_unavailable += 1
                        self.store.mark_note(
                            cand.note_id,
                            PublishStatus.FILTERED,
                            ttl_days=ttl_days,
                            reason=f"unavailable: {exc.code}",
                            keyword=query.keyword,
                        )
                        active_ids.add(cand.note_id)
                        logger.info("笔记不可用已跳过: note_id=%s err=%s", cand.note_id, exc)
                        fetched_in_search += 1
                        continue
                    except ProviderError as exc:
                        decision = self.risk.record_error("detail", exc)
                        await self._handle_risk_decision(decision)
                        logger.warning(
                            "详情抓取失败: note_id=%s code=%s err=%s",
                            cand.note_id,
                            exc.code,
                            exc,
                        )
                        if decision.halt_run:
                            summary.risk_halted = True
                            summary.risk_reason = f"{exc.code}: {exc}"
                            break
                        fetched_in_search += 1
                        continue

                    self.risk.record_success("detail")

                fetched_in_search += 1
                summary.details_fetched += 1

                # Download immediately while signed video masterUrl is fresh, then publish
                pub_result: PublishResult
                media_count = 0
                try:
                    downloaded = await self.downloader.download_note_media(note)
                    media_count = len(downloaded)
                    pub_result = await self.publisher.publish_note(note, downloaded)
                except Exception as exc:
                    logger.warning(
                        "媒体下载或发布异常: note_id=%s err=%s", note.note_id, exc
                    )
                    pub_result = PublishResult(PublishStatus.FAILED, error_message=str(exc))
                finally:
                    self.downloader.cleanup_note_dir(note.note_id)

                active_ids.add(note.note_id)
                if pub_result.status is PublishStatus.SENT:
                    summary.published += 1
                    summary.media_published += media_count
                    self.store.mark_note(
                        note.note_id,
                        PublishStatus.SENT,
                        ttl_days=ttl_days,
                        keyword=query.keyword,
                        telegram_message_ids=pub_result.telegram_message_ids,
                    )
                    logger.info(
                        "发布成功 (%d/%d): note_id=%s title=%r media=%d msg_ids=%s",
                        summary.published,
                        target_notes,
                        note.note_id,
                        note.display_title,
                        media_count,
                        pub_result.telegram_message_ids,
                    )
                    if (
                        summary.published < target_notes
                        and self.config.publishing.note_interval_seconds > 0
                    ):
                        await asyncio.sleep(self.config.publishing.note_interval_seconds)
                else:
                    summary.failed += 1
                    pending_retry_after = pub_result.retry_after_seconds
                    self.store.mark_note(
                        note.note_id,
                        PublishStatus.FAILED,
                        ttl_days=ttl_days,
                        reason=pub_result.error_message[:200],
                        keyword=query.keyword,
                    )
                    logger.warning(
                        "发布失败: note_id=%s err=%s", note.note_id, pub_result.error_message
                    )

        summary.elapsed_seconds = time.monotonic() - started
        summary.telegram_retry_after_count = (
            self.publisher.telegram_retry_after_count - retry_before
        )
        self.last_summary = summary
        logger.info("本轮采集任务结束:\n%s", summary.format_report())

        if (
            self.config.debug_enabled
            and summary.published > 0
            and self._on_alert is not None
        ):
            try:
                await self._on_alert(
                    f"🛠️ [Debug 汇总 | trigger={trigger}]\n{summary.format_report()}"
                )
            except Exception:
                logger.exception("发送管理员 Debug 汇总失败")

        return summary
