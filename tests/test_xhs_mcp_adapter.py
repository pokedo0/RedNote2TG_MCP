from __future__ import annotations

import asyncio
import base64
from typing import Any

from aiohttp import web

from rednote2tg_mcp.adapters.xhs_mcp.client import XhsMcpClient, parse_chinese_count
from rednote2tg_mcp.config import XhsMcpConfig
from rednote2tg_mcp.exceptions import (
    LoginRequiredError,
    NoteUnavailableError,
    ProviderTransientError,
    RateLimitedError,
    RiskVerificationError,
)
from rednote2tg_mcp.models import MediaType, SearchFilters


def test_parse_chinese_count() -> None:
    assert parse_chinese_count(0) == 0
    assert parse_chinese_count("123") == 123
    assert parse_chinese_count("1.2万") == 12000
    assert parse_chinese_count("3.5千") == 3500
    assert parse_chinese_count("10+") == 10
    assert parse_chinese_count("") is None
    assert parse_chinese_count(None) is None


async def _with_mock_server(handler_map: dict[str, Any], fn: Any) -> Any:
    app = web.Application()
    for spec, handler in handler_map.items():
        method, path = spec.split(" ", 1)
        app.router.add_route(method, path, handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    try:
        return await fn(base_url)
    finally:
        await runner.cleanup()


def test_xhs_mcp_client_search_detail_qrcode_and_auth() -> None:
    seen_auth: list[str] = []
    seen_detail_bodies: list[dict] = []

    async def health(_req: web.Request) -> web.Response:
        return web.json_response(
            {"success": True, "data": {"status": "healthy", "service": "xiaohongshu-mcp", "version": "test"}}
        )

    async def login_status(req: web.Request) -> web.Response:
        seen_auth.append(req.headers.get("Authorization", ""))
        return web.json_response(
            {"success": True, "data": {"is_logged_in": True, "username": "测试小号", "user_id": "u123"}}
        )

    async def qrcode(req: web.Request) -> web.Response:
        seen_auth.append(req.headers.get("Authorization", ""))
        img_b64 = base64.b64encode(b"fake-png-bytes").decode("ascii")
        return web.json_response(
            {
                "success": True,
                "data": {
                    "is_logged_in": False,
                    "timeout": "4m0s",
                    "img": f"data:image/png;base64,{img_b64}",
                },
            }
        )

    async def search(req: web.Request) -> web.Response:
        body = await req.json()
        assert body["keyword"] == "春季穿搭"
        assert body["max_results"] == 40
        assert body["filters"] == {"publish_time": "一周内"}
        return web.json_response(
            {
                "success": True,
                "data": {
                    "count": 2,
                    "scroll_rounds": 1,
                    "pages_loaded": 2,
                    "has_more": True,
                    "stop_reason": "target_reached",
                    "feeds": [
                        {"id": "live1", "modelType": "live_v2"},
                        {
                            "id": "note_img_1",
                            "xsecToken": "tok_1",
                            "modelType": "note",
                            "noteCard": {
                                "type": "normal",
                                "displayTitle": "春装分享",
                                "user": {"userId": "u1", "nickname": "作者A"},
                                "interactInfo": {
                                    "likedCount": "1.2万",
                                    "collectedCount": "345",
                                    "commentCount": "12",
                                    "sharedCount": "8",
                                },
                                "cover": {"urlDefault": "https://img/cover.jpg"},
                            },
                        },
                    ],
                },
            }
        )

    async def detail(req: web.Request) -> web.Response:
        body = await req.json()
        seen_detail_bodies.append(body)
        if body["feed_id"] == "note_vid_1":
            return web.json_response(
                {
                    "success": True,
                    "data": {
                        "feed_id": "note_vid_1",
                        "data": {
                            "note": {
                                "noteId": "note_vid_1",
                                "xsecToken": "tok_v",
                                "title": "视频笔记",
                                "desc": "视频正文 #穿搭[话题]#",
                                "type": "video",
                                "user": {"userId": "u2", "nickname": "作者V"},
                                "interactInfo": {"likedCount": "50"},
                                "video": {
                                    "media": {
                                        "stream": {
                                            "h264": [
                                                {
                                                    "masterUrl": "https://cdn/master.mp4?sign=1",
                                                    "backupUrls": ["https://cdn/bak.mp4"],
                                                    "width": 1080,
                                                    "height": 1920,
                                                    "size": 10 * 1024 * 1024,
                                                    "defaultStream": 1,
                                                }
                                            ]
                                        }
                                    }
                                },
                            }
                        },
                    },
                }
            )
        return web.json_response(
            {
                "success": True,
                "data": {
                    "feed_id": "note_img_1",
                    "data": {
                        "note": {
                            "noteId": "note_img_1",
                            "xsecToken": "tok_1",
                            "title": "实况图文",
                            "desc": "正文内容",
                            "type": "normal",
                            "imageList": [
                                {
                                    "width": 1000,
                                    "height": 1500,
                                    "urlDefault": "https://cdn/p1.jpg",
                                    "urlPre": "https://cdn/p1_pre.jpg",
                                    "livePhoto": True,
                                }
                            ],
                        }
                    },
                },
            }
        )

    async def _run() -> None:
        async def _exercise(base_url: str) -> None:
            client = XhsMcpClient(
                XhsMcpConfig(base_url=base_url, auth_token="tok-secret"),
                upload_live_photo=False,
            )
            try:
                h = await client.check_health()
                assert h.healthy is True
                login = await client.check_login_status()
                assert login.is_logged_in is True
                assert login.username == "测试小号"
                qr = await client.get_login_qrcode()
                assert qr.image_bytes == b"fake-png-bytes"
                assert seen_auth == ["Bearer tok-secret", "Bearer tok-secret"]

                res = await client.search_notes(
                    "春季穿搭",
                    max_results=40,
                    filters=SearchFilters(publish_time="一周内"),
                )
                assert len(res.candidates) == 1  # live_v2 filtered out
                c = res.candidates[0]
                assert c.note_id == "note_img_1"
                assert c.interactions.liked_count == 12000

                note_img = await client.get_note_detail("note_img_1", "tok_1")
                assert seen_detail_bodies[0]["load_all_comments"] is False
                assert len(note_img.media) == 1
                assert note_img.media[0].media_type is MediaType.IMAGE  # Live Photo -> static image
                assert note_img.media[0].backup_urls == ("https://cdn/p1_pre.jpg",)

                note_vid = await client.get_note_detail("note_vid_1", "tok_v")
                assert len(note_vid.media) == 1
                assert note_vid.media[0].media_type is MediaType.VIDEO
                assert note_vid.media[0].url == "https://cdn/master.mp4?sign=1"
                assert note_vid.media[0].backup_urls == ("https://cdn/bak.mp4",)
            finally:
                await client.close()

        await _with_mock_server(
            {
                "GET /health": health,
                "GET /api/v1/login/status": login_status,
                "GET /api/v1/login/qrcode": qrcode,
                "POST /api/v1/feeds/search": search,
                "POST /api/v1/feeds/detail": detail,
            },
            _exercise,
        )

    asyncio.run(_run())


def test_xhs_mcp_error_classification() -> None:
    client = XhsMcpClient(XhsMcpConfig(base_url="http://127.0.0.1:1"))

    e1 = client._classify_error(
        429, {"code": "VERIFICATION_REQUIRED", "error": "安全验证"}, "", context="search"
    )
    assert isinstance(e1, RiskVerificationError)

    e2 = client._classify_error(
        401, {"code": "LOGIN_REQUIRED", "error": "未登录"}, "", context="search"
    )
    assert isinstance(e2, LoginRequiredError)

    e3 = client._classify_error(
        429, {"code": "RATE_LIMITED", "error": "频率限制 300012"}, "", context="search"
    )
    assert isinstance(e3, RateLimitedError)

    e4 = client._classify_error(
        500,
        {"code": "GET_FEED_DETAIL_FAILED", "details": "无法获取初始状态数据"},
        "",
        context="detail",
    )
    assert isinstance(e4, NoteUnavailableError)

    e5 = client._classify_error(502, None, "Bad Gateway", context="search")
    assert isinstance(e5, ProviderTransientError)
