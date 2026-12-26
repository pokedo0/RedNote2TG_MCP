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
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.temp_dir = Path(temp_dir)
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.timeout_seconds = timeout_seconds
        self.retries = retries
        self._external_session = session is not None
        self._session = session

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
    ) -> Path:
        last_error: Exception | None = None
        session = self._get_session()
        timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)

        for url in urls:
            if not url:
                continue
            for attempt in range(self.retries + 1):
                try:
                    async with session.get(url, timeout=timeout) as resp:
                        if resp.status != 200:
                            raise RuntimeError(f"HTTP {resp.status} downloading {url[:80]}")
                        ext = _guess_extension(url, resp.headers.get("Content-Type", ""), media_type)
                        out_path = target_dir / f"{stem}{ext}"
                        total_bytes = 0
                        with out_path.open("wb") as fp:
                            async for chunk in resp.content.iter_chunked(64 * 1024):
                                if chunk:
                                    fp.write(chunk)
                                    total_bytes += len(chunk)
                        if total_bytes <= 0:
                            out_path.unlink(missing_ok=True)
                            raise RuntimeError(f"empty media response from {url[:80]}")
                        return out_path
                except Exception as exc:
                    last_error = exc
                    if attempt < self.retries:
                        await asyncio.sleep(0.5 * (attempt + 1))
            logger.debug("媒体 URL 下载失败，尝试备用链接: err=%s", last_error)

        raise RuntimeError(f"所有媒体地址下载失败: {last_error}")
