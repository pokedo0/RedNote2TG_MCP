from __future__ import annotations

import asyncio
import logging
import mimetypes
import shutil
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

from rednote2tg_mcp.models import DownloadedMedia, MediaType, Note

logger = logging.getLogger(__name__)

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.xiaohongshu.com/",
}

_CONTENT_TYPE_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
}


_MB = 1024 * 1024


class _MediaOversizeError(RuntimeError):
    def __init__(
        self,
        *,
        actual_bytes: int,
        limit_bytes: int,
        url: str,
        known_exact: bool,
    ) -> None:
        self.actual_bytes = actual_bytes
        self.limit_bytes = limit_bytes
        self.url = url
        self.known_exact = known_exact
        prefix = "" if known_exact else ">"
        super().__init__(
            f"media size {prefix}{actual_bytes / _MB:.2f}MB exceeds limit {limit_bytes / _MB:.1f}MB"
        )


def _video_url_source_and_key(url: str) -> tuple[str, str]:
    """Identify whether a video URL is a native originVideoKey or transcoded stream, plus its path key."""
    parsed = urlsplit(str(url or "").strip())
    host = (parsed.netloc or "").lower()
    path = (parsed.path or "").strip("/")
    lower_path = path.lower()
    if (
        ("xhscdn.com" in host and host.startswith("sns-video-") and not lower_path.startswith("stream/"))
        or lower_path.startswith(("pre_post/", "notes_pre_post/"))
    ):
        return "origin", path
    return "stream", path


def _guess_extension(url: str, content_type: str, media_type: MediaType) -> str:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct in _CONTENT_TYPE_EXT:
        return _CONTENT_TYPE_EXT[ct]
    path = urlsplit(url).path
    suffix = Path(path).suffix.lower()
    if suffix in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp4", ".mov"):
        return ".jpg" if suffix == ".jpeg" else suffix
    if ct and ct not in ("application/octet-stream", "binary/octet-stream"):
        guessed = mimetypes.guess_extension(ct)
        if guessed:
            return ".jpg" if guessed == ".jpe" else guessed
    return ".mp4" if media_type is MediaType.VIDEO else ".jpg"


class MediaDownloader:
    """Downloads note images and videos immediately after detail fetch (with backupUrls fallback)."""

    def __init__(
        self,
        temp_dir: str | Path,
        *,
        timeout_seconds: float = 90.0,
        retries: int = 2,
        max_video_size_mb: int = 48,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.temp_dir = Path(temp_dir)
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.timeout_seconds = timeout_seconds
        self.retries = retries
        self.max_video_size_bytes = max(1, int(max_video_size_mb)) * _MB
        self._external_session = session is not None
        self._session = session

    def update_options(self, *, max_video_size_mb: int) -> None:
        self.max_video_size_bytes = max(1, int(max_video_size_mb)) * _MB

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(headers=_DEFAULT_HEADERS)
            self._external_session = False
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._external_session and not self._session.closed:
            await self._session.close()
            self._session = None

    def note_dir(self, note_id: str) -> Path:
        safe_id = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in note_id)
        return self.temp_dir / safe_id

    def cleanup_note_dir(self, note_id: str) -> None:
        target = self.note_dir(note_id)
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)

    async def download_note_media(self, note: Note) -> list[DownloadedMedia]:
        if not note.media:
            return []
        target_dir = self.note_dir(note.note_id)
        target_dir.mkdir(parents=True, exist_ok=True)

        downloaded: list[DownloadedMedia] = []
        try:
            for idx, item in enumerate(note.media, start=1):
                candidate_urls = (item.url, *item.backup_urls)
                file_path = await self._download_with_fallbacks(
                    candidate_urls,
                    target_dir=target_dir,
                    stem=f"media_{idx:02d}",
                    media_type=item.media_type,
                    note_id=note.note_id,
                    max_bytes=(
                        self.max_video_size_bytes if item.media_type is MediaType.VIDEO else None
                    ),
                )
                live_video_path: Path | None = None
                if item.media_type is MediaType.LIVE_PHOTO and item.live_video_url:
                    live_candidates = (item.live_video_url, *item.live_video_backup_urls)
                    try:
                        live_video_path = await self._download_with_fallbacks(
                            live_candidates,
                            target_dir=target_dir,
                            stem=f"live_{idx:02d}",
                            media_type=MediaType.VIDEO,
                            note_id=note.note_id,
                            max_bytes=self.max_video_size_bytes,
                        )
                    except Exception as live_exc:
                        logger.warning(
                            "Live Photo 视频流下载失败，降级为静图: note_id=%s idx=%d err=%s",
                            note.note_id,
                            idx,
                            live_exc,
                        )
                downloaded.append(
                    DownloadedMedia(item=item, path=file_path, live_video_path=live_video_path)
                )
        except Exception:
            self.cleanup_note_dir(note.note_id)
            raise
        return downloaded

    async def _download_with_fallbacks(
        self,
        urls: tuple[str, ...],
        *,
        target_dir: Path,
        stem: str,
        media_type: MediaType,
        note_id: str = "",
        max_bytes: int | None = None,
    ) -> Path:
        last_error: Exception | None = None
        session = self._get_session()
        timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
        oversized_keys: set[str] = set()
        oversized_events: list[_MediaOversizeError] = []

        for url in urls:
            if not url:
                continue
            source_label, path_key = _video_url_source_and_key(url)
            if media_type is MediaType.VIDEO and path_key and path_key in oversized_keys:
                continue

            for attempt in range(self.retries + 1):
                out_path: Path | None = None
                try:
                    async with session.get(url, timeout=timeout) as resp:
                        if resp.status != 200:
                            raise RuntimeError(f"HTTP {resp.status} downloading {url[:80]}")
                        if max_bytes is not None and max_bytes > 0:
                            raw_cl = (resp.headers.get("Content-Length") or "").strip()
                            if raw_cl.isdigit() and int(raw_cl) > max_bytes:
                                raise _MediaOversizeError(
                                    actual_bytes=int(raw_cl),
                                    limit_bytes=max_bytes,
                                    url=url,
                                    known_exact=True,
                                )
                        ext = _guess_extension(url, resp.headers.get("Content-Type", ""), media_type)
                        out_path = target_dir / f"{stem}{ext}"
                        total_bytes = 0
                        with out_path.open("wb") as fp:
                            async for chunk in resp.content.iter_chunked(64 * 1024):
                                if chunk:
                                    total_bytes += len(chunk)
                                    if max_bytes is not None and max_bytes > 0 and total_bytes > max_bytes:
                                        raise _MediaOversizeError(
                                            actual_bytes=total_bytes,
                                            limit_bytes=max_bytes,
                                            url=url,
                                            known_exact=False,
                                        )
                                    fp.write(chunk)
                        if total_bytes <= 0:
                            out_path.unlink(missing_ok=True)
                            raise RuntimeError(f"empty media response from {url[:80]}")
                        if oversized_events and media_type is MediaType.VIDEO:
                            logger.info(
                                "视频超限回退成功: note_id=%s fallback_source=%s actual=%.2fMB limit=%.1fMB url=%s",
                                note_id or "-",
                                source_label,
                                total_bytes / _MB,
                                (max_bytes or 0) / _MB,
                                url[:120],
                            )
                        return out_path
                except _MediaOversizeError as exc:
                    if out_path is not None:
                        out_path.unlink(missing_ok=True)
                    last_error = exc
                    oversized_events.append(exc)
                    if path_key:
                        oversized_keys.add(path_key)
                    actual_str = (
                        f"{exc.actual_bytes / _MB:.2f}MB"
                        if exc.known_exact
                        else f">{exc.actual_bytes / _MB:.2f}MB"
                    )
                    logger.warning(
                        "视频超限回退: note_id=%s source=%s actual=%s limit=%.1fMB url=%s",
                        note_id or "-",
                        source_label,
                        actual_str,
                        exc.limit_bytes / _MB,
                        url[:120],
                    )
                    break  # Never retry an oversized URL; fall back immediately to next lower tier
                except Exception as exc:
                    if out_path is not None:
                        out_path.unlink(missing_ok=True)
                    last_error = exc
                    if attempt < self.retries:
                        await asyncio.sleep(0.5 * (attempt + 1))
            if not isinstance(last_error, _MediaOversizeError):
                logger.debug("媒体 URL 下载失败，尝试备用链接: err=%s", last_error)

        if oversized_events and media_type is MediaType.VIDEO:
            min_actual = min(e.actual_bytes for e in oversized_events)
            logger.warning(
                "视频全部档位超限: note_id=%s min_actual=%.2fMB limit=%.1fMB tried=%d",
                note_id or "-",
                min_actual / _MB,
                (max_bytes or 0) / _MB,
                len(oversized_events),
            )
        raise RuntimeError(f"所有媒体地址下载失败: {last_error}")
