from __future__ import annotations

import base64
import json
import logging
import re
from typing import Any
from urllib.parse import urlencode, urlsplit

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
_HEX_NOTE_ID_RE = re.compile(r"^[0-9a-fA-F]{24}$")
_INITIAL_STATE_RE = re.compile(
    r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script>",
    re.DOTALL,
)
_JS_UNDEFINED_RE = re.compile(r":\s*undefined\b")
_ORIGIN_VIDEO_CDN_HOSTS = (
    "https://sns-video-bd.xhscdn.com",
    "https://sns-video-hw.xhscdn.com",
)
_H5_MOBILE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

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


def _dedupe_urls(urls: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in urls:
        u = str(raw or "").strip()
        if u and u not in seen:
            seen.add(u)
            result.append(u)
    return tuple(result)


def _extract_image_token_from_url(url: str) -> str:
    """Extract XHS image storage token (preserving spectrum/ or notes_pre_post/ prefixes)."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    parsed = urlsplit(raw)
    host = (parsed.netloc or "").lower()
    if not any(h in host for h in ("xhscdn.com", "xiaohongshu.com")):
        return ""
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return ""
    # Signed CDN path: /<timestamp>/<hash>/<token...> (e.g. /202609031634/<sig>/spectrum/<id>!nd_dft_...)
    if len(parts) >= 3 and parts[0].isdigit() and len(parts[0]) >= 8:
        token_path = "/".join(parts[2:])
    elif "ci.xiaohongshu.com" in host or "sns-img-" in host:
        token_path = "/".join(parts)
    else:
        return ""
    return token_path.split("!", 1)[0].strip("/")


def _build_image_candidates(image_dict: dict[str, Any]) -> tuple[str, ...]:
    """Build watermark-free HD JPEG URL first, then unauthenticated/default fallbacks."""
    url_default = str(image_dict.get("urlDefault") or image_dict.get("url_default") or "").strip()
    url_pre = str(image_dict.get("urlPre") or image_dict.get("url_pre") or "").strip()
    file_id = str(image_dict.get("fileId") or image_dict.get("file_id") or "").strip().strip("/")

    info_urls: list[str] = []
    raw_info_list = image_dict.get("infoList") or image_dict.get("info_list") or []
    if isinstance(raw_info_list, list):
        # Prefer WB_DFT over WB_PRV
        dft = [
            str(entry.get("url") or "").strip()
            for entry in raw_info_list
            if isinstance(entry, dict) and str(entry.get("imageScene") or entry.get("image_scene") or "").upper() == "WB_DFT"
        ]
        others = [
            str(entry.get("url") or "").strip()
            for entry in raw_info_list
            if isinstance(entry, dict) and str(entry.get("imageScene") or entry.get("image_scene") or "").upper() != "WB_DFT"
        ]
        info_urls = [u for u in (*dft, *others) if u]

    url_tokens: list[str] = []
    for candidate_url in (url_default, *info_urls, url_pre):
        tok = _extract_image_token_from_url(candidate_url)
        if tok and tok not in url_tokens:
            url_tokens.append(tok)

    tokens: list[str] = []
    if file_id:
        # If URL token carries a directory prefix like spectrum/<file_id> or notes_pre_post/<file_id>, try it first
        prefixed = next((t for t in url_tokens if t.endswith(f"/{file_id}")), None)
        if prefixed:
            tokens.append(prefixed)
        tokens.append(file_id)
    for tok in url_tokens:
        if tok not in tokens:
            tokens.append(tok)

    urls: list[str] = []
    for tok in tokens:
        urls.append(f"https://ci.xiaohongshu.com/{tok}?imageView2/format/jpeg")
    for tok in tokens:
        urls.append(f"https://sns-img-bd.xhscdn.com/{tok}")
    if url_default:
        urls.append(url_default)
    urls.extend(info_urls)
    if url_pre:
        urls.append(url_pre)
    return _dedupe_urls(urls)


def _codec_tier(bucket_key: str, entry: dict[str, Any]) -> int:
    """Codec priority: H.265/HEVC (0) -> H.264/AVC (1) -> others (2)."""
    key = str(bucket_key or "").lower()
    codec = str(entry.get("videoCodec") or entry.get("video_codec") or "").lower()
    if any(m in key or m in codec for m in ("265", "hevc", "hvc1", "hev1", "ef5")):
        return 0
    if any(m in key or m in codec for m in ("264", "avc", "ef4")):
        return 1
    return 2


def _stream_desc(entry: dict[str, Any]) -> str:
    return str(entry.get("streamDesc") or entry.get("stream_desc") or "").strip().lower()


def _stream_type(entry: dict[str, Any]) -> int:
    raw = entry.get("streamType")
    if raw is None:
        raw = entry.get("stream_type")
    return int(raw) if isinstance(raw, (int, float)) and raw > 0 else 0


def _is_likely_watermarked_stream(entry: dict[str, Any]) -> bool:
    """Detect XHS transcoded playback streams known to carry official corner watermarks (e.g. 259)."""
    st = _stream_type(entry)
    desc = _stream_desc(entry)
    return st == 259 or "mini_app" in desc or desc.endswith("_259")


def _extract_origin_video_key(video_dict: dict[str, Any]) -> str:
    if not isinstance(video_dict, dict):
        return ""
    consumer = video_dict.get("consumer") if isinstance(video_dict.get("consumer"), dict) else {}
    return str(
        consumer.get("originVideoKey") or consumer.get("origin_video_key") or ""
    ).strip().lstrip("/")


def _origin_video_urls(origin_key: str) -> list[str]:
    clean = str(origin_key or "").strip().lstrip("/")
    if not clean:
        return []
    return [f"{host}/{clean}" for host in _ORIGIN_VIDEO_CDN_HOSTS]


def _stream_rank_key(pair: tuple[int, dict[str, Any]]) -> tuple[int, int, int, int, int]:
    """Rank playable streams: highest resolution first (4K > 2K > 1080P > 720P > ...),
    then watermark-free > H.265 > higher bitrate > larger size."""
    tier, entry = pair
    return (
        _stream_pixels(entry),
        0 if _is_likely_watermarked_stream(entry) else 1,
        -tier,
        _stream_bitrate(entry),
        _stream_size(entry),
    )


def _extract_origin_key_from_h5_html(html: str, note_id: str) -> str:
    """Extract consumer.originVideoKey from cookie-free mobile discovery/item HTML."""
    m = _INITIAL_STATE_RE.search(html or "")
    if not m:
        return ""
    raw_json = _JS_UNDEFINED_RE.sub(":null", m.group(1))
    try:
        state = json.loads(raw_json)
    except Exception:
        return ""
    if not isinstance(state, dict):
        return ""

    # Mobile H5 layout: state.noteData.data.noteData.video.consumer.originVideoKey
    note_data = (
        state.get("noteData", {}).get("data", {}).get("noteData")
        if isinstance(state.get("noteData"), dict)
        and isinstance(state["noteData"].get("data"), dict)
        else None
    )
    if isinstance(note_data, dict):
        key = _extract_origin_video_key(note_data.get("video"))
        if key:
            return key

    # Fallback PC-like layout: state.note.noteDetailMap[note_id].note.video.consumer.originVideoKey
    detail_map = (
        state.get("note", {}).get("noteDetailMap")
        if isinstance(state.get("note"), dict)
        else None
    )
    if isinstance(detail_map, dict):
        entry = detail_map.get(note_id)
        if not isinstance(entry, dict) and detail_map:
            entry = next(iter(detail_map.values()))
        if isinstance(entry, dict) and isinstance(entry.get("note"), dict):
            return _extract_origin_video_key(entry["note"].get("video"))
    return ""


def _stream_size(entry: dict[str, Any]) -> int:
    raw = entry.get("size")
    return int(raw) if isinstance(raw, (int, float)) and raw > 0 else 0


def _stream_bitrate(entry: dict[str, Any]) -> int:
    for key in ("avgBitrate", "avg_bitrate", "videoBitrate", "video_bitrate"):
        val = entry.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
    return 0


def _stream_pixels(entry: dict[str, Any]) -> int:
    w = entry.get("width")
    h = entry.get("height")
    if isinstance(w, (int, float)) and isinstance(h, (int, float)) and w > 0 and h > 0:
        return int(w) * int(h)
    return 0


def _stream_urls(entry: dict[str, Any]) -> list[str]:
    """Return URLs for a single stream: unauthenticated backupUrls first, signed masterUrl fallback."""
    raw_backups = entry.get("backupUrls") or entry.get("backup_urls") or []
    backups = [str(u).strip() for u in raw_backups if isinstance(u, str) and u.strip()]
    master = str(entry.get("masterUrl") or entry.get("master_url") or "").strip()
    urls = list(backups)
    if master:
        urls.append(master)
    return urls


def _collect_stream_entries(stream_dict: Any) -> list[tuple[int, dict[str, Any]]]:
    if not isinstance(stream_dict, dict):
        return []
    candidates: list[tuple[int, dict[str, Any]]] = []
    for bucket_key, bucket in stream_dict.items():
        if not isinstance(bucket, list):
            continue
        for entry in bucket:
            if not isinstance(entry, dict):
                continue
            if not _stream_urls(entry):
                continue
            candidates.append((_codec_tier(bucket_key, entry), entry))
    return candidates


def _filter_non_private_streams(
    entries: list[tuple[int, dict[str, Any]]],
) -> list[tuple[int, dict[str, Any]]]:
    """Exclude private obfuscated streams (stream_xxx) unless all candidates are private."""
    non_private = [pair for pair in entries if not _stream_desc(pair[1]).startswith("stream_")]
    return non_private if non_private else entries


def _has_audio_track(entry: dict[str, Any]) -> bool:
    if str(entry.get("audioCodec") or entry.get("audio_codec") or "").strip():
        return True
    for key in ("audioChannels", "audio_channels", "audioBitrate", "audio_bitrate"):
        val = entry.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return True
    return False


def _is_fmp4_or_video_only(
    entry: dict[str, Any],
    *,
    note_has_audio_stream: bool,
) -> bool:
    """Detect DASH fragmented .m4s / video-only streams lacking audio tracks."""
    fmt = str(entry.get("format") or "").strip().lower()
    desc = _stream_desc(entry)
    urls = _stream_urls(entry)
    all_m4s = bool(urls) and all(urlsplit(u).path.lower().endswith(".m4s") for u in urls)
    if fmt == "fmp4" or desc.startswith("fmp4") or all_m4s:
        return True
    if note_has_audio_stream and not _has_audio_track(entry):
        return True
    return False


def _prefer_muxed_mp4_streams(
    entries: list[tuple[int, dict[str, Any]]],
) -> list[tuple[int, dict[str, Any]]]:
    """Prefer complete muxed MP4 streams (with audio) over DASH video-only fMP4/.m4s segments."""
    note_has_audio = any(_has_audio_track(entry) for _, entry in entries)
    muxed = [
        pair
        for pair in entries
        if not _is_fmp4_or_video_only(pair[1], note_has_audio_stream=note_has_audio)
    ]
    return muxed if muxed else entries


def _extract_live_photo_video_urls(image_dict: dict[str, Any]) -> tuple[str, ...]:
    """Extract Live Photo video stream URLs (H.265 first, H.264 fallback, backupUrls before masterUrl)."""
    candidates = _prefer_muxed_mp4_streams(
        _filter_non_private_streams(_collect_stream_entries(image_dict.get("stream")))
    )

    urls: list[str] = []
    if candidates:
        ordered = sorted(
            candidates,
            key=lambda pair: (
                pair[0],
                -(int(pair[1].get("weight") or 0)),
                -_stream_pixels(pair[1]),
                -_stream_bitrate(pair[1]),
                -_stream_size(pair[1]),
            ),
        )
        for _, entry in ordered:
            urls.extend(_stream_urls(entry))

    for direct_key in ("liveVideoUrl", "live_video_url", "videoUrl"):
        val = image_dict.get(direct_key)
        if isinstance(val, str) and val.strip():
            urls.append(val.strip())

    return _dedupe_urls(urls)


def _extract_live_photo_video_url(image_dict: dict[str, Any]) -> str | None:
    urls = _extract_live_photo_video_urls(image_dict)
    return urls[0] if urls else None


def _pick_best_video_stream(
    video_dict: dict[str, Any],
    *,
    max_video_size_bytes: int,
    origin_key_override: str = "",
    note_id: str = "",
) -> MediaItem | None:
    """Pick highest-quality playable video stream within size budget.

    Priority:
      1. Native watermark-free original upload via consumer.originVideoKey (bd + hw CDN mirrors);
         size limit is enforced during download with automatic fallback if > max_video_size_bytes.
      2. Complete muxed MP4 playback streams within budget, ranked strictly by resolution descending
         (4K > 2K > 1080P > 720P > 540P...), then watermark-free > H.265 > H.264 > bitrate.
      3. Excludes private stream_* variants and silent DASH fMP4/.m4s tracks when muxed MP4 exists.
    """
    if not isinstance(video_dict, dict):
        return None

    origin_key = _extract_origin_video_key(video_dict) or str(origin_key_override or "").strip().lstrip("/")
    origin_urls = _origin_video_urls(origin_key)

    media = video_dict.get("media") if isinstance(video_dict.get("media"), dict) else None
    streams_by_codec = (
        media.get("stream")
        if isinstance(media, dict) and isinstance(media.get("stream"), dict)
        else video_dict.get("stream")
    )

    all_candidates = _prefer_muxed_mp4_streams(
        _filter_non_private_streams(_collect_stream_entries(streams_by_codec))
    )
    if not all_candidates:
        if origin_urls:
            deduped_origin = _dedupe_urls(origin_urls)
            return MediaItem(
                media_type=MediaType.VIDEO,
                url=deduped_origin[0],
                backup_urls=deduped_origin[1:],
            )
        return None

    within_limit = [
        pair
        for pair in all_candidates
        if _stream_size(pair[1]) == 0 or _stream_size(pair[1]) <= max_video_size_bytes
    ]

    if within_limit:
        # Rank strictly by resolution descending (4K > 2K > 1080P > 720P...),
        # then watermark-free > H.265 > H.264 > bitrate > size.
        ranked = sorted(within_limit, key=_stream_rank_key, reverse=True)
        _, chosen = ranked[0]
        fallback_entries = ranked[1:]
    else:
        # All transcoded streams exceed Telegram limit -> choose smallest stream to maximize upload success
        ordered_small = sorted(
            all_candidates,
            key=lambda pair: (_stream_size(pair[1]) or 10**12, pair[0]),
        )
        _, chosen = ordered_small[0]
        fallback_entries = ordered_small[1:]
        logger.warning(
            "视频转码流全部超限: note_id=%s smallest=%.2fMB limit=%.1fMB candidates=%d",
            note_id or "-",
            _stream_size(chosen) / (1024 * 1024),
            max_video_size_bytes / (1024 * 1024),
            len(all_candidates),
        )

    candidate_urls: list[str] = list(origin_urls)
    candidate_urls.extend(_stream_urls(chosen))
    for _, fb in fallback_entries[:3]:
        candidate_urls.extend(_stream_urls(fb))

    deduped = _dedupe_urls(candidate_urls)
    if not deduped:
        return None

    # When native originVideoKey is primary, avoid stamping lower transcoded stream dimensions/size onto it
    has_origin = bool(origin_urls)
    size_val = None if has_origin else (_stream_size(chosen) or None)
    return MediaItem(
        media_type=MediaType.VIDEO,
        url=deduped[0],
        backup_urls=deduped[1:],
        width=None if has_origin else (int(chosen["width"]) if chosen.get("width") else None),
        height=None if has_origin else (int(chosen["height"]) if chosen.get("height") else None),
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
        enable_h5_origin_fallback: bool = True,
        h5_origin_base_url: str = "https://www.xiaohongshu.com",
        h5_origin_timeout_seconds: float = 10.0,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self._config = config
        self._upload_live_photo = upload_live_photo
        self._max_video_size_bytes = max(1, max_video_size_mb) * 1024 * 1024
        self._enable_h5_origin_fallback = enable_h5_origin_fallback
        self._h5_origin_base_url = h5_origin_base_url.rstrip("/")
        self._h5_origin_timeout_seconds = max(1.0, float(h5_origin_timeout_seconds))
        self._external_session = session is not None
        self._session = session
        self._h5_session: aiohttp.ClientSession | None = None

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

    def _get_h5_session(self) -> aiohttp.ClientSession:
        if self._h5_session is None or self._h5_session.closed:
            # Dedicated cookie-free session so H5 fallback never touches or stores user cookies
            self._h5_session = aiohttp.ClientSession(
                headers=_H5_MOBILE_HEADERS,
                cookie_jar=aiohttp.DummyCookieJar(),
            )
        return self._h5_session

    async def close(self) -> None:
        if self._session is not None and not self._external_session and not self._session.closed:
            await self._session.close()
            self._session = None
        if self._h5_session is not None and not self._h5_session.closed:
            await self._h5_session.close()
            self._h5_session = None

    async def _fetch_h5_origin_video_key(self, note_id: str, xsec_token: str) -> str:
        """Fetch consumer.originVideoKey from cookie-free mobile share HTML when PC detail omits it."""
        if not self._enable_h5_origin_fallback:
            return ""
        is_default_public_host = self._h5_origin_base_url == "https://www.xiaohongshu.com"
        if is_default_public_host and not _HEX_NOTE_ID_RE.match(note_id):
            return ""

        query_params = {"xsec_source": "pc_feed"}
        if xsec_token:
            query_params["xsec_token"] = xsec_token
        url = f"{self._h5_origin_base_url}/discovery/item/{note_id}?{urlencode(query_params)}"
        timeout = aiohttp.ClientTimeout(total=self._h5_origin_timeout_seconds)
        session = self._get_h5_session()
        try:
            async with session.get(url, timeout=timeout) as resp:
                if resp.status != 200:
                    logger.debug(
                        "H5 补查 originVideoKey 返回非 200: note_id=%s status=%d",
                        note_id,
                        resp.status,
                    )
                    return ""
                html = await resp.text(errors="replace")
        except Exception as exc:
            logger.debug("H5 补查 originVideoKey 失败，回退转码流: note_id=%s err=%s", note_id, exc)
            return ""

        origin_key = _extract_origin_key_from_h5_html(html, note_id)
        if origin_key:
            logger.info(
                "H5 免 Cookie 补查 originVideoKey 成功: note_id=%s origin_key=%s",
                note_id,
                origin_key,
            )
        else:
            logger.debug("H5 补查未找到 originVideoKey，使用转码流: note_id=%s", note_id)
        return origin_key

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
        for img in note_dict.get("imageList") or []:
            if not isinstance(img, dict):
                continue
            img_candidates = _build_image_candidates(img)
            if not img_candidates:
                continue
            img_url, backups = img_candidates[0], img_candidates[1:]
            is_live = bool(img.get("livePhoto") or img.get("live_photo"))
            live_urls = _extract_live_photo_video_urls(img) if is_live else ()
            live_video_url = live_urls[0] if live_urls else None
            live_video_backups = live_urls[1:] if len(live_urls) > 1 else ()
            media_type = (
                MediaType.LIVE_PHOTO
                if (note_type != "video" and self._upload_live_photo and is_live and live_video_url)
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
                    live_video_backup_urls=(
                        live_video_backups if media_type is MediaType.LIVE_PHOTO else ()
                    ),
                )
            )

        if note_type == "video" and isinstance(note_dict.get("video"), dict):
            video_dict = note_dict["video"]
            # If imageList is empty on a video note, fall back to video.image.firstFrameFileid / thumbnailFileid
            if not media_items and isinstance(video_dict.get("image"), dict):
                vid_img = video_dict["image"]
                cover_fid = str(
                    vid_img.get("firstFrameFileid") or vid_img.get("thumbnailFileid") or ""
                ).strip().strip("/")
                if cover_fid:
                    cover_cands = _build_image_candidates({"fileId": cover_fid})
                    if cover_cands:
                        media_items.append(
                            MediaItem(
                                media_type=MediaType.IMAGE,
                                url=cover_cands[0],
                                backup_urls=cover_cands[1:],
                            )
                        )
            origin_key_override = ""
            if not _extract_origin_video_key(video_dict):
                origin_key_override = await self._fetch_h5_origin_video_key(
                    resolved_id, resolved_token
                )
            video_item = _pick_best_video_stream(
                video_dict,
                max_video_size_bytes=self._max_video_size_bytes,
                origin_key_override=origin_key_override,
                note_id=resolved_id,
            )
            if video_item is not None:
                media_items.append(video_item)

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
