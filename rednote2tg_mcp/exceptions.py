from __future__ import annotations

from enum import Enum


class RiskLevel(str, Enum):
    """Four-tier error classification tailored for browser-based MCP providers."""

    L1_CRITICAL = "L1_CRITICAL"      # Captcha / verification / login lost -> immediate halt
    L2_RATE_LIMIT = "L2_RATE_LIMIT"  # Rate limited (429/461/471/300012+) -> halt + cooldown
    L3_SKIP_NOTE = "L3_SKIP_NOTE"    # Single note unavailable / deleted / private -> skip note only
    L4_TRANSIENT = "L4_TRANSIENT"    # Timeout / network / 5xx -> count toward consecutive threshold


class ProviderError(Exception):
    """Base exception raised by NoteProvider implementations."""

    risk_level: RiskLevel = RiskLevel.L4_TRANSIENT

    def __init__(
        self,
        message: str,
        *,
        code: str = "",
        http_status: int | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.retryable = retryable


class RiskVerificationError(ProviderError):
    """L1: Security verification / captcha page triggered."""

    risk_level = RiskLevel.L1_CRITICAL


class LoginRequiredError(ProviderError):
    """L1: Account session expired or cookies invalid."""

    risk_level = RiskLevel.L1_CRITICAL


class RateLimitedError(ProviderError):
    """L2: Platform rate limiting triggered."""

    risk_level = RiskLevel.L2_RATE_LIMIT


class NoteUnavailableError(ProviderError):
    """L3: Target note deleted, private, or cannot be loaded individually."""

    risk_level = RiskLevel.L3_SKIP_NOTE


class ProviderTransientError(ProviderError):
    """L4: Network error, timeout, or transient server error."""

    risk_level = RiskLevel.L4_TRANSIENT


class RiskQuotaExceededError(Exception):
    """Raised before calling provider when local sliding-window or daily quota is full."""

    def __init__(self, message: str, *, wait_seconds: float = 0.0, reason: str = "") -> None:
        super().__init__(message)
        self.wait_seconds = wait_seconds
        self.reason = reason


class CircuitBreakerOpenError(Exception):
    """Raised when the risk circuit breaker is open and blocks outbound provider calls."""

    def __init__(self, message: str, *, reason: str = "", until_ts: float | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.until_ts = until_ts
