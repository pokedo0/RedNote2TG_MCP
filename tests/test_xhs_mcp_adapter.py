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
                assert note_vid.media[0].url == "https://cdn/bak.mp4"
                assert note_vid.media[0].backup_urls == ("https://cdn/master.mp4?sign=1",)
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


def test_hd_image_candidates_and_token_prefixes() -> None:
    from rednote2tg_mcp.adapters.xhs_mcp.client import _build_image_candidates

    # 1. With fileId -> ci.xiaohongshu.com JPEG first, sns-img-bd second, urlDefault/urlPre fallback
    c1 = _build_image_candidates(
        {
            "fileId": "1040g0083249ukhl3go6g5n5opqk5ncgp20vtpr8",
            "urlDefault": "http://sns-webpic-qc.xhscdn.com/202609031634/abc/1040g0083249ukhl3go6g5n5opqk5ncgp20vtpr8!nd_dft_wlteh_webp_3",
            "urlPre": "http://sns-webpic-qc.xhscdn.com/202609031634/def/1040g0083249ukhl3go6g5n5opqk5ncgp20vtpr8!nd_prv_wlteh_webp_3",
        }
    )
    assert c1[0] == "https://ci.xiaohongshu.com/1040g0083249ukhl3go6g5n5opqk5ncgp20vtpr8?imageView2/format/jpeg"
    assert c1[1] == "https://sns-img-bd.xhscdn.com/1040g0083249ukhl3go6g5n5opqk5ncgp20vtpr8"
    assert c1[2].endswith("!nd_dft_wlteh_webp_3")
    assert c1[3].endswith("!nd_prv_wlteh_webp_3")

    # 2. Missing fileId (older MCP) with spectrum/ and notes_pre_post/ path prefixes
    c2 = _build_image_candidates(
        {
            "urlDefault": "https://sns-webpic-qc.xhscdn.com/202612270100/hash123/spectrum/1040g_spec!nd_dft_wlteh_webp_3",
            "urlPre": "https://sns-webpic-qc.xhscdn.com/202612270100/hash456/spectrum/1040g_spec!nd_prv_wlteh_webp_3",
        }
    )
    assert c2[0] == "https://ci.xiaohongshu.com/spectrum/1040g_spec?imageView2/format/jpeg"
    assert c2[1] == "https://sns-img-bd.xhscdn.com/spectrum/1040g_spec"

    # 3. fileId missing prefix while urlDefault has notes_pre_post/<fileId>
    c3 = _build_image_candidates(
        {
            "fileId": "1040g_new",
            "urlDefault": "https://sns-webpic-qc.xhscdn.com/202612270100/hash/notes_pre_post/1040g_new!nd_dft_wlteh_webp_3",
        }
    )
    assert c3[0] == "https://ci.xiaohongshu.com/notes_pre_post/1040g_new?imageView2/format/jpeg"
    assert "https://ci.xiaohongshu.com/1040g_new?imageView2/format/jpeg" in c3


def test_hd_video_origin_first_and_resolution_ordering() -> None:
    from rednote2tg_mcp.adapters.xhs_mcp.client import _pick_best_video_stream

    mb = 1024 * 1024
    video_with_origin = {
        "consumer": {"originVideoKey": "pre_post/orig_001"},
        "media": {
            "stream": {
                "h265": [
                    {
                        "masterUrl": "https://m/265_private.mp4?sign=1",
                        "backupUrls": ["https://b/265_private.mp4"],
                        "width": 2160,
                        "height": 3840,
                        "size": 20 * mb,
                        "videoBitrate": 9000000,
                        "streamDesc": "stream_330",
                        "videoCodec": "hevc",
                    },
                    {
                        "masterUrl": "https://m/265_1080.mp4?sign=1",
                        "backupUrls": ["https://b/265_1080.mp4"],
                        "width": 1080,
                        "height": 1920,
                        "size": 18 * mb,
                        "videoBitrate": 4500000,
                        "streamDesc": "WEB_309",
                        "videoCodec": "hevc",
                        "defaultStream": 0,
                    },
                    {
                        "masterUrl": "https://m/265_540_def.mp4?sign=1",
                        "backupUrls": ["https://b/265_540_def.mp4"],
                        "width": 540,
                        "height": 960,
                        "size": 6 * mb,
                        "videoBitrate": 1200000,
                        "streamDesc": "WEB_259",
                        "videoCodec": "hevc",
                        "defaultStream": 1,
                    },
                ],
                "h264": [
                    {
                        "masterUrl": "https://m/264_1080.mp4?sign=1",
                        "backupUrls": ["https://b/264_1080.mp4"],
                        "width": 1080,
                        "height": 1920,
                        "size": 25 * mb,
                        "videoBitrate": 5000000,
                        "streamDesc": "WEB_259",
                        "videoCodec": "h264",
                    }
                ],
            }
        },
    }

    # 1. With consumer.originVideoKey: native watermark-free origin (bd + hw) comes FIRST,
    #    followed by best non-private muxed stream (H.265 1080p) as automatic fallback.
    picked = _pick_best_video_stream(video_with_origin, max_video_size_bytes=48 * mb)
    assert picked is not None
    assert picked.url == "https://sns-video-bd.xhscdn.com/pre_post/orig_001"
    assert picked.backup_urls[0] == "https://sns-video-hw.xhscdn.com/pre_post/orig_001"
    assert picked.backup_urls[1] == "https://b/265_1080.mp4"
    assert picked.backup_urls[2] == "https://m/265_1080.mp4?sign=1"
    assert "https://b/265_private.mp4" not in (picked.url, *picked.backup_urls)

    # 2. Without originVideoKey: resolution strictly dominates (4K > 2K > 1080P > 720P > 540P),
    #    even when higher resolution is H.264 and lower resolution is H.265.
    res_ladder = {
        "media": {
            "stream": {
                "h265": [
                    {
                        "backupUrls": ["https://b/720_265.mp4"],
                        "width": 1280,
                        "height": 720,
                        "size": 4 * mb,
                        "streamType": 309,
                        "streamDesc": "WEB_309",
                    },
                    {
                        "backupUrls": ["https://b/2k_265.mp4"],
                        "width": 2560,
                        "height": 1440,
                        "size": 24 * mb,
                        "streamType": 310,
                        "streamDesc": "WEB_310",
                    },
                ],
                "h264": [
                    {
                        "backupUrls": ["https://b/4k_264.mp4"],
                        "width": 3840,
                        "height": 2160,
                        "size": 40 * mb,
                        "streamType": 261,
                        "streamDesc": "2160p_261",
                    },
                    {
                        "backupUrls": ["https://b/1080_264.mp4"],
                        "width": 1920,
                        "height": 1080,
                        "size": 14 * mb,
                        "streamType": 261,
                        "streamDesc": "1080p_261",
                    },
                ],
            }
        }
    }
    picked_4k = _pick_best_video_stream(res_ladder, max_video_size_bytes=48 * mb)
    assert picked_4k is not None
    assert (picked_4k.url, *picked_4k.backup_urls) == (
        "https://b/4k_264.mp4",
        "https://b/2k_265.mp4",
        "https://b/1080_264.mp4",
        "https://b/720_265.mp4",
    )

    # 3. When 4K exceeds budget (40MB > 30MB), picks 2K (24MB) -> 1080P -> 720P
    picked_2k = _pick_best_video_stream(res_ladder, max_video_size_bytes=30 * mb)
    assert picked_2k is not None
    assert picked_2k.url == "https://b/2k_265.mp4"

    # 4. 1080P H.264 beats 720P H.265
    h264_1080_vs_h265_720 = {
        "media": {
            "stream": {
                "h265": [
                    {
                        "backupUrls": ["https://b/720_265.mp4"],
                        "width": 1280,
                        "height": 720,
                        "size": 3 * mb,
                        "streamType": 309,
                    }
                ],
                "h264": [
                    {
                        "backupUrls": ["https://b/1080_264.mp4"],
                        "width": 1920,
                        "height": 1080,
                        "size": 12 * mb,
                        "streamType": 261,
                    }
                ],
            }
        }
    }
    picked_1080 = _pick_best_video_stream(h264_1080_vs_h265_720, max_video_size_bytes=48 * mb)
    assert picked_1080 is not None
    assert picked_1080.url == "https://b/1080_264.mp4"

    # 5. Same resolution: watermark-free stream (258 / 309) beats watermarked streamType 259
    same_res_wm = {
        "media": {
            "stream": {
                "h264": [
                    {
                        "backupUrls": ["https://b/720_wm_259.mp4"],
                        "width": 960,
                        "height": 720,
                        "size": 2 * mb,
                        "videoBitrate": 900000,
                        "streamType": 259,
                        "streamDesc": "MINI_APP_259",
                    },
                    {
                        "backupUrls": ["https://b/720_clean_258.mp4"],
                        "width": 960,
                        "height": 720,
                        "size": 2 * mb,
                        "videoBitrate": 700000,
                        "streamType": 258,
                        "streamDesc": "X264_MP4",
                    },
                ],
            }
        }
    }
    picked_clean = _pick_best_video_stream(same_res_wm, max_video_size_bytes=48 * mb)
    assert picked_clean is not None
    assert picked_clean.url == "https://b/720_clean_258.mp4"

    # 6. Empty stream -> originVideoKey (bd + hw)
    picked_origin = _pick_best_video_stream(
        {"consumer": {"originVideoKey": "pre_post/only_origin"}},
        max_video_size_bytes=48 * mb,
    )
    assert picked_origin is not None
    assert picked_origin.url == "https://sns-video-bd.xhscdn.com/pre_post/only_origin"
    assert picked_origin.backup_urls == ("https://sns-video-hw.xhscdn.com/pre_post/only_origin",)


def test_h5_cookie_free_origin_video_key_fallback() -> None:
    note_id = "6a8a00000000000000000001"
    seen_h5_cookies: list[str] = []
    h5_calls: list[str] = []

    async def detail(req: web.Request) -> web.Response:
        return web.json_response(
            {
                "success": True,
                "data": {
                    "note": {
                        "noteId": note_id,
                        "xsecToken": "tok_abc",
                        "title": "PC 缺原片 key 的视频",
                        "desc": "",
                        "type": "video",
                        "video": {
                            "media": {
                                "stream": {
                                    "h264": [
                                        {
                                            "width": 960,
                                            "height": 720,
                                            "size": 2 * 1024 * 1024,
                                            "streamType": 259,
                                            "streamDesc": "MINI_APP_259",
                                            "backupUrls": ["http://bak/720_259.mp4"],
                                        }
                                    ]
                                }
                            }
                        },
                    }
                },
            }
        )

    async def h5_page(req: web.Request) -> web.Response:
        h5_calls.append(str(req.rel_url))
        seen_h5_cookies.append(req.headers.get("Cookie", ""))
        html = (
            "<html><script>window.__INITIAL_STATE__="
            '{"noteData":{"data":{"noteData":{"noteId":"'
            + note_id
            + '","video":{"consumer":{"originVideoKey":"pre_post/native_1080p_key"},"extra":undefined}}}}}'
            "</script></html>"
        )
        return web.Response(text=html, content_type="text/html")

    async def _run() -> None:
        async def _exercise(base_url: str) -> None:
            client = XhsMcpClient(
                XhsMcpConfig(base_url=base_url),
                h5_origin_base_url=base_url,
            )
            try:
                note = await client.get_note_detail(note_id, "tok_abc")
                assert len(h5_calls) == 1
                assert f"/discovery/item/{note_id}" in h5_calls[0]
                assert seen_h5_cookies == [""]
                assert len(note.media) == 1
                assert note.media[0].url == "https://sns-video-bd.xhscdn.com/pre_post/native_1080p_key"
                assert note.media[0].backup_urls == (
                    "https://sns-video-hw.xhscdn.com/pre_post/native_1080p_key",
                    "http://bak/720_259.mp4",
                )
            finally:
                await client.close()

        await _with_mock_server(
            {
                "POST /api/v1/feeds/detail": detail,
                f"GET /discovery/item/{note_id}": h5_page,
            },
            _exercise,
        )

    asyncio.run(_run())


def test_live_photo_h265_priority_and_backup_urls() -> None:
    from rednote2tg_mcp.adapters.xhs_mcp.client import _extract_live_photo_video_urls

    urls = _extract_live_photo_video_urls(
        {
            "livePhoto": True,
            "stream": {
                "h264": [
                    {
                        "masterUrl": "https://m/live_264.mp4?sign=1",
                        "backupUrls": ["https://b/live_264.mp4"],
                        "weight": 100,
                    }
                ],
                "h265": [
                    {
                        "masterUrl": "https://m/live_265.mp4?sign=1",
                        "backupUrls": ["https://b/live_265.mp4"],
                        "weight": 80,
                    }
                ],
            },
        }
    )
    assert urls == (
        "https://b/live_265.mp4",
        "https://m/live_265.mp4?sign=1",
        "https://b/live_264.mp4",
        "https://m/live_264.mp4?sign=1",
    )


def test_video_avoids_silent_fmp4_m4s_and_picks_1080p_muxed_mp4() -> None:
    """Regression based on 2026-12 live XHS payload: EF5 streams are silent fMP4/.m4s while EF4 has 1080p muxed MP4."""
    from rednote2tg_mcp.adapters.xhs_mcp.client import _pick_best_video_stream

    mb = 1024 * 1024
    live_style_video = {
        "media": {
            "stream": {
                "EF4": [
                    {
                        "streamDesc": "WEB_259",
                        "format": "mp4",
                        "videoCodec": "EF4",
                        "audioCodec": "aac",
                        "audioChannels": 2,
                        "width": 1280,
                        "height": 720,
                        "size": 3 * mb,
                        "videoBitrate": 1042854,
                        "backupUrls": ["http://bak/720p_259.mp4"],
                        "masterUrl": "http://master/720p_259.mp4",
                    },
                    {
                        "streamDesc": "1080p_261",
                        "format": "mp4",
                        "videoCodec": "EF4",
                        "audioCodec": "aac",
                        "audioChannels": 2,
                        "width": 1920,
                        "height": 1080,
                        "size": 9 * mb,
                        "videoBitrate": 2772157,
                        "backupUrls": ["http://bak/1080p_261.mp4"],
                        "masterUrl": "http://master/1080p_261.mp4",
                    },
                ],
                "EF5": [
                    {
                        "streamDesc": "FMP4_2K4K_3102_web",
                        "format": "fmp4",
                        "videoCodec": "EF5",
                        "audioCodec": "",
                        "audioChannels": 0,
                        "width": 3840,
                        "height": 2160,
                        "size": 17 * mb,
                        "videoBitrate": 5334977,
                        "backupUrls": ["http://bak/4k_3102.m4s"],
                        "masterUrl": "http://master/4k_3102.m4s",
                    }
                ],
            }
        }
    }
    picked = _pick_best_video_stream(live_style_video, max_video_size_bytes=48 * mb)
    assert picked is not None
    assert picked.url == "http://bak/1080p_261.mp4"
    assert picked.width == 1920
    assert picked.height == 1080


def test_video_note_includes_hd_cover_before_video() -> None:
    async def detail(req: web.Request) -> web.Response:
        body = await req.json()
        if body["feed_id"] == "vid_with_cover":
            return web.json_response(
                {
                    "success": True,
                    "data": {
                        "note": {
                            "noteId": "vid_with_cover",
                            "xsecToken": "tok",
                            "title": "带封面视频",
                            "desc": "",
                            "type": "video",
                            "imageList": [
                                {
                                    "width": 1080,
                                    "height": 1920,
                                    "fileId": "notes_pre_post/cover_fid_1",
                                    "urlDefault": "https://sns-webpic-qc.xhscdn.com/202612270200/abc/notes_pre_post/cover_fid_1!nd_dft_wlteh_webp_3",
                                }
                            ],
                            "video": {
                                "media": {
                                    "stream": {
                                        "EF4": [
                                            {
                                                "format": "mp4",
                                                "audioCodec": "aac",
                                                "audioChannels": 2,
                                                "width": 1080,
                                                "height": 1920,
                                                "size": 5 * 1024 * 1024,
                                                "backupUrls": ["http://bak/v1.mp4"],
                                                "masterUrl": "http://master/v1.mp4",
                                            }
                                        ]
                                    }
                                }
                            },
                        }
                    },
                }
            )
        return web.json_response(
            {
                "success": True,
                "data": {
                    "note": {
                        "noteId": "vid_frame_fallback",
                        "xsecToken": "tok",
                        "title": "无imageList首帧兜底",
                        "desc": "",
                        "type": "video",
                        "video": {
                            "image": {"firstFrameFileid": "notes_pre_post/frame_fid_2"},
                            "media": {
                                "stream": {
                                    "EF4": [
                                        {
                                            "format": "mp4",
                                            "backupUrls": ["http://bak/v2.mp4"],
                                        }
                                    ]
                                }
                            },
                        },
                    }
                },
            }
        )

    async def _run() -> None:
        async def _exercise(base_url: str) -> None:
            client = XhsMcpClient(XhsMcpConfig(base_url=base_url))
            try:
                n1 = await client.get_note_detail("vid_with_cover", "tok")
                assert [m.media_type for m in n1.media] == [MediaType.IMAGE, MediaType.VIDEO]
                assert n1.media[0].url == "https://ci.xiaohongshu.com/notes_pre_post/cover_fid_1?imageView2/format/jpeg"
                assert n1.media[1].url == "http://bak/v1.mp4"

                n2 = await client.get_note_detail("vid_frame_fallback", "tok")
                assert [m.media_type for m in n2.media] == [MediaType.IMAGE, MediaType.VIDEO]
                assert n2.media[0].url == "https://ci.xiaohongshu.com/notes_pre_post/frame_fid_2?imageView2/format/jpeg"
                assert n2.media[1].url == "http://bak/v2.mp4"
            finally:
                await client.close()

        await _with_mock_server({"POST /api/v1/feeds/detail": detail}, _exercise)

    asyncio.run(_run())
