from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.types import BotCommand

from rednote2tg_mcp.adapters.xhs_mcp.client import XhsMcpClient
from rednote2tg_mcp.adapters.xhs_mcp.cookie_store import CookieStore
from rednote2tg_mcp.config import AppConfig, load_config
from rednote2tg_mcp.keyword_rules import KeywordRuleEngine
from rednote2tg_mcp.logging_setup import configure_logging
from rednote2tg_mcp.media import MediaDownloader
from rednote2tg_mcp.risk.controller import RiskController
from rednote2tg_mcp.runner import PublishJobRunner
from rednote2tg_mcp.scheduler import TaskScheduler
from rednote2tg_mcp.storage.db import StateStore
from rednote2tg_mcp.telegram.bot import BotRuntime, register_bot_handlers
from rednote2tg_mcp.telegram.publisher import TelegramPublisher

logger = logging.getLogger(__name__)


def _create_bot(config: AppConfig) -> Bot:
    if config.telegram.proxy:
        session = AiohttpSession(proxy=config.telegram.proxy)
        logger.info("Telegram Bot 已启用独立代理")
        return Bot(token=config.telegram.bot_token, session=session)
    return Bot(token=config.telegram.bot_token)


async def _notify_admins(bot: Bot, admin_ids: tuple[int, ...], text: str) -> None:
    if not admin_ids:
        logger.warning("未配置 admin_user_ids，跳过管理员通知: %s", text[:120])
        return
    for uid in admin_ids:
        try:
            await bot.send_message(chat_id=uid, text=text)
        except Exception:
            logger.exception("发送通知给管理员 %s 失败", uid)


async def async_main(config_path: str | Path | None = None) -> None:
    resolved_path = Path(
        config_path
        or os.environ.get("REDNOTE2TG_CONFIG", "").strip()
        or "config/config.yaml"
    )
    config = load_config(resolved_path)
    configure_logging(config.logging)
    logger.info("启动 RedNote2Tg_MCP，配置文件: %s", resolved_path)

    bot = _create_bot(config)
    dispatcher = Dispatcher()
    store = StateStore(config.storage.sqlite_path)
    provider = XhsMcpClient(
        config.xhs_mcp,
        upload_live_photo=config.publishing.upload_live_photo,
        max_video_size_mb=config.publishing.max_video_size_mb,
    )
    cookie_store = CookieStore(
        config.xhs_mcp.cookies_path,
        fallback_seed=config.xhs_mcp.fallback_fp_seed,
    )
    risk = RiskController(
        config.risk_control,
        store,
        timezone_name=config.schedule.timezone,
    )
    rules = KeywordRuleEngine(config.keywords)
    downloader = MediaDownloader(
        config.storage.media_temp_dir,
        max_video_size_mb=config.publishing.max_video_size_mb,
    )
    publisher = TelegramPublisher(
        bot,
        config.telegram.channel_id,
        retry_after_padding_seconds=config.publishing.telegram_retry_after_padding_seconds,
        preserve_xsec_token=config.publishing.preserve_xsec_token,
    )

    runner = PublishJobRunner(
        config=config,
        provider=provider,
        store=store,
        risk=risk,
        rules=rules,
        downloader=downloader,
        publisher=publisher,
        cookie_store=cookie_store,
    )
    scheduler = TaskScheduler(
        config.schedule,
        run_callback=lambda: runner.run_once(trigger="scheduled"),
    )

    async def alert_admins(msg: str) -> None:
        await _notify_admins(bot, runtime.config.telegram.admin_user_ids, msg)

    runner.set_callbacks(
        on_alert=alert_admins,
        on_pause_scheduler=lambda reason: scheduler.pause(reason),
    )

    runtime = BotRuntime(
        config=config,
        config_path=resolved_path,
        runner=runner,
        scheduler=scheduler,
    )
    register_bot_handlers(dispatcher, runtime)

    try:
        # Preflight check: enter degraded paused mode cleanly instead of crash-looping
        start_paused = False
        pause_reason = ""

        breaker = risk.get_breaker_state()
        if breaker is not None:
            start_paused = True
            pause_reason = f"启动前已有生效的风控熔断: {breaker.get('level')}"
            await alert_admins(
                f"⚠️ 启动检测到未解除的风控熔断（{breaker.get('level')}），定时任务保持暂停。\n"
                f"原因: {breaker.get('reason')}\n"
                "请处理后发 /risk_reset 与 /start_tasks 恢复。"
            )
        else:
            try:
                health, login = await runner.ping()
                if not health.healthy or not login.is_logged_in:
                    start_paused = True
                    pause_reason = "启动检测未登录或 MCP 不健康"
                    await alert_admins(
                        "⚠️ 启动降级模式：xiaohongshu-mcp 未登录或服务未就绪，定时任务已暂停。\n"
                        "请发 /login_qr 扫码登录，或发 /update_cookie 粘贴 Cookie，再发 /start_tasks 恢复。"
                    )
                else:
                    logger.info(
                        "启动预检通过: service=%s user=%s", health.service, login.username or "-"
                    )
            except Exception as exc:
                start_paused = True
                pause_reason = f"启动预检无法连接 MCP: {exc}"
                logger.warning(pause_reason)
                await alert_admins(
                    f"⚠️ 启动降级模式：暂时无法连接 xiaohongshu-mcp（{exc}），定时任务已暂停。\n"
                    "待服务就绪后发 /ping 验证，再发 /start_tasks 恢复。"
                )

        scheduler.start(paused=start_paused, pause_reason=pause_reason)

        await bot.set_my_commands(
            [
                BotCommand(command="status", description="查看系统状态与风控配额"),
                BotCommand(command="run_once", description="立即运行一次采集和发布"),
                BotCommand(command="start_tasks", description="开始/恢复定时采集"),
                BotCommand(command="stop_tasks", description="暂停定时采集"),
                BotCommand(command="ping", description="检测 MCP 服务与登录状态"),
                BotCommand(command="note", description="私聊抓取单篇小红书笔记"),
                BotCommand(command="update_cookie", description="粘贴更新小红书 Cookie"),
                BotCommand(command="login_qr", description="获取扫码登录二维码"),
                BotCommand(command="reload", description="热重载配置与规则"),
                BotCommand(command="risk_reset", description="解除风控熔断状态"),
            ]
        )
        await dispatcher.start_polling(bot)
    finally:
        scheduler.shutdown()
        await provider.close()
        await downloader.close()
        await bot.session.close()
        store.close()


def run() -> None:
    cfg = sys.argv[1] if len(sys.argv) > 1 else None
    asyncio.run(async_main(cfg))


if __name__ == "__main__":
    run()
