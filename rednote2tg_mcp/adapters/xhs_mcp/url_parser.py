from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

import aiohttp

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'\]）】]+", re.IGNORECASE)
_NOTE_PATH_PATTERNS = (
    re.compile(r"/explore/([0-9a-fA-F]{16,32})"),
    re.compile(r"/discovery/item/([0-9a-fA-F]{16,32})"),
    re.compile(r"/user/profile/[^/]+/([0-9a-fA-F]{16,32})"),
)
_SHORT_LINK_HOSTS = {"xhslink.com", "www.xhslink.com"}


@dataclass(frozen=True)
class ParsedNoteLink:
    note_id: str
    xsec_token: str
    resolved_url: str


def extract_first_url(text: str) -> str:
    raw = (text or "").strip()
    m = _URL_IN_TEXT_RE.search(raw)
    if not m:
        raise ValueError("未在消息中找到有效的小红书链接")
    return m.group(0).rstrip(".,;!?，。；！？")


def parse_note_url(url_or_text: str) -> ParsedNoteLink:
    url = extract_first_url(url_or_text)
    parts = urlsplit(url)
    note_id = ""
    for pat in _NOTE_PATH_PATTERNS:
        m = pat.search(parts.path)
        if m:
            note_id = m.group(1)
            break
    if not note_id:
        raise ValueError(f"无法从链接中解析笔记 ID: {url}")
    qs = parse_qs(parts.query)
    xsec_token = (qs.get("xsec_token") or [""])[0].strip()
    return ParsedNoteLink(note_id=note_id, xsec_token=xsec_token, resolved_url=url)


async def resolve_note_url(
    url_or_text: str,
    *,
    timeout_seconds: float = 15.0,
    session: aiohttp.ClientSession | None = None,
) -> ParsedNoteLink:
    """Extract note_id & xsec_token, following xhslink.com short-link redirects if needed."""
    url = extract_first_url(url_or_text)
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()

    if host in _SHORT_LINK_HOSTS:
        own_session = session is None
        client = session or aiohttp.ClientSession()
        try:
            async with client.get(
                url,
                allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=timeout_seconds),
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                    )
                },
            ) as resp:
                url = str(resp.url)
        finally:
            if own_session:
                await client.close()

    parsed = parse_note_url(url)
    if not parsed.xsec_token:
        raise ValueError(
            "链接中缺少 xsec_token（xiaohongshu-mcp 详情接口要求携带 xsec_token，请从小红书 App 分享短链或网页版完整地址栏复制）"
        )
    return parsed
