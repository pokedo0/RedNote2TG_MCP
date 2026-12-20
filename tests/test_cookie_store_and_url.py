from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from rednote2tg_mcp.adapters.xhs_mcp.cookie_store import (
    CookieStore,
    CookieValidationError,
    parse_cookies_input,
)
from rednote2tg_mcp.adapters.xhs_mcp.url_parser import parse_note_url, resolve_note_url


def test_parse_cookies_header_string_and_cookie_editor_json() -> None:
    header = "Cookie: a1=abc123; web_session=sess_xyz; gid=g1"
    parsed = parse_cookies_input(header)
    names = {c["name"]: c for c in parsed}
    assert names["web_session"]["value"] == "sess_xyz"
    assert names["web_session"]["domain"] == ".xiaohongshu.com"
    assert names["web_session"]["httpOnly"] is True

    ce_json = json.dumps(
        [
            {
                "name": "web_session",
                "value": "sess_json",
                "domain": ".xiaohongshu.com",
                "path": "/",
                "expirationDate": 1800000000,
                "sameSite": "no_restriction",
                "httpOnly": True,
                "secure": True,
            }
        ]
    )
    parsed_json = parse_cookies_input(ce_json)
    assert parsed_json[0]["value"] == "sess_json"
    assert parsed_json[0]["expires"] == 1800000000.0
    assert parsed_json[0]["sameSite"] == "None"


def test_parse_cookies_rejects_missing_web_session() -> None:
    with pytest.raises(CookieValidationError, match="web_session"):
        parse_cookies_input("a1=only_a1; gid=123")


def test_cookie_store_preserves_seed_and_rolls_back(tmp_path: Path) -> None:
    cookies_file = tmp_path / "cookies.json"
    original_payload = {
        "version": 2,
        "seed": 555666777,
        "saved_at": "2026-12-01T00:00:00Z",
        "cookies": [{"name": "web_session", "value": "old_sess"}],
    }
    cookies_file.write_text(json.dumps(original_payload), encoding="utf-8")

    store = CookieStore(cookies_file)
    new_cookies = parse_cookies_input("a1=new_a1; web_session=new_sess")
    seed_used, had_prev = store.write_atomic(new_cookies)

    assert seed_used == 555666777
    assert had_prev is True
    written = json.loads(cookies_file.read_text(encoding="utf-8"))
    assert written["version"] == 2
    assert written["seed"] == 555666777
    assert any(c["value"] == "new_sess" for c in written["cookies"])

    # Rollback restores original exact file
    store.restore_backup(had_prev)
    restored = json.loads(cookies_file.read_text(encoding="utf-8"))
    assert restored["cookies"][0]["value"] == "old_sess"
    assert restored["seed"] == 555666777

    # Repeated rapid writes strictly advance mtime so xiaohongshu-mcp always triggers reload
    before_ns = cookies_file.stat().st_mtime_ns
    store.write_atomic(new_cookies)
    after_ns = cookies_file.stat().st_mtime_ns
    assert after_ns > before_ns


def test_parse_and_resolve_note_url() -> None:
    share_text = (
        "超好看的穿搭 https://www.xiaohongshu.com/explore/6a6f27ff0000000035017008"
        "?xsec_token=AB123_tok&xsec_source=pc_search 复制打开小红书"
    )
    parsed = parse_note_url(share_text)
    assert parsed.note_id == "6a6f27ff0000000035017008"
    assert parsed.xsec_token == "AB123_tok"

    # Missing xsec_token must fail clearly in resolve_note_url
    with pytest.raises(ValueError, match="xsec_token"):
        asyncio.run(resolve_note_url("https://www.xiaohongshu.com/explore/6a6f27ff0000000035017008"))
