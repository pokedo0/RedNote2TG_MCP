from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any


class MediaType(str, Enum):
    IMAGE = "image"
    VIDEO = "video"
    LIVE_PHOTO = "live_photo"


class PublishStatus(str, Enum):
    SENT = "sent"
    FAILED = "failed"
    FILTERED = "filtered"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class SearchFilters:
    sort_by: str = "综合"
    note_type: str = "不限"
    publish_time: str = "不限"
    search_scope: str = "不限"
    location: str = "不限"

    def to_mcp_dict(self) -> dict[str, str]:
        mapping = {
            "sort_by": (self.sort_by, "综合"),
            "note_type": (self.note_type, "不限"),
            "publish_time": (self.publish_time, "不限"),
            "search_scope": (self.search_scope, "不限"),
            "location": (self.location, "不限"),
        }
        return {k: v for k, (v, default) in mapping.items() if v and v != default}


@dataclass(frozen=True)
class InteractionStats:
    liked_count: int | None = None
    collected_count: int | None = None
    comment_count: int | None = None
    shared_count: int | None = None

    def is_low_interaction(self) -> bool:
        """Filter out low-signal notes: liked==0 or collected==0 AND at least two of four metrics are 0."""
        vals = (self.liked_count, self.collected_count, self.comment_count, self.shared_count)
        if any(v is None for v in vals):
            return False
        liked, collected, _, _ = vals
        return (liked == 0 or collected == 0) and sum(v == 0 for v in vals) >= 2


@dataclass(frozen=True)
class FeedCandidate:
    note_id: str
    xsec_token: str
    title: str = ""
    note_type: str = "normal"
    author_id: str = ""
    author_name: str = ""
    cover_url: str = ""
    interactions: InteractionStats = field(default_factory=InteractionStats)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class SearchResult:
    keyword: str
    candidates: tuple[FeedCandidate, ...]
    scroll_rounds: int = 0
    pages_loaded: int = 1
    has_more: bool | None = None
    stop_reason: str = ""


@dataclass(frozen=True)
class MediaItem:
    media_type: MediaType
    url: str
    backup_urls: tuple[str, ...] = ()
    width: int | None = None
    height: int | None = None
    size_bytes: int | None = None
    live_video_url: str | None = None  # Extension slot for future upstream Live Photo video stream support


@dataclass(frozen=True)
class Note:
    note_id: str
    xsec_token: str
    title: str
    description: str
    note_type: str
    url: str
    author_id: str = ""
    author_name: str = ""
    ip_location: str = ""
    publish_time_ms: int | None = None
    liked_count: int | None = None
    collected_count: int | None = None
    comment_count: int | None = None
    share_count: int | None = None
    media: tuple[MediaItem, ...] = ()

    @property
    def display_title(self) -> str:
        clean = (self.title or "").strip()
        return clean if clean else "无标题"


@dataclass(frozen=True)
class DownloadedMedia:
    item: MediaItem
    path: Path
    live_video_path: Path | None = None


@dataclass(frozen=True)
class PublishResult:
    status: PublishStatus
    telegram_message_ids: tuple[int, ...] = ()
    error_message: str = ""
    retry_after_seconds: float | None = None


@dataclass(frozen=True)
class ProviderHealth:
    healthy: bool
    service: str = ""
    version: str = ""
    message: str = ""


@dataclass(frozen=True)
class LoginStatus:
    is_logged_in: bool
    username: str = ""
    user_id: str = ""
    message: str = ""


@dataclass(frozen=True)
class QrCodeSession:
    is_logged_in: bool
    timeout: str = ""
    image_bytes: bytes | None = None
    image_mime: str = "image/png"


@dataclass(frozen=True)
class GeneratedQuery:
    rule_name: str
    keyword: str
    publish_time: str


@dataclass
class RunSummary:
    rule_name: str = ""
    keyword: str = ""
    publish_time: str = "不限"
    max_results: int = 0
    returned_count: int = 0
    dedup_skipped: int = 0
    low_interaction_skipped: int = 0
    details_fetched: int = 0
    published: int = 0
    media_published: int = 0
    failed: int = 0
    note_unavailable: int = 0
    risk_halted: bool = False
    risk_reason: str = ""
    quota_skipped: bool = False
    quota_reason: str = ""
    elapsed_seconds: float = 0.0
    telegram_retry_after_count: int = 0

    def format_report(self) -> str:
        lines = [
            f"关键词: [{self.rule_name or '-'}] {self.keyword or '-'} (时间={self.publish_time}, 目标抓取={self.max_results})",
            f"检索: 返回 {self.returned_count} | 去重跳过 {self.dedup_skipped} | 低互动过滤 {self.low_interaction_skipped}",
            f"执行: 抓取详情 {self.details_fetched} | 发布成功 {self.published} (媒体 {self.media_published}) | 失败 {self.failed} | 不可用跳过 {self.note_unavailable}",
            f"耗时: {self.elapsed_seconds:.1f}s | TG 限流重试: {self.telegram_retry_after_count}",
        ]
        if self.quota_skipped:
            lines.append(f"配额保护跳过: {self.quota_reason}")
        if self.risk_halted:
            lines.append(f"风控熔断中止: {self.risk_reason}")
        return "\n".join(lines)
