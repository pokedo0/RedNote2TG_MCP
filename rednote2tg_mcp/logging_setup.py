from __future__ import annotations

import gzip
import logging
import shutil
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from rednote2tg_mcp.config import LoggingConfig


class _CompressingRotatingFileHandler(RotatingFileHandler):
    def __init__(
        self,
        filename: str | Path,
        *,
        max_bytes: int,
        backup_count: int,
        retention_days: int,
        compress: bool,
    ) -> None:
        self._retention_days = retention_days
        self._compress = compress
        super().__init__(
            str(filename),
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        if compress:
            self.namer = lambda name: f"{name}.gz"
            self.rotator = self._gzip_rotator

    def _gzip_rotator(self, source: str, dest: str) -> None:
        with open(source, "rb") as f_in, gzip.open(dest, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
        Path(source).unlink(missing_ok=True)
        self._prune_expired()

    def doRollover(self) -> None:
        super().doRollover()
        self._prune_expired()

    def _prune_expired(self) -> None:
        base = Path(self.baseFilename)
        cutoff = time.time() - self._retention_days * 86400
        pattern = f"{base.name}.*"
        for candidate in base.parent.glob(pattern):
            try:
                if candidate.stat().st_mtime < cutoff:
                    candidate.unlink(missing_ok=True)
            except OSError:
                continue


def configure_logging(cfg: LoggingConfig) -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    level = getattr(logging, cfg.level.upper(), logging.INFO)
    root.setLevel(level)
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    if cfg.console_enabled:
        console = logging.StreamHandler()
        console.setLevel(level)
        console.setFormatter(formatter)
        root.addHandler(console)

    if cfg.file_enabled:
        log_path = Path(cfg.file_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = _CompressingRotatingFileHandler(
            log_path,
            max_bytes=cfg.max_bytes,
            backup_count=cfg.max_files,
            retention_days=cfg.retention_days,
            compress=cfg.compress_rotated,
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)

    # Keep noisy third-party loggers reasonable unless DEBUG is explicitly requested
    if level > logging.DEBUG:
        logging.getLogger("aiohttp").setLevel(logging.WARNING)
        logging.getLogger("apscheduler").setLevel(logging.INFO)
