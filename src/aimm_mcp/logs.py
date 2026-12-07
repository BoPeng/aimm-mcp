"""The log of aimm-mcp: where it goes in stdio mode, and the recent records ``get_logs`` reads.

In stdio mode stdout carries the protocol, so the log goes to stderr and to the log file
(``stdio_logging``). In HTTP mode, ``LogBuffer`` keeps the recent records for ``get_logs``;
in the web UI, its ``LogBroadcastHandler`` does (anything with the same ``snapshot``).
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Deque, Dict, List, Protocol

__all__ = ["LogBuffer", "LogSource", "clean", "stdio_logging"]

# a safety net against keys printed in a log message, as the web UI's log has
_SECRET_PATTERNS = [
    (re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), "sk-***REDACTED***"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{16,}"), "Bearer ***REDACTED***"),
    (
        re.compile(r"(?i)(api[_-]?key|token|secret)\s*[:=]\s*['\"]?[A-Za-z0-9._\-]{12,}['\"]?"),
        r"\1=***REDACTED***",
    ),
]
# Rich markup such as "[bold red]x[/bold red]", and ANSI escapes
_RICH_MARKUP = re.compile(r"\[/?[^\[\]]{1,40}\]")
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
LOG_NAME = "ai-marketplace-monitor.log"


def clean(text: str) -> str:
    """Text without markup and escapes, and with obvious secrets masked."""
    text = _RICH_MARKUP.sub("", _ANSI_ESCAPE.sub("", text))
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class LogSource(Protocol):
    """What ``get_logs`` reads: the recent records, oldest first."""

    def snapshot(
        self: "LogSource",
        limit: int | None = None,
        min_level: int = 0,
        tenant: str | None = None,
    ) -> List[Dict[str, Any]]: ...


def _tenant_of(logger_name: str) -> str | None:
    """The tenant a record is about: tenants log to ``aimm.<tenant>``."""
    parts = logger_name.split(".")
    return parts[1] if len(parts) > 1 and parts[0] == "aimm" else None


class LogBuffer(logging.Handler):
    """Keeps the last ``capacity`` records, as plain dicts (like the web UI's log)."""

    def __init__(self: "LogBuffer", capacity: int = 2000) -> None:
        super().__init__()
        self.capacity = capacity
        self._buffer: Deque[Dict[str, Any]] = deque(maxlen=capacity)
        self._lock = threading.Lock()

    def snapshot(
        self: "LogBuffer",
        limit: int | None = None,
        min_level: int = 0,
        tenant: str | None = None,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            found = [
                r
                for r in self._buffer
                if r["levelno"] >= min_level and (tenant is None or r["tenant"] in (None, tenant))
            ]
        return found[-limit:] if limit is not None and limit >= 0 else found

    def emit(self: "LogBuffer", record: logging.LogRecord) -> None:
        try:
            try:
                message = record.getMessage()
            except Exception:
                message = str(record.msg)
            payload: Dict[str, Any] = {
                "time": record.created,
                "iso_time": time.strftime("%H:%M:%S", time.localtime(record.created)),
                "level": record.levelname,
                "levelno": record.levelno,
                "logger": record.name,
                "tenant": _tenant_of(record.name),
                "message": clean(message),
            }
            if record.exc_info:
                payload["exc_text"] = clean(logging.Formatter().formatException(record.exc_info))
        except Exception:
            self.handleError(record)
            return
        with self._lock:
            self._buffer.append(payload)


def stdio_logging(level: int, log_dir: Path | None) -> logging.Logger:
    """The log of stdio mode: to stderr, and to the log file in ``log_dir`` (never stdout)."""
    from rich.console import Console
    from rich.logging import RichHandler

    handlers: List[logging.Handler] = [
        RichHandler(console=Console(stderr=True), markup=True, show_path=False, level=level)
    ]
    if log_dir is not None and log_dir.is_dir():
        handlers.append(
            RotatingFileHandler(
                log_dir / LOG_NAME, encoding="utf-8", maxBytes=1024 * 1024, backupCount=5
            )
        )
    logging.basicConfig(level="DEBUG", format="%(message)s", handlers=handlers, force=True)
    for name in ("asyncio", "httpcore", "httpx", "httpx2", "urllib3", "mcp", "sse_starlette"):
        logging.getLogger(name).setLevel(logging.WARNING)
    return logging.getLogger("aimm")
