from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from aiogram import Dispatcher, F
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, Message

from rednote2tg_mcp.adapters.xhs_mcp.cookie_store import CookieValidationError
from rednote2tg_mcp.config import AppConfig, load_config
from rednote2tg_mcp.exceptions import CircuitBreakerOpenError, ProviderError
from rednote2tg_mcp.keyword_rules import KeywordRuleEngine
from rednote2tg_mcp.models import PublishStatus
from rednote2tg_mcp.runner import PublishJobRunner
from rednote2tg_mcp.scheduler import TaskScheduler

logger = logging.getLogger(__name__)


def unsupported_reload_changes(old: AppConfig, new: AppConfig) -> list[str]:
    changes: list[str] = []
    if old.telegram.bot_token != new.telegram.bot_token:
        changes.append("telegram.bot_token")
    if old.telegram.proxy != new.telegram.proxy:
        changes.append("telegram.proxy")
    if old.telegram.admin_user_ids != new.telegram.admin_user_ids:
        changes.append("telegram.admin_user_ids")
    if old.storage != new.storage:
        changes.append("storage")
    if old.logging != new.logging:
        changes.append("logging")
    return changes


async def reload_runtime_config(runtime: BotRuntime) -> tuple[AppConfig, int]:
    """Validate config & preload all rule files BEFORE mutating live runtime state."""
    new_cfg = load_config(runtime.config_path)
    blocked = unsupported_reload_changes(runtime.config, new_cfg)
    if blocked:
        raise ValueError(f"以下配置变化需要重启容器才能生效: {', '.join(blocked)}")

    staging_engine = KeywordRuleEngine(new_cfg.keywords)
    preloaded = await staging_engine.preload_all(force_refresh=True)

    # All validation & remote fetches succeeded -> commit atomically
    runtime.config = new_cfg
    runtime.runner.update_config(new_cfg, preloaded_rules_cache=preloaded)
    runtime.scheduler.update_config(new_cfg.schedule)
    return new_cfg, len(preloaded)


@dataclass
class BotRuntime:
    config: AppConfig
    config_path: Path
    runner: PublishJobRunner
    scheduler: TaskScheduler
    awaiting_cookie_users: set[int] = field(default_factory=set)

    def is_admin(self, user_id: int | None) -> bool:
        if not self.config.telegram.admin_user_ids:
            return True
        return user_id is not None and user_id in self.config.telegram.admin_user_ids


def _extract_command_arg(text: str | None) -> str:
    raw = (text or "").strip()
    parts = raw.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def register_bot_handlers(dispatcher: Dispatcher, runtime: BotRuntime) -> None:
    async def _guard_admin(message: Message) -> bool:
        uid = message.from_user.id if message.from_user else None
        if not runtime.is_admin(uid):
            await message.reply("无权限操作此机器人。")
            return False
        return True

    async def _guard_private(message: Message, command_name: str) -> bool:
        chat_type = getattr(getattr(message, "chat", None), "type", None)
        if chat_type is not None and chat_type != "private":
            await message.reply(f"为保护隐私与账号安全，请私聊机器人使用 {command_name}。")
            return False
        return True

    @dispatcher.message(Command("start", "help"))
    async def cmd_help(message: Message) -> None:
        if not await _guard_admin(message):
            return
        text = (
            "🤖 RedNote2Tg_MCP 控制面板\n\n"
            "/status - 查看运行状态、风控配额与下次调度\n"
            "/run_once - 立即手动跑一轮采集并发布到频道\n"
            "/start_tasks - 启动/恢复定时采集\n"
            "/stop_tasks - 暂停定时采集\n"
            "/ping - 检测 xiaohongshu-mcp 服务与小红书登录态\n"
            "/note <链接> - 私聊抓取单篇小红书笔记（支持 xhslink 短链）\n"
            "/update_cookie - 粘贴更新 Cookie（支持 Header 字符串或 Cookie-Editor JSON）\n"
            "/login_qr - 获取小红书登录二维码，直接在手机 App 扫码登录\n"
            "/reload - 热重载 config.yaml 与关键词规则文件\n"
            "/risk_reset - 人工解除风控熔断并清零连续错误计数"
        )
        await message.reply(text)

    @dispatcher.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        if not await _guard_admin(message):
            return
        snap = runtime.runner.risk.status_snapshot(runtime.config.keywords.max_results_cycle)
        dedup_counts = runtime.runner.store.count_notes_by_status()
        sched_state = (
            f"已暂停 ({runtime.scheduler.pause_reason or '手动'})"
            if runtime.scheduler.is_paused
            else "运行中"
        )
        next_run = runtime.scheduler.next_run_time
        next_run_str = next_run.strftime("%Y-%m-%d %H:%M:%S") if next_run else "-"
        daily_search_cap = snap["daily_max_searches"] or "不限"
        daily_detail_cap = snap["daily_max_details"] or "不限"

        lines = [
            "📊 系统状态",
            f"定时调度: {sched_state}",
            f"下次执行: {next_run_str}",
            f"静默时段: {runtime.config.schedule.quiet_window.start}-{runtime.config.schedule.quiet_window.end}",
            f"风控熔断: {snap['breaker']}",
            f"10分钟请求: {snap['requests_last_10m']}/{snap['limit_10m']} | 1小时请求: {snap['requests_last_1h']}/{snap['limit_1h']}",
            f"今日搜索: {snap['daily_searches']}/{daily_search_cap} | 今日详情: {snap['daily_details']}/{daily_detail_cap}",
            f"下轮搜索条数: {snap['next_max_results']} (轮换池 {list(runtime.config.keywords.max_results_cycle)})",
            f"连续瞬时错误: {snap['consecutive_transient_errors']}/{runtime.config.risk_control.max_consecutive_transient_errors}",
            f"有效去重记录(14天): 已发={dedup_counts.get('sent', 0)} 过滤={dedup_counts.get('filtered', 0)} 失败={dedup_counts.get('failed', 0)}",
        ]
        if snap["breaker_open"] and snap["breaker_reason"]:
            lines.append(f"熔断详情: {snap['breaker_reason'][:180]}")
        if runtime.runner.last_summary is not None:
            lines.append("\n最近一轮记录:\n" + runtime.runner.last_summary.format_report())
        await message.reply("\n".join(lines))

    @dispatcher.message(Command("run_once"))
    async def cmd_run_once(message: Message) -> None:
        if not await _guard_admin(message):
            return
        await message.reply("⏳ 正在执行一轮采集与发布，请稍候...")
        try:
            summary = await runtime.runner.run_once(trigger="manual")
            await message.reply("✅ 本轮执行完成：\n" + summary.format_report())
        except Exception as exc:
            logger.exception("手动执行 /run_once 失败")
            await message.reply(f"❌ 执行失败: {exc}")

    @dispatcher.message(Command("start_tasks"))
    async def cmd_start_tasks(message: Message) -> None:
        if not await _guard_admin(message):
            return
        breaker = runtime.runner.risk.get_breaker_state()
        if breaker is not None and breaker.get("manual_reset_required"):
            await message.reply(
                "⚠️ 当前处于 L1 风控/登录熔断状态，请先使用 /login_qr 或 /update_cookie 重新登录，"
                "或确认账号安全后发送 /risk_reset 解除熔断，再发 /start_tasks。"
            )
            return
        next_dt = runtime.scheduler.resume()
        await message.reply(
            f"▶️ 定时采集任务已启动，下次执行时间: {next_dt.strftime('%Y-%m-%d %H:%M:%S')}"
        )

    @dispatcher.message(Command("stop_tasks"))
    async def cmd_stop_tasks(message: Message) -> None:
        if not await _guard_admin(message):
            return
        runtime.scheduler.pause("管理员手动暂停")
        await message.reply("⏸️ 定时采集任务已暂停。")

    @dispatcher.message(Command("risk_reset"))
    async def cmd_risk_reset(message: Message) -> None:
        if not await _guard_admin(message):
            return
        runtime.runner.risk.reset_breaker()
        await message.reply("🔓 已清除风控熔断状态与连续错误计数。如需恢复定时采集请发 /start_tasks。")

    @dispatcher.message(Command("ping"))
    async def cmd_ping(message: Message) -> None:
        if not await _guard_admin(message):
            return
        await message.reply("🔍 正在检测 xiaohongshu-mcp 服务与登录状态...")
        try:
            health, login = await runtime.runner.ping()
            login_str = (
                f"已登录 ({login.username or '未知昵称'} / {login.user_id or '-'})"
                if login.is_logged_in
                else "未登录或 Cookie 已失效"
            )
            await message.reply(
                f"服务状态: {'正常' if health.healthy else '异常'} ({health.service} {health.version})\n"
                f"小红书登录态: {login_str}"
            )
        except Exception as exc:
            logger.warning("/ping 检测失败: %s", exc)
            await message.reply(f"❌ 检测失败: {exc}")

    @dispatcher.message(Command("login_qr"))
    async def cmd_login_qr(message: Message) -> None:
        if not await _guard_admin(message):
            return
        if not await _guard_private(message, "/login_qr"):
            return
        await message.reply("📱 正在向 xiaohongshu-mcp 申请登录二维码，请稍候...")
        try:
            qr = await runtime.runner.request_login_qrcode()
        except Exception as exc:
            logger.exception("/login_qr 获取二维码失败")
            await message.reply(f"❌ 获取二维码失败: {exc}")
            return

        if qr.is_logged_in:
            runtime.runner.risk.reset_breaker()
            await message.reply("✅ 当前已经是登录状态，无需扫码。")
            return
        if not qr.image_bytes:
            await message.reply("❌ 未获取到二维码图片数据，请稍后重试。")
            return

        ext = "png" if "png" in qr.image_mime else "jpg"
        photo = BufferedInputFile(qr.image_bytes, filename=f"xhs_login_qr.{ext}")
        caption = (
            f"📱 请在 {qr.timeout or '4分钟'} 内使用手机【小红书 App】扫码并确认登录。\n"
            "扫码成功后 xiaohongshu-mcp 会自动保存 Cookie 并刷新会话，随后发 /ping 验证即可。"
        )
        await message.reply_photo(photo=photo, caption=caption)

    @dispatcher.message(Command("note"))
    async def cmd_note(message: Message) -> None:
        if not await _guard_admin(message):
            return
        if not await _guard_private(message, "/note"):
            return
        arg = _extract_command_arg(message.text)
        if not arg:
            await message.reply("用法：/note <小红书笔记链接或分享口令>")
            return
        await message.reply("⏳ 正在解析链接并抓取笔记详情...")
        try:
            note, result = await runtime.runner.fetch_and_publish_single_note(
                arg, target_chat_id=message.chat.id
            )
            if result.status is not PublishStatus.SENT:
                await message.reply(f"❌ 笔记发送失败 ({note.note_id}): {result.error_message}")
        except CircuitBreakerOpenError as exc:
            await message.reply(f"🚫 当前处于风控熔断状态，已拦截请求：{exc}")
        except (ValueError, ProviderError) as exc:
            await message.reply(f"❌ 抓取失败: {exc}")
        except Exception as exc:
            logger.exception("/note 处理异常")
            await message.reply(f"❌ 处理异常: {exc}")

    @dispatcher.message(Command("reload"))
    async def cmd_reload(message: Message) -> None:
        if not await _guard_admin(message):
            return
        try:
            new_cfg, loaded_rules = await reload_runtime_config(runtime)
            await message.reply(
                f"♻️ 配置与规则已热重载成功！\n"
                f"已加载规则组: {loaded_rules} 个 | 每轮目标: {new_cfg.publishing.notes_per_run} 篇\n"
                f"搜索条数轮换池: {list(new_cfg.keywords.max_results_cycle)} | 保留 xsec_token: {new_cfg.publishing.preserve_xsec_token}"
            )
        except Exception as exc:
            logger.exception("/reload 失败")
            await message.reply(f"❌ 热重载失败（原配置保持不变）: {exc}")

    @dispatcher.message(Command("update_cookie"))
    async def cmd_update_cookie(message: Message) -> None:
        if not await _guard_admin(message):
            return
        if not await _guard_private(message, "/update_cookie"):
            return
        uid = message.from_user.id if message.from_user else 0
        arg = _extract_command_arg(message.text)
        if arg:
            await _try_delete_sensitive_message(message)
            await _apply_cookie_update(message, runtime, arg)
            return
        runtime.awaiting_cookie_users.add(uid)
        await message.reply(
            "🍪 请直接发送新的小红书 Cookie（支持浏览器复制的 Header 字符串，或 Cookie-Editor 导出的 JSON 数组）。\n"
            "发送 /cancel 可取消；校验失败时会自动回滚到旧 Cookie，且不会改变浏览器指纹 seed。"
        )

    @dispatcher.message(Command("cancel"))
    async def cmd_cancel(message: Message) -> None:
        if not await _guard_admin(message):
            return
        uid = message.from_user.id if message.from_user else 0
        if uid in runtime.awaiting_cookie_users:
            runtime.awaiting_cookie_users.discard(uid)
            await message.reply("已取消 Cookie 更新。")

    @dispatcher.message(F.text)
    async def handle_pending_cookie(message: Message) -> None:
        uid = message.from_user.id if message.from_user else None
        if uid is None or uid not in runtime.awaiting_cookie_users:
            return
        if not await _guard_admin(message):
            return
        runtime.awaiting_cookie_users.discard(uid)
        raw = message.text or ""
        await _try_delete_sensitive_message(message)
        await _apply_cookie_update(message, runtime, raw)


async def _try_delete_sensitive_message(message: Message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


async def _apply_cookie_update(message: Message, runtime: BotRuntime, raw_cookie: str) -> None:
    await message.answer("🔄 正在写入 cookies.json（保留指纹 seed）并触发 xiaohongshu-mcp 校验...")
    try:
        status = await runtime.runner.update_cookie_and_verify(raw_cookie)
        await message.answer(
            f"✅ Cookie 更新并热加载成功！\n"
            f"当前账号: {status.username or '未知昵称'} ({status.user_id or '-'})\n"
            "风控熔断已自动重置；如定时任务处于暂停状态，可发 /start_tasks 恢复。"
        )
    except CookieValidationError as exc:
        await message.answer(f"❌ Cookie 格式校验未通过: {exc}")
    except Exception as exc:
        logger.warning("Cookie 更新失败: %s", exc)
        await message.answer(f"❌ Cookie 更新失败: {exc}")
