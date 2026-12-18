import os
import sys
import json
import logging
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from typing import Dict, Optional

request_id_var: ContextVar[str] = ContextVar("request_id", default="")
username_var: ContextVar[str] = ContextVar("username", default="")
session_id_var: ContextVar[str] = ContextVar("session_id", default="")


def set_log_context(
    *,
    request_id: Optional[str] = None,
    username: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Dict[str, Token]:
    """Sets correlation context variables for logging and returns reset tokens."""
    tokens: Dict[str, Token] = {}
    if request_id is not None:
        tokens["request_id"] = request_id_var.set(request_id)
    if username is not None:
        tokens["username"] = username_var.set(username)
    if session_id is not None:
        tokens["session_id"] = session_id_var.set(session_id)
    return tokens


def reset_log_context(tokens: Dict[str, Token]) -> None:
    """Resets correlation context variables using tokens from set_log_context."""
    if "request_id" in tokens:
        request_id_var.reset(tokens["request_id"])
    if "username" in tokens:
        username_var.reset(tokens["username"])
    if "session_id" in tokens:
        session_id_var.reset(tokens["session_id"])


def get_request_id() -> str:
    """Returns the current request_id from contextvars (empty string if unset)."""
    return request_id_var.get()


class ContextFilter(logging.Filter):
    """Injects request/user/session correlation fields into every LogRecord."""

    def filter(self, record: logging.LogRecord) -> bool:
        req_id = request_id_var.get()
        user = username_var.get()
        sess = session_id_var.get()

        record.request_id = req_id
        record.username = user
        record.session_id = sess

        parts = []
        if req_id:
            parts.append(f"req={req_id}")
        if user:
            parts.append(f"user={user}")
        if sess:
            parts.append(f"sess={sess}")

        record.context_prefix = f"[{' '.join(parts)}] " if parts else ""
        return True


class ContextTextFormatter(logging.Formatter):
    """Text formatter that safely defaults context_prefix when records bypass ContextFilter."""

    def format(self, record: logging.LogRecord) -> str:
        if not hasattr(record, "context_prefix"):
            record.context_prefix = ""
        return super().format(record)


class JsonFormatter(logging.Formatter):
    """
    JSON log formatter for structured logging environments (e.g., Loki, ELK, CloudWatch).
    """

    def format(self, record: logging.LogRecord) -> str:
        log_data = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "file": record.filename,
            "line": record.lineno,
            "message": record.getMessage(),
        }
        req_id = getattr(record, "request_id", "") or request_id_var.get()
        user = getattr(record, "username", "") or username_var.get()
        sess = getattr(record, "session_id", "") or session_id_var.get()
        if req_id:
            log_data["request_id"] = req_id
        if user:
            log_data["username"] = user
        if sess:
            log_data["session_id"] = sess
        if record.exc_info:
            log_data["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_data, ensure_ascii=False)


def _attach_context_filter(handler: logging.Handler, context_filter: ContextFilter) -> None:
    """Attaches a single ContextFilter instance to a handler without duplicating existing ones."""
    handler.filters = [f for f in handler.filters if not isinstance(f, ContextFilter)]
    handler.addFilter(context_filter)


def setup_logging():
    """
    Sets up a standardized logging configuration for the entire application.
    Respects LOG_LEVEL (default: INFO), LOG_FORMAT (text or json, default: text),
    and ACCESS_LOG_LEVEL (optional override; defaults to INFO when LOG_LEVEL=DEBUG,
    otherwise WARNING to suppress routine HTTP access-log noise).
    """
    log_level_name = os.getenv("LOG_LEVEL", "INFO").upper()
    log_level = getattr(logging, log_level_name, logging.INFO)
    log_format = os.getenv("LOG_FORMAT", "text").lower()

    access_log_override = os.getenv("ACCESS_LOG_LEVEL", "").strip().upper()
    if access_log_override and hasattr(logging, access_log_override):
        access_log_level = getattr(logging, access_log_override)
    else:
        access_log_level = logging.INFO if log_level <= logging.DEBUG else logging.WARNING

    root_logger = logging.getLogger()
    root_logger.setLevel(log_level)

    # Remove existing handlers to prevent duplicate output
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)

    context_filter = ContextFilter()
    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(log_level)
    _attach_context_filter(handler, context_filter)

    if log_format == "json":
        formatter: logging.Formatter = JsonFormatter()
    else:
        formatter = ContextTextFormatter(
            fmt="%(asctime)s [%(levelname)-7s] %(name)s (%(filename)s:%(lineno)d) - %(context_prefix)s%(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

    handler.setFormatter(formatter)
    root_logger.addHandler(handler)

    # Apply formatter, context filter, and level to uvicorn loggers if they exist
    for uvicorn_logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        u_logger = logging.getLogger(uvicorn_logger_name)
        target_level = access_log_level if uvicorn_logger_name == "uvicorn.access" else log_level
        u_logger.setLevel(target_level)
        for u_handler in u_logger.handlers:
            u_handler.setFormatter(formatter)
            _attach_context_filter(u_handler, context_filter)
