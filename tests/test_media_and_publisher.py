from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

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
