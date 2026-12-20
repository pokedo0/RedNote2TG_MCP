from __future__ import annotations

import asyncio
import logging
import re
from html import escape
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods.base import TelegramMethod
from aiogram.types import Message

from rednote2tg_mcp.models import DownloadedMedia, MediaType, Note, PublishResult, PublishStatus

logger = logging.getLogger(__name__)

_DESCRIPTION_MAX_CHARS = 130
_DESCRIPTION_MAX_LINES = 6
_TRUNCATION_MARKER = "...."
_TOPIC_PATTERN = re.compile(r"#([^#\[\]\r\n]+?)\[话题\]#")
_INLINE_SPACE_PATTERN = re.compile(r"[ \t\f\v]+")


class RawSendMediaGroup(TelegramMethod[list[Message]]):
    __returning__: ClassVar[Any] = list[Message]
    __api_method__: ClassVar[str] = "sendMediaGroup"

    chat_id: str
    media: list[dict[str, Any]]
    reply_to_message_id: int | None = None


def format_note_url(url: str, *, preserve_xsec_token: bool = True) -> str:
    parts = urlsplit(url)
    if not parts.query and not parts.fragment:
        return url
    if not preserve_xsec_token:
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    preserved = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k in ("xsec_token", "xsec_source") and v
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(preserved), ""))


def render_caption(note: Note, *, preserve_xsec_token: bool = True) -> str:
    description, topics = _format_description_and_topics(note.description)
    lines = [f"<b>{escape(note.display_title)}</b>"]
    if description:
        lines.append(escape(description))
    if topics:
        lines.append(f"<blockquote><b>{escape(' '.join(topics))}</b></blockquote>")
    counts = _counts_line(note)
    if counts:
        lines.append(counts)
    link_url = format_note_url(note.url, preserve_xsec_token=preserve_xsec_token)
    lines.append(f'<a href="{escape(link_url, quote=True)}">原文</a>')
    return "\n".join(lines)


def chunk_media(media: list[DownloadedMedia], size: int = 10) -> list[list[DownloadedMedia]]:
    return [media[i : i + size] for i in range(0, len(media), size)]


def _format_description_and_topics(description: str) -> tuple[str, list[str]]:
    topics: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        topic = match.group(1).strip()
        if topic:
            topics.append(f"#{topic}")
        return " "

    cleaned_desc = _TOPIC_PATTERN.sub(_collect, description or "")
    return _truncate_description(_clean_description(cleaned_desc)), topics


def _clean_description(description: str) -> str:
    lines = []
    for raw_line in description.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = _INLINE_SPACE_PATTERN.sub(" ", raw_line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def _truncate_description(description: str) -> str:
    lines = description.splitlines()
    truncated = len(lines) > _DESCRIPTION_MAX_LINES
    text = "\n".join(lines[:_DESCRIPTION_MAX_LINES])
    if len(text) > _DESCRIPTION_MAX_CHARS:
        text = text[: _DESCRIPTION_MAX_CHARS - len(_TRUNCATION_MARKER)].rstrip()
        truncated = True
    if truncated:
        text = text[: _DESCRIPTION_MAX_CHARS - len(_TRUNCATION_MARKER)].rstrip()
        return f"{text}{_TRUNCATION_MARKER}"
    return text


def _counts_line(note: Note) -> str:
    parts = []
    if note.liked_count is not None:
        parts.append(f"赞 {escape(str(note.liked_count))}")
    if note.collected_count is not None:
        parts.append(f"藏 {escape(str(note.collected_count))}")
    if note.comment_count is not None:
        parts.append(f"评 {escape(str(note.comment_count))}")
    if note.share_count is not None:
        parts.append(f"转 {escape(str(note.share_count))}")
    return " / ".join(parts)


def _file_payload(path: Path) -> Any:
    try:
        from aiogram.types import FSInputFile

        return FSInputFile(path)
    except Exception:
        return str(path)


def _can_send_live_photo(item: DownloadedMedia) -> bool:
    return item.item.media_type is MediaType.LIVE_PHOTO and item.live_video_path is not None


def _input_media(item: DownloadedMedia, caption: str | None, parse_mode: str) -> Any:
    payload = _file_payload(item.path)
    try:
        from aiogram.types import InputMediaPhoto, InputMediaVideo

        if item.item.media_type is MediaType.VIDEO:
            return InputMediaVideo(
                media=payload,
                caption=caption,
                parse_mode=parse_mode if caption else None,
                supports_streaming=True,
            )
        return InputMediaPhoto(
            media=payload,
            caption=caption,
            parse_mode=parse_mode if caption else None,
        )
    except Exception:
        media_type = "video" if item.item.media_type is MediaType.VIDEO else "photo"
        result: dict[str, Any] = {
            "type": media_type,
            "media": payload,
            "caption": caption,
            "parse_mode": parse_mode if caption else None,
        }
        if media_type == "video":
            result["supports_streaming"] = True
        return result


def _raw_input_media(item: DownloadedMedia, caption: str | None, parse_mode: str) -> dict[str, Any]:
    if _can_send_live_photo(item) and item.live_video_path is not None:
        return {
            "type": "live_photo",
            "media": _file_payload(item.live_video_path),
            "photo": _file_payload(item.path),
            "caption": caption,
            "parse_mode": parse_mode if caption else None,
        }
    media_type = "video" if item.item.media_type is MediaType.VIDEO else "photo"
    entry: dict[str, Any] = {
        "type": media_type,
        "media": _file_payload(item.path),
        "caption": caption,
        "parse_mode": parse_mode if caption else None,
    }
    if media_type == "video":
        entry["supports_streaming"] = True
    return entry


def _message_ids(messages: Any) -> tuple[int, ...]:
    ids: list[int] = []
    for msg in messages or []:
        mid = getattr(msg, "message_id", None)
        if mid is not None:
            ids.append(int(mid))
    return tuple(ids)


class TelegramPublisher:
    def __init__(
        self,
        bot: Any,
        channel_id: str,
        *,
        parse_mode: str = "HTML",
        retries: int = 2,
        retry_after_padding_seconds: float = 2.0,
        preserve_xsec_token: bool = True,
    ) -> None:
        self.bot = bot
        self.channel_id = channel_id
        self.parse_mode = parse_mode
        self.retries = retries
        self.retry_after_padding_seconds = retry_after_padding_seconds
        self.preserve_xsec_token = preserve_xsec_token
        self.telegram_retry_after_count = 0

    def update_options(
        self,
        *,
        channel_id: str,
        retry_after_padding_seconds: float,
        preserve_xsec_token: bool,
    ) -> None:
        self.channel_id = channel_id
        self.retry_after_padding_seconds = retry_after_padding_seconds
        self.preserve_xsec_token = preserve_xsec_token

    async def publish_note(
        self,
        note: Note,
        media: list[DownloadedMedia],
        *,
        chat_id: str | int | None = None,
    ) -> PublishResult:
        caption = render_caption(note, preserve_xsec_token=self.preserve_xsec_token)
        target_chat = chat_id if chat_id is not None else self.channel_id

        if not media:
            try:
                msg = await self._send_with_retry(
                    self.bot.send_message,
                    target_chat,
                    caption,
                    parse_mode=self.parse_mode,
                )
                return PublishResult(PublishStatus.SENT, _message_ids([msg]))
            except TelegramRetryAfter as exc:
                return PublishResult(
                    PublishStatus.FAILED,
                    error_message=str(exc),
                    retry_after_seconds=float(exc.retry_after),
                )
            except Exception as exc:
                return PublishResult(PublishStatus.FAILED, error_message=str(exc))

        # Media-bearing notes MUST NOT fall back to text-only on media failure
        try:
            messages = await self._send_media(media, caption, target_chat)
            return PublishResult(PublishStatus.SENT, _message_ids(messages))
        except TelegramRetryAfter as exc:
            return PublishResult(
                PublishStatus.FAILED,
                error_message=str(exc),
                retry_after_seconds=float(exc.retry_after),
            )
        except Exception as first_exc:
            logger.warning(
                "Telegram 媒体发送失败，重试一次: note_id=%s err=%s", note.note_id, first_exc
            )
            try:
                messages = await self._send_media(media, caption, target_chat)
                return PublishResult(PublishStatus.SENT, _message_ids(messages))
            except TelegramRetryAfter as exc:
                return PublishResult(
                    PublishStatus.FAILED,
                    error_message=str(exc),
                    retry_after_seconds=float(exc.retry_after),
                )
            except Exception as second_exc:
                return PublishResult(
                    PublishStatus.FAILED,
                    error_message=f"media publish failed twice: first={first_exc}; second={second_exc}",
                )

    async def _send_with_retry(self, send: Any, *args: Any, **kwargs: Any) -> Any:
        for attempt in range(self.retries + 1):
            try:
                return await send(*args, **kwargs)
            except TelegramRetryAfter as exc:
                self.telegram_retry_after_count += 1
                if attempt >= self.retries:
                    raise
                sleep_s = float(exc.retry_after) + self.retry_after_padding_seconds
                logger.warning(
                    "Telegram 触发流控 RetryAfter=%ss，休眠 %.1fs 后重试 (%d/%d)",
                    exc.retry_after,
                    sleep_s,
                    attempt + 1,
                    self.retries + 1,
                )
                await asyncio.sleep(sleep_s)
        raise RuntimeError("telegram retry loop exited unexpectedly")

    async def _send_media(
        self, media: list[DownloadedMedia], caption: str, chat_id: str | int
    ) -> list[Any]:
        if len(media) == 1:
            return [await self._send_single_media(media[0], caption, chat_id)]

        all_messages: list[Any] = []
        reply_to_id: int | None = None
        for idx, chunk in enumerate(chunk_media(media, 10)):
            if idx > 0:
                await asyncio.sleep(1.0)
            sent = await self._send_media_chunk(
                chunk,
                caption if idx == 0 else None,
                chat_id,
                reply_to_id,
            )
            all_messages.extend(sent or [])
            if sent:
                reply_to_id = getattr(sent[-1], "message_id", None)
        return all_messages

    async def _send_single_media(
        self, item: DownloadedMedia, caption: str, chat_id: str | int
    ) -> Any:
        payload = _file_payload(item.path)
        if _can_send_live_photo(item) and item.live_video_path is not None:
            return await self._send_with_retry(
                self.bot.send_live_photo,
                chat_id,
                _file_payload(item.live_video_path),
                payload,
                caption=caption,
                parse_mode=self.parse_mode,
            )
        if item.item.media_type is MediaType.VIDEO:
            return await self._send_with_retry(
                self.bot.send_video,
                chat_id,
                payload,
                caption=caption,
                parse_mode=self.parse_mode,
                supports_streaming=True,
            )
        return await self._send_with_retry(
            self.bot.send_photo,
            chat_id,
            payload,
            caption=caption,
            parse_mode=self.parse_mode,
        )

    async def _send_media_chunk(
        self,
        chunk: list[DownloadedMedia],
        caption: str | None,
        chat_id: str | int,
        reply_to_message_id: int | None,
    ) -> Any:
        use_raw = any(_can_send_live_photo(item) for item in chunk)
        group = [
            (
                _raw_input_media(item, caption if i == 0 else None, self.parse_mode)
                if use_raw
                else _input_media(item, caption if i == 0 else None, self.parse_mode)
            )
            for i, item in enumerate(chunk)
        ]
        if use_raw:
            return await self._send_with_retry(
                self.bot.__call__,
                RawSendMediaGroup(
                    chat_id=str(chat_id),
                    media=group,
                    reply_to_message_id=reply_to_message_id,
                ),
            )
        return await self._send_with_retry(
            self.bot.send_media_group,
            chat_id,
            group,
            reply_to_message_id=reply_to_message_id,
        )
