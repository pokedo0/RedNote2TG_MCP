from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web

from rednote2tg_mcp.media import MediaDownloader
from rednote2tg_mcp.models import DownloadedMedia, MediaItem, MediaType, Note, PublishStatus
from rednote2tg_mcp.telegram.publisher import TelegramPublisher, format_note_url, render_caption


def test_caption_and_xsec_token_toggle() -> None:
    note = Note(
        note_id="abc123",
        xsec_token="TOK_XYZ",
        title="春季 <极简> 穿搭",
        description="第一行正文\n#春季穿搭[话题]# #ootd[话题]#\n第二行",
        note_type="normal",
        url="https://www.xiaohongshu.com/explore/abc123?xsec_token=TOK_XYZ&xsec_source=pc_search&foo=bar#frag",
        liked_count=120,
        collected_count=45,
        comment_count=6,
        share_count=3,
    )
    cap_keep = render_caption(note, preserve_xsec_token=True)
    assert "<b>春季 &lt;极简&gt; 穿搭</b>" in cap_keep
    assert "<blockquote><b>#春季穿搭 #ootd</b></blockquote>" in cap_keep
    assert "赞 120 / 藏 45 / 评 6 / 转 3" in cap_keep
    assert "xsec_token=TOK_XYZ" in cap_keep
    assert "foo=bar" not in cap_keep

    clean = format_note_url(note.url, preserve_xsec_token=False)
    assert clean == "https://www.xiaohongshu.com/explore/abc123"


def test_media_downloader_backup_fallback_and_cleanup(tmp_path: Path) -> None:
    async def _run() -> None:
        async def fail_primary(_req: web.Request) -> web.Response:
            return web.Response(status=403, text="expired")

        async def ok_backup(_req: web.Request) -> web.Response:
            return web.Response(body=b"video-bytes-ok", content_type="video/mp4")

        app = web.Application()
        app.router.add_get("/master.mp4", fail_primary)
        app.router.add_get("/backup.mp4", ok_backup)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        dl = MediaDownloader(tmp_path / "tmp_media", retries=0)
        try:
            note = Note(
                note_id="vid01",
                xsec_token="t",
                title="v",
                description="",
                note_type="video",
                url="https://www.xiaohongshu.com/explore/vid01",
                media=(
                    MediaItem(
                        media_type=MediaType.VIDEO,
                        url=f"http://127.0.0.1:{port}/master.mp4",
                        backup_urls=(f"http://127.0.0.1:{port}/backup.mp4",),
                    ),
                ),
            )
            items = await dl.download_note_media(note)
            assert len(items) == 1
            assert items[0].path.suffix == ".mp4"
            assert items[0].path.read_bytes() == b"video-bytes-ok"
            dl.cleanup_note_dir("vid01")
            assert not dl.note_dir("vid01").exists()
        finally:
            await dl.close()
            await runner.cleanup()

    asyncio.run(_run())


class _FakeBot:
    def __init__(self, *, fail_media: bool = False) -> None:
        self.fail_media = fail_media
        self.calls: list[tuple[str, dict]] = []
        self._msg_id = 100

    async def send_message(self, chat_id, text, **kwargs):
        self._msg_id += 1
        self.calls.append(("send_message", {"chat_id": chat_id, "text": text}))
        return SimpleNamespace(message_id=self._msg_id)

    async def send_photo(self, chat_id, photo, **kwargs):
        if self.fail_media:
            raise RuntimeError("upload boom")
        self._msg_id += 1
        self.calls.append(("send_photo", {"chat_id": chat_id, "caption": kwargs.get("caption")}))
        return SimpleNamespace(message_id=self._msg_id)

    async def send_media_group(self, chat_id, media, **kwargs):
        if self.fail_media:
            raise RuntimeError("album boom")
        msgs = []
        for _ in media:
            self._msg_id += 1
            msgs.append(SimpleNamespace(message_id=self._msg_id))
        self.calls.append(
            (
                "send_media_group",
                {
                    "chat_id": chat_id,
                    "count": len(media),
                    "reply_to_message_id": kwargs.get("reply_to_message_id"),
                },
            )
        )
        return msgs


def test_publisher_chunking_and_no_text_fallback(tmp_path: Path) -> None:
    dummy = tmp_path / "img.jpg"
    dummy.write_bytes(b"img")
    note = Note(
        note_id="n_album",
        xsec_token="tok",
        title="多图测试",
        description="desc",
        note_type="normal",
        url="https://www.xiaohongshu.com/explore/n_album?xsec_token=tok",
    )
    media_12 = [
        DownloadedMedia(item=MediaItem(MediaType.IMAGE, "https://img/1.jpg"), path=dummy)
        for _ in range(12)
    ]

    async def _run() -> None:
        bot = _FakeBot()
        pub = TelegramPublisher(bot, "@chan", preserve_xsec_token=True)
        res = await pub.publish_note(note, media_12)
        assert res.status is PublishStatus.SENT
        assert len(res.telegram_message_ids) == 12
        assert len(bot.calls) == 2
        assert bot.calls[0][1]["count"] == 10
        assert bot.calls[0][1]["reply_to_message_id"] is None
        assert bot.calls[1][1]["count"] == 2
        assert bot.calls[1][1]["reply_to_message_id"] == res.telegram_message_ids[9]

        # When media fails, MUST NOT call send_message text fallback
        bad_bot = _FakeBot(fail_media=True)
        bad_pub = TelegramPublisher(bad_bot, "@chan")
        res_fail = await bad_pub.publish_note(note, media_12[:1])
        assert res_fail.status is PublishStatus.FAILED
        assert all(name != "send_message" for name, _ in bad_bot.calls)

    asyncio.run(_run())


def test_live_photo_video_backup_fallback(tmp_path: Path) -> None:
    async def _run() -> None:
        async def ok_img(_req: web.Request) -> web.Response:
            return web.Response(body=b"\xff\xd8\xffimg", content_type="image/jpeg")

        async def fail_live(_req: web.Request) -> web.Response:
            return web.Response(status=403, text="forbidden")

        async def ok_live_bak(_req: web.Request) -> web.Response:
            return web.Response(body=b"live-video-ok", content_type="video/mp4")

        app = web.Application()
        app.router.add_get("/hd.jpg", ok_img)
        app.router.add_get("/live_265.mp4", fail_live)
        app.router.add_get("/live_264.mp4", ok_live_bak)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        dl = MediaDownloader(tmp_path / "tmp_media", retries=0)
        try:
            note = Note(
                note_id="live01",
                xsec_token="t",
                title="live",
                description="",
                note_type="normal",
                url="https://www.xiaohongshu.com/explore/live01",
                media=(
                    MediaItem(
                        media_type=MediaType.LIVE_PHOTO,
                        url=f"http://127.0.0.1:{port}/hd.jpg",
                        live_video_url=f"http://127.0.0.1:{port}/live_265.mp4",
                        live_video_backup_urls=(f"http://127.0.0.1:{port}/live_264.mp4",),
                    ),
                ),
            )
            items = await dl.download_note_media(note)
            assert len(items) == 1
            assert items[0].path.read_bytes() == b"\xff\xd8\xffimg"
            assert items[0].live_video_path is not None
            assert items[0].live_video_path.read_bytes() == b"live-video-ok"
        finally:
            await dl.close()
            await runner.cleanup()

    asyncio.run(_run())


def test_guess_extension_ignores_octet_stream_for_m4s_video() -> None:
    from rednote2tg_mcp.media import _guess_extension

    assert _guess_extension("http://cdn/video.m4s?b=1", "application/octet-stream", MediaType.VIDEO) == ".mp4"
    assert _guess_extension("http://cdn/pic", "application/octet-stream", MediaType.IMAGE) == ".jpg"


def test_publisher_sends_video_with_cover_as_media_group(tmp_path: Path) -> None:
    cover = tmp_path / "cover.jpg"
    video = tmp_path / "video.mp4"
    cover.write_bytes(b"\xff\xd8\xffcover")
    video.write_bytes(b"mp4bytes")
    note = Note(
        note_id="n_vid_album",
        xsec_token="tok",
        title="封面+视频测试",
        description="正文",
        note_type="video",
        url="https://www.xiaohongshu.com/explore/n_vid_album",
    )
    media = [
        DownloadedMedia(item=MediaItem(MediaType.IMAGE, "https://ci.xiaohongshu.com/cover"), path=cover),
        DownloadedMedia(item=MediaItem(MediaType.VIDEO, "https://bak/video.mp4"), path=video),
    ]

    async def _run() -> None:
        bot = _FakeBot()
        pub = TelegramPublisher(bot, "@chan")
        res = await pub.publish_note(note, media)
        assert res.status is PublishStatus.SENT
        assert len(res.telegram_message_ids) == 2
        assert len(bot.calls) == 1
        assert bot.calls[0][0] == "send_media_group"
        assert bot.calls[0][1]["count"] == 2

    asyncio.run(_run())


def test_media_downloader_oversize_origin_fallback_and_logging(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    hits: list[str] = []

    async def _run() -> None:
        async def big_origin(req: web.Request) -> web.Response:
            hits.append(req.path_qs)
            # 2 MB > 1 MB limit (detected immediately via Content-Length)
            return web.Response(body=b"x" * (2 * 1024 * 1024), content_type="video/mp4")

        async def ok_stream(req: web.Request) -> web.Response:
            hits.append(req.path_qs)
            return web.Response(body=b"smaller-stream-ok", content_type="video/mp4")

        app = web.Application()
        app.router.add_get("/pre_post/big_orig", big_origin)
        app.router.add_get("/stream/1080p.mp4", ok_stream)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        dl = MediaDownloader(tmp_path / "tmp_media", retries=2, max_video_size_mb=1)
        try:
            note = Note(
                note_id="note_big_4k",
                xsec_token="t",
                title="4k",
                description="",
                note_type="video",
                url="https://www.xiaohongshu.com/explore/note_big_4k",
                media=(
                    MediaItem(
                        media_type=MediaType.VIDEO,
                        # Two mirrors sharing the exact same origin path -> second must be skipped after first oversize
                        url=f"http://127.0.0.1:{port}/pre_post/big_orig?m=bd",
                        backup_urls=(
                            f"http://127.0.0.1:{port}/pre_post/big_orig?m=hw",
                            f"http://127.0.0.1:{port}/stream/1080p.mp4",
                        ),
                    ),
                ),
            )
            with caplog.at_level(logging.INFO, logger="rednote2tg_mcp.media"):
                items = await dl.download_note_media(note)
            assert len(items) == 1
            assert items[0].path.read_bytes() == b"smaller-stream-ok"
            # Must not retry big_orig and must skip second mirror sharing path pre_post/big_orig
            assert hits == ["/pre_post/big_orig?m=bd", "/stream/1080p.mp4"]
            messages = [r.getMessage() for r in caplog.records]
            assert any("视频超限回退:" in m and "note_id=note_big_4k" in m and "source=origin" in m for m in messages)
            assert any("视频超限回退成功:" in m and "note_id=note_big_4k" in m and "fallback_source=stream" in m for m in messages)
        finally:
            await dl.close()
            await runner.cleanup()

    asyncio.run(_run())


def test_media_downloader_chunked_oversize_and_all_oversize_logging(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    hits: list[str] = []

    async def _run() -> None:
        async def chunked_big(req: web.Request) -> web.StreamResponse:
            hits.append(req.path)
            resp = web.StreamResponse(status=200, headers={"Content-Type": "video/mp4"})
            await resp.prepare(req)
            # Send 1.25 MB in chunks without Content-Length (> 1 MB limit)
            for _ in range(20):
                try:
                    await resp.write(b"a" * (64 * 1024))
                except Exception:
                    break
            return resp

        app = web.Application()
        app.router.add_get("/pre_post/chunked_big", chunked_big)
        app.router.add_get("/stream/also_big.mp4", chunked_big)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        dl = MediaDownloader(tmp_path / "tmp_media", retries=2, max_video_size_mb=1)
        try:
            note = Note(
                note_id="note_all_big",
                xsec_token="t",
                title="all big",
                description="",
                note_type="video",
                url="https://www.xiaohongshu.com/explore/note_all_big",
                media=(
                    MediaItem(
                        media_type=MediaType.VIDEO,
                        url=f"http://127.0.0.1:{port}/pre_post/chunked_big",
                        backup_urls=(f"http://127.0.0.1:{port}/stream/also_big.mp4",),
                    ),
                ),
            )
            with caplog.at_level(logging.WARNING, logger="rednote2tg_mcp.media"):
                with pytest.raises(RuntimeError, match="所有媒体地址下载失败"):
                    await dl.download_note_media(note)
            # Neither oversize URL should be retried
            assert hits == ["/pre_post/chunked_big", "/stream/also_big.mp4"]
            assert not dl.note_dir("note_all_big").exists()
            messages = [r.getMessage() for r in caplog.records]
            assert sum("视频超限回退:" in m for m in messages) == 2
            assert any("视频全部档位超限:" in m and "note_id=note_all_big" in m for m in messages)
        finally:
            await dl.close()
            await runner.cleanup()

    asyncio.run(_run())
