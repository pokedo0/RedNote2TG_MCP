from __future__ import annotations

import json
import os
import secrets
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class CookieValidationError(ValueError):
    """Raised when user-supplied cookie text/JSON is malformed or missing required auth keys."""


_SAME_SITE_MAP = {
    "strict": "Strict",
    "lax": "Lax",
    "none": "None",
    "no_restriction": "None",
    "unspecified": "",
}

_REQUIRED_COOKIE_NAMES = ("web_session",)


def _normalize_same_site(raw: Any) -> str:
    if not raw:
        return ""
    return _SAME_SITE_MAP.get(str(raw).strip().lower(), "")


def _normalize_cookie_item(raw: dict[str, Any]) -> dict[str, Any]:
    name = str(raw.get("name") or "").strip()
    value = str(raw.get("value") or "").strip()
    if not name:
        raise CookieValidationError("Cookie JSON 中存在缺少 name 的条目")

    domain = str(raw.get("domain") or ".xiaohongshu.com").strip() or ".xiaohongshu.com"
    path = str(raw.get("path") or "/").strip() or "/"

    expires_raw = raw.get("expires", raw.get("expirationDate", -1))
    session_flag = bool(raw.get("session", False))
    try:
        expires = float(expires_raw) if expires_raw is not None else -1.0
    except (TypeError, ValueError):
        expires = -1.0
    if expires <= 0:
        expires = -1.0
        session_flag = True

    entry: dict[str, Any] = {
        "name": name,
        "value": value,
        "domain": domain,
        "path": path,
        "expires": expires,
        "size": len(name.encode("utf-8")) + len(value.encode("utf-8")),
        "httpOnly": bool(raw.get("httpOnly", False)),
        "secure": bool(raw.get("secure", True)),
        "session": session_flag,
        "priority": str(raw.get("priority") or "Medium"),
        "sameParty": bool(raw.get("sameParty", False)),
        "sourceScheme": str(raw.get("sourceScheme") or "Secure"),
        "sourcePort": int(raw.get("sourcePort") or 443),
    }
    same_site = _normalize_same_site(raw.get("sameSite"))
    if same_site:
        entry["sameSite"] = same_site
    return entry


def parse_cookies_input(raw_input: str) -> list[dict[str, Any]]:
    """Parse either Cookie-Editor JSON array, v2 cookies.json wrapper, or raw Cookie header string."""
    text = (raw_input or "").strip()
    if not text:
        raise CookieValidationError("Cookie 内容不能为空")

    # Strip optional markdown code fences when pasted via Telegram
    if text.startswith("```") and text.endswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3:
            text = "\n".join(lines[1:-1]).strip()

    cookies: list[dict[str, Any]] = []
    if text.startswith("[") or text.startswith("{"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise CookieValidationError(f"JSON 格式无效: {exc.msg}") from exc
        if isinstance(parsed, dict) and isinstance(parsed.get("cookies"), list):
            raw_list = parsed["cookies"]
        elif isinstance(parsed, list):
            raw_list = parsed
        else:
            raise CookieValidationError("JSON 必须是 Cookie 数组，或包含 cookies 字段的对象")
        for item in raw_list:
            if not isinstance(item, dict):
                raise CookieValidationError("Cookie JSON 数组元素必须为对象")
            cookies.append(_normalize_cookie_item(item))
    else:
        # Raw Cookie header string: "Cookie: a1=xxx; web_session=yyy" or "a1=xxx; web_session=yyy"
        if text.lower().startswith("cookie:"):
            text = text[len("cookie:"):].strip()
        if (text.startswith('"') and text.endswith('"')) or (
            text.startswith("'") and text.endswith("'")
        ):
            text = text[1:-1].strip()
        # Flatten accidental line breaks from copy-paste
        normalized = text.replace("\r", "").replace("\n", "; ")
        seen: dict[str, dict[str, Any]] = {}
        for part in normalized.split(";"):
            part = part.strip()
            if not part:
                continue
            if "=" not in part:
                continue
            name, value = part.split("=", 1)
            name = name.strip()
            value = value.strip()
            if not name:
                continue
            seen[name] = _normalize_cookie_item(
                {
                    "name": name,
                    "value": value,
                    "domain": ".xiaohongshu.com",
                    "path": "/",
                    "httpOnly": name in ("web_session", "id_token", "acw_tc"),
                    "secure": True,
                }
            )
        cookies = list(seen.values())

    if not cookies:
        raise CookieValidationError("未解析出有效的 Cookie 键值对，请检查格式")

    names = {c["name"] for c in cookies if c.get("value")}
    missing = [req for req in _REQUIRED_COOKIE_NAMES if req not in names]
    if missing:
        raise CookieValidationError(
            f"缺少登录必需的关键字段: {', '.join(missing)}（请确保已登录网页版小红书再复制完整 Cookie）"
        )
    return cookies


class CookieStore:
    """Atomic reader/writer for xiaohongshu-mcp cookies.json v2 format, preserving fingerprint seed."""

    def __init__(self, cookies_path: str | Path, *, fallback_seed: int | None = None) -> None:
        self.path = Path(cookies_path)
        self.fallback_seed = fallback_seed

    @property
    def backup_path(self) -> Path:
        return self.path.with_name(f"{self.path.name}.bak")

    def read_existing_seed(self) -> int | None:
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if isinstance(data, dict):
            seed = data.get("seed")
            if isinstance(seed, int) and seed > 0:
                return seed
        return None

    def _resolve_seed(self) -> int:
        existing = self.read_existing_seed()
        if existing is not None:
            return existing
        if self.fallback_seed is not None and self.fallback_seed > 0:
            return self.fallback_seed
        return secrets.randbelow(2**31 - 1) + 1

    def write_atomic(self, cookies: list[dict[str, Any]]) -> tuple[int, bool]:
        """Backup existing file (if any) and atomically write v2 cookies.json.

        Returns (seed_used, had_previous_file).
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        seed = self._resolve_seed()
        had_previous = self.path.exists()
        prev_mtime_ns = self.path.stat().st_mtime_ns if had_previous else None
        if had_previous:
            shutil.copy2(self.path, self.backup_path)

        payload = {
            "version": 2,
            "seed": seed,
            "saved_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "cookies": cookies,
        }
        encoded = json.dumps(payload, ensure_ascii=False, indent=2)

        fd, tmp_name = tempfile.mkstemp(
            prefix=".cookies.", suffix=".tmp", dir=str(self.path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write(encoded)
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(tmp_name, self.path)
            # Ensure mtime strictly changes so xiaohongshu-mcp always detects hot reload
            if prev_mtime_ns is not None:
                cur_stat = self.path.stat()
                if cur_stat.st_mtime_ns <= prev_mtime_ns:
                    bumped = (prev_mtime_ns / 1_000_000_000) + 1.0
                    os.utime(self.path, (bumped, bumped))
        except Exception:
            Path(tmp_name).unlink(missing_ok=True)
            raise

        return seed, had_previous

    def restore_backup(self, had_previous: bool) -> None:
        if had_previous and self.backup_path.exists():
            os.replace(self.backup_path, self.path)
        elif not had_previous:
            self.path.unlink(missing_ok=True)

    def clear_backup(self) -> None:
        self.backup_path.unlink(missing_ok=True)
