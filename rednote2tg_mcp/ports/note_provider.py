from __future__ import annotations

from typing import Protocol, runtime_checkable

from rednote2tg_mcp.models import (
    LoginStatus,
    Note,
    ProviderHealth,
    QrCodeSession,
    SearchFilters,
    SearchResult,
)


@runtime_checkable
class NoteProvider(Protocol):
    """Abstract provider boundary decoupling core business logic from xiaohongshu-mcp."""

    async def check_health(self) -> ProviderHealth:
        """Check whether the upstream provider process is reachable and healthy."""
        ...

    async def check_login_status(self) -> LoginStatus:
        """Check current login state via the provider's persistent session."""
        ...

    async def get_login_qrcode(self) -> QrCodeSession:
        """Request a login QR code session for mobile scanning."""
        ...

    async def delete_cookies(self) -> None:
        """Reset/delete cookies on the provider side."""
        ...

    async def search_notes(
        self,
        keyword: str,
        *,
        max_results: int = 40,
        filters: SearchFilters | None = None,
    ) -> SearchResult:
        """Search notes by keyword and optional filters."""
        ...

    async def get_note_detail(
        self,
        note_id: str,
        xsec_token: str,
    ) -> Note:
        """Fetch full note detail (text, images, video stream)."""
        ...

    async def close(self) -> None:
        """Release underlying HTTP/network resources."""
        ...
