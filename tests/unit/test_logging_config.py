import json
import logging
import re
import pytest

from app.logging_config import (
    setup_logging,
    ContextFilter,
    JsonFormatter,
    set_log_context,
    reset_log_context,
    get_request_id,
)


def test_access_log_suppressed_at_info_and_enabled_at_debug(monkeypatch):
    monkeypatch.delenv("ACCESS_LOG_LEVEL", raising=False)
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    setup_logging()
    assert logging.getLogger("uvicorn.access").level == logging.WARNING

    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    setup_logging()
    assert logging.getLogger("uvicorn.access").level == logging.INFO


def test_access_log_level_env_override(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    monkeypatch.setenv("ACCESS_LOG_LEVEL", "INFO")
    setup_logging()
    assert logging.getLogger("uvicorn.access").level == logging.INFO

    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("ACCESS_LOG_LEVEL", "ERROR")
    setup_logging()
    assert logging.getLogger("uvicorn.access").level == logging.ERROR


def test_context_filter_text_and_json_formatting(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    monkeypatch.setenv("LOG_FORMAT", "text")
    setup_logging()
    handler = logging.getLogger().handlers[0]

    # Without context: exact legacy format (no empty brackets)
    rec_plain = logging.LogRecord(
        "app.test", logging.INFO, "/app/app/main.py", 10, "Plain msg", (), None
    )
    for f in handler.filters:
        f.filter(rec_plain)
    plain_out = handler.formatter.format(rec_plain)
    assert re.match(
        r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[INFO\s*\] app\.test \(main\.py:10\) - Plain msg$",
        plain_out,
    )

    # With context: compact [req=... user=... sess=...] prefix
    tokens = set_log_context(request_id="a1b2c3d4", username="alice", session_id="sess_1")
    try:
        assert get_request_id() == "a1b2c3d4"
        rec_ctx = logging.LogRecord(
            "app.test", logging.INFO, "/app/app/main.py", 10, "Ctx msg", (), None
        )
        for f in handler.filters:
            f.filter(rec_ctx)
        ctx_out = handler.formatter.format(rec_ctx)
        assert "[req=a1b2c3d4 user=alice sess=sess_1] Ctx msg" in ctx_out

        # JSON format includes structured fields
        json_out = json.loads(JsonFormatter().format(rec_ctx))
        assert json_out["request_id"] == "a1b2c3d4"
        assert json_out["username"] == "alice"
        assert json_out["session_id"] == "sess_1"
    finally:
        reset_log_context(tokens)

    assert get_request_id() == ""


def test_context_filter_partial_context_omits_empty_fields():
    tokens = set_log_context(request_id="req12345")
    try:
        rec = logging.LogRecord(
            "app.test", logging.INFO, "/app/app/main.py", 12, "Partial", (), None
        )
        flt = ContextFilter()
        assert flt.filter(rec) is True
        assert rec.context_prefix == "[req=req12345] "
        json_out = json.loads(JsonFormatter().format(rec))
        assert json_out["request_id"] == "req12345"
        assert "username" not in json_out
        assert "session_id" not in json_out
    finally:
        reset_log_context(tokens)
