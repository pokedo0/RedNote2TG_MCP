from __future__ import annotations

import base64
import logging
import re
from typing import Any
from urllib.parse import urlencode

import aiohttp

from rednote2tg_mcp.config import XhsMcpConfig
from rednote2tg_mcp.exceptions import (
    LoginRequiredError,
    NoteUnavailableError,
    ProviderError,
    ProviderTransientError,
    RateLimitedError,
    RiskVerificationError,
)
from rednote2tg_mcp.models import (
    FeedCandidate,
    InteractionStats,
    LoginStatus,
    MediaItem,
    MediaType,
    Note,
    ProviderHealth,
    QrCodeSession,
    SearchFilters,
    SearchResult,
)

logger = logging.getLogger(__name__)

_CHINESE_COUNT_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([万wW千kK])?\+?$")
_DATA_URI_RE = re.compile(r"^data:([^;]+);base64,(.+)$", re.DOTALL)

_VERIFICATION_MARKERS = (
    "安全验证",
    "安全限制",
    "website-login/captcha",
    "captcha",
    "验证码",
    "security_block",
)
_LOGIN_MARKERS = (
    "登录态已失效",
    "未登录",
    "重新扫码登录",
    "website-login",
    "code=-100",
)
_RATE_LIMIT_MARKERS = (
    "频率限制",
    "访问过于频繁",
    "访问链接异常",
    "环境异常",
    "账号违规",
    "300012",
    "300015",
    "300017",
    "300031",
    "http 461",
    "http 471",
    "http 429",
)
_NOTE_UNAVAILABLE_MARKERS = (
    "笔记不存在",
    "暂时无法浏览",
    "无法浏览",
    "已被删除",
    "已隐藏",
    "仅自己可见",
    "无法获取初始状态数据",
    "note detail not found",
)


def parse_chinese_count(value: Any) -> int | None:
    """Parse XHS counts like 123, '1.2万', '3.5千', '10+', or '' -> None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value >= 0 else None
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    if text.isdigit():
        return int(text)
    m = _CHINESE_COUNT_RE.match(text)
    if not m:
        return None
    num = float(m.group(1))
    unit = (m.group(2) or "").lower()
    if unit in ("万", "w"):
        return int(round(num * 10_000))
    if unit in ("千", "k"):
        return int(round(num * 1_000))
    return int(round(num))


def _build_note_url(note_id: str, xsec_token: str) -> str:
    base = f"https://www.xiaohongshu.com/explore/{note_id}"
    if xsec_token:
        query = urlencode({"xsec_token": xsec_token, "xsec_source": "pc_search"})
        return f"{base}?{query}"
    return base


def _extract_live_photo_video_url(image_dict: dict[str, Any]) -> str | None:
    """Extension hook for future upstream Live Photo video stream support.

    Current pokedo0/xiaohongshu-mcp DetailImageInfo only exposes:
      width, height, urlDefault, urlPre, livePhoto (bool).
    If a future release exposes a live video stream URL field, parse it here without
    touching the rest of the pipeline.
    """
    stream = image_dict.get("stream")
    if isinstance(stream, dict):
        for codec in ("h264", "h265", "av1"):
            candidates = stream.get(codec)
            if isinstance(candidates, list):
                for entry in candidates:
                    if isinstance(entry, dict) and entry.get("masterUrl"):
                        return str(entry["masterUrl"])
    for direct_key in ("liveVideoUrl", "live_video_url", "videoUrl"):
        val = image_dict.get(direct_key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _pick_best_video_stream(
    video_dict: dict[str, Any],
    *,
    max_video_size_bytes: int,
) -> MediaItem | None:
    """Pick the best Telegram-compatible video stream (preferring H.264 within size budget)."""
    media = video_dict.get("media") if isinstance(video_dict, dict) else None
    streams_by_codec = media.get("stream") if isinstance(media, dict) else None
    if not isinstance(streams_by_codec, dict):
        return None

    codec_priority = ("h264", "h265", "av1", "h266")
    ordered_codecs = list(codec_priority) + [
        c for c in streams_by_codec.keys() if c not in codec_priority
    ]

    all_candidates: list[tuple[int, dict[str, Any]]] = []
    for priority_idx, codec in enumerate(ordered_codecs):
        bucket = streams_by_codec.get(codec)
        if not isinstance(bucket, list):
            continue
        for item in bucket:
            if not isinstance(item, dict):
                continue
            master = str(item.get("masterUrl") or "").strip()
            backups = [str(u).strip() for u in (item.get("backupUrls") or []) if str(u).strip()]
            if not master and not backups:
                continue
            all_candidates.append((priority_idx, item))

    if not all_candidates:
        return None

    def _stream_size(entry: dict[str, Any]) -> int:
        raw_size = entry.get("size")
        return int(raw_size) if isinstance(raw_size, (int, float)) and raw_size > 0 else 0

    within_limit = [
        pair for pair in all_candidates
        if _stream_size(pair[1]) == 0 or _stream_size(pair[1]) <= max_video_size_bytes
    ]
    pool = within_limit if within_limit else all_candidates

    # Prefer earlier codec (H.264 first), then defaultStream, then higher resolution/bitrate
    def _sort_key(pair: tuple[int, dict[str, Any]]) -> tuple[int, int, int, int]:
        prio, item = pair
        pixels = int(item.get("width") or 0) * int(item.get("height") or 0)
        bitrate = int(item.get("videoBitrate") or item.get("avgBitrate") or 0)
        is_default = 1 if item.get("defaultStream") else 0
        # Lower prio is better; higher pixels/bitrate/is_default is better
        return (-prio, is_default, pixels, bitrate)

    if within_limit:
        _, chosen = max(pool, key=_sort_key)
    else:
        # All streams exceed Telegram limit -> choose smallest stream to maximize upload success
        _, chosen = min(pool, key=lambda pair: (_stream_size(pair[1]) or 10**12, pair[0]))

    master = str(chosen.get("masterUrl") or "").strip()
    backups = tuple(
        str(u).strip() for u in (chosen.get("backupUrls") or []) if str(u).strip() and str(u).strip() != master
    )
    primary_url = master or (backups[0] if backups else "")
    remaining_backups = backups if master else backups[1:]
    if not primary_url:
        return None
    size_val = _stream_size(chosen) or None
    return MediaItem(
        media_type=MediaType.VIDEO,
        url=primary_url,
        backup_urls=remaining_backups,
        width=int(chosen["width"]) if chosen.get("width") else None,
        height=int(chosen["height"]) if chosen.get("height") else None,
        size_bytes=size_val,
    )


class XhsMcpClient:
    """Async REST client for pokedo0/xiaohongshu-mcp implementing NoteProvider."""

    def __init__(
        self,
        config: XhsMcpConfig,
        *,
        upload_live_photo: bool = False,
        max_video_size_mb: int = 48,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self._config = config
        self._upload_live_photo = upload_live_photo
        self._max_video_size_bytes = max(1, max_video_size_mb) * 1024 * 1024
        self._external_session = session is not None
        self._session = session

    def update_options(
        self,
        config: XhsMcpConfig,
        *,
        upload_live_photo: bool,
        max_video_size_mb: int,
    ) -> None:
        self._config = config
        self._upload_live_photo = upload_live_photo
        self._max_video_size_bytes = max(1, max_video_size_mb) * 1024 * 1024

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"Accept": "application/json"},
            )
            self._external_session = False
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._external_session and not self._session.closed:
            await self._session.close()
            self._session = None

    def _headers(self, *, authenticated: bool = True) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if authenticated and self._config.auth_token:
            headers["Authorization"] = f"Bearer {self._config.auth_token}"
        return headers

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        timeout_seconds: float = 60.0,
        authenticated: bool = True,
        context: str = "generic",
    ) -> dict[str, Any]:
        url = f"{self._config.base_url}{path}"
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        session = self._get_session()

        try:
            async with session.request(
                method,
                url,
                json=json_body,
                headers=self._headers(authenticated=authenticated),
                timeout=timeout,
            ) as resp:
                status = resp.status
                raw_text = await resp.text(errors="replace")
                try:
                    payload = await resp.json(content_type=None)
                except Exception:
                    payload = None
        except TimeoutError as exc:
            raise ProviderTransientError(
                f"xiaohongshu-mcp 请求超时 ({timeout_seconds:.0f}s): {method} {path}",
                code="TIMEOUT",
                retryable=True,
            ) from exc
        except aiohttp.ClientError as exc:
            raise ProviderTransientError(
                f"无法连接 xiaohongshu-mcp ({method} {path}): {exc}",
                code="CONNECTION_ERROR",
                retryable=True,
            ) from exc

        if status == 200 and isinstance(payload, dict) and payload.get("success") is True:
            return payload

        raise self._classify_error(status, payload, raw_text, context=context)

    def _classify_error(
        self,
        http_status: int,
        payload: Any,
        raw_text: str,
        *,
        context: str,
    ) -> ProviderError:
        body = payload if isinstance(payload, dict) else {}
        code = str(body.get("code") or "").strip().upper()
        err_msg = " | ".join(
            str(x).strip()
            for x in (body.get("error"), body.get("details"), body.get("message"))
            if x and str(x).strip()
        )
        if not err_msg:
            err_msg = (raw_text or f"HTTP {http_status}")[:300]
        combined = f"{code} {err_msg}".lower()

        if code == "VERIFICATION_REQUIRED" or any(m in combined for m in _VERIFICATION_MARKERS):
            return RiskVerificationError(
                err_msg, code=code or "VERIFICATION_REQUIRED", http_status=http_status
            )

        if http_status == 401 or code == "LOGIN_REQUIRED" or any(m in combined for m in _LOGIN_MARKERS):
            return LoginRequiredError(
                err_msg, code=code or "LOGIN_REQUIRED", http_status=http_status
            )

        if (
            http_status in (429, 461, 471)
            or code == "RATE_LIMITED"
            or any(m in combined for m in _RATE_LIMIT_MARKERS)
        ):
            return RateLimitedError(
                err_msg, code=code or "RATE_LIMITED", http_status=http_status
            )

        if context == "detail" and any(m in combined for m in _NOTE_UNAVAILABLE_MARKERS):
            return NoteUnavailableError(
                err_msg, code=code or "NOTE_UNAVAILABLE", http_status=http_status
            )

        return ProviderTransientError(
            err_msg,
            code=code or f"HTTP_{http_status}",
            http_status=http_status,
            retryable=http_status >= 500 or http_status == 0,
        )

    # ---------- NoteProvider Interface ----------

    async def check_health(self) -> ProviderHealth:
        payload = await self._request_json(
            "GET",
            "/health",
            timeout_seconds=self._config.health_timeout_seconds,
            authenticated=False,
            context="health",
        )
        data = payload.get("data") or {}
        return ProviderHealth(
            healthy=str(data.get("status", "")).lower() == "healthy",
            service=str(data.get("service") or "xiaohongshu-mcp"),
            version=str(data.get("version") or ""),
            message=str(payload.get("message") or ""),
        )

    async def check_login_status(self) -> LoginStatus:
        payload = await self._request_json(
            "GET",
            "/api/v1/login/status",
            timeout_seconds=self._config.login_timeout_seconds,
            context="login_status",
        )
        data = payload.get("data") or {}
        return LoginStatus(
            is_logged_in=bool(data.get("is_logged_in")),
            username=str(data.get("username") or ""),
            user_id=str(data.get("user_id") or ""),
            message=str(payload.get("message") or ""),
        )

    async def get_login_qrcode(self) -> QrCodeSession:
        payload = await self._request_json(
            "GET",
            "/api/v1/login/qrcode",
            timeout_seconds=self._config.qrcode_timeout_seconds,
            context="qrcode",
        )
        data = payload.get("data") or {}
        is_logged_in = bool(data.get("is_logged_in"))
        timeout = str(data.get("timeout") or "")
        raw_img = str(data.get("img") or "").strip()
        image_bytes: bytes | None = None
        mime = "image/png"
        if raw_img:
            m = _DATA_URI_RE.match(raw_img)
            if m:
                mime = m.group(1).strip()
                image_bytes = base64.b64decode(m.group(2).strip())
            else:
                image_bytes = base64.b64decode(raw_img)
        return QrCodeSession(
            is_logged_in=is_logged_in,
            timeout=timeout,
            image_bytes=image_bytes,
            image_mime=mime,
        )

    async def delete_cookies(self) -> None:
        await self._request_json(
            "DELETE",
            "/api/v1/login/cookies",
            timeout_seconds=self._config.health_timeout_seconds,
            context="delete_cookies",
        )

    async def search_notes(
        self,
        keyword: str,
        *,
        max_results: int = 40,
        filters: SearchFilters | None = None,
    ) -> SearchResult:
        body: dict[str, Any] = {"keyword": keyword}
        if max_results > 0:
            body["max_results"] = min(80, max(1, int(max_results)))
        if filters is not None:
            mcp_filters = filters.to_mcp_dict()
            if mcp_filters:
                body["filters"] = mcp_filters

        payload = await self._request_json(
            "POST",
            "/api/v1/feeds/search",
            json_body=body,
            timeout_seconds=self._config.search_timeout_seconds,
            context="search",
        )
        data = payload.get("data") or {}
        raw_feeds = data.get("feeds") or []
        candidates: list[FeedCandidate] = []
        seen_ids: set[str] = set()

        for feed in raw_feeds:
            if not isinstance(feed, dict):
                continue
            model_type = str(feed.get("modelType") or "note")
            if model_type and model_type != "note":
                continue
            note_id = str(feed.get("id") or "").strip()
            xsec_token = str(feed.get("xsecToken") or "").strip()
            if not note_id or note_id in seen_ids:
                continue
            seen_ids.add(note_id)
            card = feed.get("noteCard") if isinstance(feed.get("noteCard"), dict) else {}
            user = card.get("user") if isinstance(card.get("user"), dict) else {}
            interact = (
                card.get("interactInfo") if isinstance(card.get("interactInfo"), dict) else {}
            )
            cover = card.get("cover") if isinstance(card.get("cover"), dict) else {}

            interactions = InteractionStats(
                liked_count=parse_chinese_count(interact.get("likedCount")),
                collected_count=parse_chinese_count(interact.get("collectedCount")),
                comment_count=parse_chinese_count(interact.get("commentCount")),
                shared_count=parse_chinese_count(interact.get("sharedCount")),
            )
            candidates.append(
                FeedCandidate(
                    note_id=note_id,
                    xsec_token=xsec_token,
                    title=str(card.get("displayTitle") or "").strip(),
                    note_type=str(card.get("type") or "normal").strip(),
                    author_id=str(user.get("userId") or "").strip(),
                    author_name=str(user.get("nickname") or user.get("nickName") or "").strip(),
                    cover_url=str(cover.get("urlDefault") or cover.get("urlPre") or cover.get("url") or "").strip(),
                    interactions=interactions,
                    raw=feed,
                )
            )

        return SearchResult(
            keyword=keyword,
            candidates=tuple(candidates),
            scroll_rounds=int(data.get("scroll_rounds") or 0),
            pages_loaded=int(data.get("pages_loaded") or 1),
            has_more=data.get("has_more"),
            stop_reason=str(data.get("stop_reason") or ""),
        )

    async def get_note_detail(
        self,
        note_id: str,
        xsec_token: str,
    ) -> Note:
        payload = await self._request_json(
            "POST",
            "/api/v1/feeds/detail",
            json_body={
                "feed_id": note_id,
                "xsec_token": xsec_token,
                "load_all_comments": False,  # Always False: never waste browser scrolls on comments
            },
            timeout_seconds=self._config.detail_timeout_seconds,
            context="detail",
        )
        outer = payload.get("data") or {}
        inner = outer.get("data") if isinstance(outer.get("data"), dict) else outer
        note_dict = inner.get("note") if isinstance(inner, dict) else None
        if not isinstance(note_dict, dict):
            raise NoteUnavailableError(
                f"笔记详情响应缺少 note 字段: note_id={note_id}",
                code="EMPTY_NOTE_DETAIL",
                http_status=200,
            )

        resolved_id = str(note_dict.get("noteId") or note_id).strip()
        resolved_token = str(note_dict.get("xsecToken") or xsec_token).strip()
        note_type = str(note_dict.get("type") or "normal").strip()
        user = note_dict.get("user") if isinstance(note_dict.get("user"), dict) else {}
        interact = (
            note_dict.get("interactInfo") if isinstance(note_dict.get("interactInfo"), dict) else {}
        )

        media_items: list[MediaItem] = []
        if note_type == "video" and isinstance(note_dict.get("video"), dict):
            video_item = _pick_best_video_stream(
                note_dict["video"], max_video_size_bytes=self._max_video_size_bytes
            )
            if video_item is not None:
                media_items.append(video_item)

        if not media_items:
            for img in note_dict.get("imageList") or []:
                if not isinstance(img, dict):
                    continue
                img_url = str(img.get("urlDefault") or img.get("urlPre") or "").strip()
                if not img_url:
                    continue
                backups = tuple(
                    u for u in (str(img.get("urlPre") or "").strip(),) if u and u != img_url
                )
                is_live = bool(img.get("livePhoto"))
                live_video_url = _extract_live_photo_video_url(img) if is_live else None
                media_type = (
                    MediaType.LIVE_PHOTO
                    if (self._upload_live_photo and is_live and live_video_url)
                    else MediaType.IMAGE
                )
                media_items.append(
                    MediaItem(
                        media_type=media_type,
                        url=img_url,
                        backup_urls=backups,
                        width=int(img["width"]) if img.get("width") else None,
                        height=int(img["height"]) if img.get("height") else None,
                        live_video_url=live_video_url if media_type is MediaType.LIVE_PHOTO else None,
                    )
                )

        pub_time = note_dict.get("time")
        publish_time_ms = int(pub_time) if isinstance(pub_time, (int, float)) and pub_time > 0 else None

        return Note(
            note_id=resolved_id,
            xsec_token=resolved_token,
            title=str(note_dict.get("title") or "").strip(),
            description=str(note_dict.get("desc") or "").strip(),
            note_type=note_type,
            url=_build_note_url(resolved_id, resolved_token),
            author_id=str(user.get("userId") or "").strip(),
            author_name=str(user.get("nickname") or user.get("nickName") or "").strip(),
            ip_location=str(note_dict.get("ipLocation") or "").strip(),
            publish_time_ms=publish_time_ms,
            liked_count=parse_chinese_count(interact.get("likedCount")),
            collected_count=parse_chinese_count(interact.get("collectedCount")),
            comment_count=parse_chinese_count(interact.get("commentCount")),
            share_count=parse_chinese_count(interact.get("sharedCount")),
            media=tuple(media_items),
        )
