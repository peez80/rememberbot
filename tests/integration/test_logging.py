import io
import json
import logging
import os
import re
import asyncio
import pytest
from unittest.mock import patch, MagicMock, AsyncMock
from fastapi.testclient import TestClient

from app.logging_config import setup_logging, JsonFormatter
from app.main import app, fire_and_forget, get_current_user
from app.storage import (
    get_sessions, get_session_history, save_session_message,
    update_session_title, delete_session, get_session_settings,
    update_session_settings, DATA_DIR
)
from app.agy_client import agy_client


def test_setup_logging_text_format(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    monkeypatch.setenv("LOG_FORMAT", "text")

    setup_logging()

    root_logger = logging.getLogger()
    assert root_logger.level == logging.INFO
    assert len(root_logger.handlers) >= 1

    handler = root_logger.handlers[0]
    formatter = handler.formatter
    assert formatter is not None

    record = logging.LogRecord(
        name="test_logger",
        level=logging.INFO,
        pathname="/app/app/main.py",
        lineno=42,
        msg="Test message",
        args=(),
        exc_info=None
    )
    formatted = formatter.format(record)
    
    # Pattern: YYYY-MM-DD HH:MM:SS [INFO   ] test_logger (main.py:42) - Test message
    pattern = r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[INFO\s*\] test_logger \(main\.py:42\) - Test message$"
    assert re.match(pattern, formatted), f"Formatted string '{formatted}' did not match pattern '{pattern}'"


def test_setup_logging_json_format(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("LOG_FORMAT", "json")

    setup_logging()

    root_logger = logging.getLogger()
    assert root_logger.level == logging.DEBUG
    assert len(root_logger.handlers) >= 1

    handler = root_logger.handlers[0]
    formatter = handler.formatter
    assert isinstance(formatter, JsonFormatter)

    record = logging.LogRecord(
        name="test_json_logger",
        level=logging.DEBUG,
        pathname="/app/app/agy_client.py",
        lineno=105,
        msg="Agy process started",
        args=(),
        exc_info=None
    )
    formatted = formatter.format(record)
    
    data = json.loads(formatted)
    assert data["level"] == "DEBUG"
    assert data["logger"] == "test_json_logger"
    assert data["file"] == "agy_client.py"
    assert data["line"] == 105
    assert data["message"] == "Agy process started"
    assert "timestamp" in data


def test_setup_logging_log_level(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    monkeypatch.setenv("LOG_FORMAT", "text")

    setup_logging()

    root_logger = logging.getLogger()
    assert root_logger.level == logging.WARNING


# --- Phase 1 (Red): Error & Observability Tests ---

def test_global_exception_handler_logging(caplog):
    """Verify that unhandled exceptions produce HTTP 500 and a logger.error entry with traceback."""
    test_app_client = TestClient(app, raise_server_exceptions=False)
    
    # Add a temporary test endpoint that raises an unexpected exception
    @app.get("/api/test-crash")
    async def crash_endpoint():
        raise RuntimeError("Simulated unhandled server crash")
        
    with caplog.at_level(logging.ERROR):
        response = test_app_client.get("/api/test-crash")
        assert response.status_code == 500
        assert any(
            ("Unhandled exception on GET /api/test-crash" in record.message or "Simulated unhandled server crash" in record.message)
            for record in caplog.records if record.levelno >= logging.ERROR
        )


def test_validation_error_logging(caplog):
    """Verify that Pydantic request validation errors produce HTTP 422 and a logger.warning entry."""
    app.dependency_overrides[get_current_user] = lambda: "testuser"
    try:
        test_app_client = TestClient(app)
        with patch("app.main.check_session_exists", return_value=True):
            with caplog.at_level(logging.WARNING):
                # Send an invalid payload where include_gps is a string that cannot be cast or wrong schema
                response = test_app_client.put(
                    "/api/sessions/sess-123/settings",
                    json={"prompt": 12345, "include_gps": "invalid_boolean_type"}
                )
                assert response.status_code == 422
                assert any(
                    "Validation error on PUT /api/sessions/sess-123/settings" in record.message
                    for record in caplog.records if record.levelno >= logging.WARNING
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_http_exception_handler_logging(caplog):
    """Verify that 4xx HTTP exceptions are logged at WARNING level."""
    test_app_client = TestClient(app)
    with caplog.at_level(logging.WARNING):
        response = test_app_client.get("/api/sessions/unknown-id/history")
        assert response.status_code == 401
        assert any(
            ("HTTP 401" in record.message or "Unauthorized" in record.message or "Not authenticated" in record.message)
            for record in caplog.records if record.levelno >= logging.WARNING
        )


@pytest.mark.asyncio
async def test_fire_and_forget_exception_logging(caplog):
    """Verify that unhandled exceptions in background fire_and_forget tasks are caught and logged."""
    async def failing_bg_coro():
        raise ValueError("Background job failed catastrophically")

    with caplog.at_level(logging.ERROR):
        fire_and_forget(failing_bg_coro())
        # Let the event loop run to execute the task and its callback
        await asyncio.sleep(0.05)
        
        assert any(
            ("Unhandled exception in background task" in record.message and "Background job failed catastrophically" in str(record.exc_info))
            for record in caplog.records if record.levelno >= logging.ERROR
        ) or any(
            "Background job failed catastrophically" in record.message
            for record in caplog.records if record.levelno >= logging.ERROR
        )


@pytest.mark.asyncio
async def test_storage_corrupt_session_logging(tmp_path, monkeypatch, caplog):
    """Verify that corrupt session.json files are logged with warnings/errors rather than silently swallowed."""
    monkeypatch.setattr("app.storage.DATA_DIR", str(tmp_path))
    user_sessions_dir = tmp_path / "testuser" / "sessions" / "corrupt_session"
    user_sessions_dir.mkdir(parents=True)
    (user_sessions_dir / "session.json").write_text("{invalid json content!@#", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        sessions = await get_sessions("testuser")
        assert sessions == []
        assert any(
            ("Failed to read session file" in record.message or "corrupt_session" in record.message)
            for record in caplog.records if record.levelno >= logging.WARNING
        )

    with caplog.at_level(logging.ERROR):
        history = await get_session_history("testuser", "corrupt_session")
        assert history == []
        assert any(
            ("Failed to read session history" in record.message or "corrupt_session" in record.message)
            for record in caplog.records if record.levelno >= logging.ERROR
        )


@pytest.mark.asyncio
async def test_storage_write_failure_logging(tmp_path, monkeypatch, caplog):
    """Verify that I/O write failures in storage are logged with ERROR level."""
    monkeypatch.setattr("app.storage.DATA_DIR", str(tmp_path))
    user_sessions_dir = tmp_path / "testuser" / "sessions" / "sess-1"
    user_sessions_dir.mkdir(parents=True)
    (user_sessions_dir / "session.json").write_text('{"title": "Old", "history": []}', encoding="utf-8")
    
    with patch("builtins.open", side_effect=OSError("Read-only file system")):
        with caplog.at_level(logging.ERROR):
            await save_session_message("testuser", "sess-1", {"text": "hello", "is_user": True})
            assert any(
                "Failed to save message" in record.message
                for record in caplog.records if record.levelno >= logging.ERROR
            )

        with caplog.at_level(logging.ERROR):
            await update_session_title("testuser", "sess-1", "New Title")
            assert any(
                ("Failed to update title" in record.message or "Failed to update session title" in record.message)
                for record in caplog.records if record.levelno >= logging.ERROR
            )


@pytest.mark.asyncio
async def test_agy_stream_process_failure_logging(caplog):
    """Verify that when agy stream process exits with non-zero return code, stderr is captured and logged."""
    mock_process = AsyncMock()
    mock_process.stdout.readline = AsyncMock(side_effect=[b"", b""])
    mock_process.stderr.read = AsyncMock(return_value=b"FATAL: out of memory allocating CUDA tensor")
    mock_process.wait = AsyncMock()
    mock_process.returncode = 1

    with patch("asyncio.create_subprocess_exec", return_value=mock_process):
        with caplog.at_level(logging.ERROR):
            events = []
            async for event in agy_client.stream_message([], "hello"):
                events.append(event)
            
            assert any(
                ("FATAL: out of memory allocating CUDA tensor" in record.message and "code 1" in record.message)
                for record in caplog.records if record.levelno >= logging.ERROR
            ) or any(
                "FATAL: out of memory allocating CUDA tensor" in record.message
                for record in caplog.records if record.levelno >= logging.ERROR
            )


@pytest.mark.asyncio
async def test_agy_process_message_unexpected_error_logging(caplog):
    """Verify that unexpected exceptions in agy process_message are logged with exc_info."""
    with patch("asyncio.create_subprocess_exec", side_effect=PermissionError("Permission denied to execute agy")):
        with caplog.at_level(logging.ERROR):
            res = await agy_client.process_message([], "hello")
            assert ("fehler" in res.get("reply", "").lower() or "permission" in res.get("reply", "").lower() or "entschuldigung" in res.get("reply", "").lower())
            assert any(
                ("Permission denied" in record.message or "Unexpected error in process_message" in record.message)
                for record in caplog.records if record.levelno >= logging.ERROR
            )


def test_auth_and_security_logging(caplog, tmp_path, monkeypatch):
    """Verify login failures, path traversal attempts, and unauthorized data access are logged with WARNING."""
    monkeypatch.setattr("app.main.DATA_DIR", str(tmp_path))
    monkeypatch.setattr("app.storage.DATA_DIR", str(tmp_path))
    test_app_client = TestClient(app)

    # 1. Failed login
    with caplog.at_level(logging.WARNING):
        response = test_app_client.post("/api/auth/login", data={"username": "alice", "password": "wrong_password"})
        assert response.status_code == 401
        assert any(
            ("Failed login attempt for user 'alice'" in record.message or "Invalid credentials" in record.message)
            for record in caplog.records if record.levelno >= logging.WARNING
        )

    # 2. Path traversal attempt on data download
    app.dependency_overrides[get_current_user] = lambda: "alice"
    try:
        with caplog.at_level(logging.WARNING):
            # Using encoded slashes so client doesn't normalize path before sending
            response = test_app_client.get("/app/data/alice/sess1/data/subdir%2F..%2F..%2F..%2Fetc%2Fpasswd")
            assert response.status_code in (400, 404)
            assert any(
                ("path traversal" in record.message.lower() or "invalid path" in record.message.lower() or "400" in record.message or "404" in record.message)
                for record in caplog.records if record.levelno >= logging.WARNING
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_agy_stream_logging_start_and_finish(caplog):
    """Verify that stream_message logs INFO messages when agy CLI starts and finishes."""
    mock_process = AsyncMock()
    mock_process.stdout.readline = AsyncMock(side_effect=[
        b'{"event":"step_update","step_update":{"text_delta":"Hi"}}\n',
        b'{"event":"result","result":{"response":"Hi"}}\n',
        b''
    ])
    mock_process.stderr.read = AsyncMock(return_value=b'')
    mock_process.wait = AsyncMock(return_value=0)
    mock_process.returncode = 0
    mock_process.pid = 12345

    with patch("asyncio.create_subprocess_exec", return_value=mock_process):
        with caplog.at_level(logging.INFO):
            chunks = [c async for c in agy_client.stream_message([], "hello")]
            assert len(chunks) == 2

            assert any(
                ("Starte agy CLI (Stream)" in record.message or "agy CLI (Stream) gestartet" in record.message)
                for record in caplog.records if record.levelno == logging.INFO
            )
            assert any(
                ("agy CLI (Stream) beendet in" in record.message and "Exit-Code: 0" in record.message)
                for record in caplog.records if record.levelno == logging.INFO
            )


@pytest.mark.asyncio
async def test_agy_process_message_logging_start_and_finish(caplog, tmp_path):
    """Verify that process_message logs INFO messages when agy CLI starts and finishes."""
    mock_process = AsyncMock()
    mock_process.communicate = AsyncMock(return_value=(b"Response text", b""))
    mock_process.returncode = 0
    mock_process.pid = 23456

    with patch("asyncio.create_subprocess_exec", return_value=mock_process):
        with patch("app.agy_client.os.remove"):
            with caplog.at_level(logging.INFO):
                res = await agy_client.process_message([], "hello", cwd=str(tmp_path))
                assert res["reply"] == "Response text"

                assert any(
                    ("Starte agy CLI" in record.message or "agy CLI gestartet" in record.message)
                    for record in caplog.records if record.levelno == logging.INFO
                )
                assert any(
                    ("agy CLI Ausführung" in record.message and "beendet in" in record.message and "Exit-Code: 0" in record.message)
                    for record in caplog.records if record.levelno == logging.INFO
                )


@pytest.mark.asyncio
async def test_agy_generate_icon_logging_start_and_finish(caplog, tmp_path):
    """Verify that generate_chat_icon logs INFO messages when agy CLI starts and finishes."""
    mock_process = AsyncMock()
    mock_process.communicate = AsyncMock(return_value=(b"<svg><rect/></svg>", b""))
    mock_process.returncode = 0
    mock_process.pid = 34567

    target_file = tmp_path / "test_icon.svg"
    with patch("asyncio.create_subprocess_exec", return_value=mock_process):
        with caplog.at_level(logging.INFO):
            await agy_client.generate_chat_icon("My Test Session", str(target_file))

            assert any(
                ("Starte agy CLI für Icon-Generierung" in record.message or "agy CLI für Icon-Generierung gestartet" in record.message)
                for record in caplog.records if record.levelno == logging.INFO
            )
            assert any(
                ("agy CLI für Icon-Generierung beendet in" in record.message and "Exit-Code: 0" in record.message)
                for record in caplog.records if record.levelno == logging.INFO
            )


@pytest.mark.asyncio
async def test_lifespan_invalid_user_backend_raises_and_logs(caplog, monkeypatch):
    from app.main import lifespan
    monkeypatch.setattr("app.services.user_backends.factory.USER_BACKEND", "completely_invalid_backend")

    with caplog.at_level(logging.ERROR, logger="app.main"):
        with pytest.raises(ValueError):
            async with lifespan(app):
                pass

    assert "Fehler bei Konfiguration des Benutzerbackends" in caplog.text


@pytest.mark.asyncio
async def test_validate_agy_default_configuration_branches(caplog, monkeypatch):
    from app.main import validate_agy_default_configuration

    # 1. Early return if both are empty
    monkeypatch.setattr("app.main.AGY_DEFAULT_MODEL", "")
    monkeypatch.setattr("app.main.AGY_DEFAULT_THINKING_EFFORT", "")
    with caplog.at_level(logging.DEBUG, logger="app.main"):
        await validate_agy_default_configuration()
    assert "Keine abweichenden AGY Defaults" in caplog.text

    # 2. TimeoutError branch
    monkeypatch.setattr("app.main.AGY_DEFAULT_MODEL", "gemini-3.8-flash")
    mock_proc = AsyncMock()
    mock_proc.kill = MagicMock()
    with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
        with patch("asyncio.wait_for", side_effect=asyncio.TimeoutError()):
            with caplog.at_level(logging.WARNING, logger="app.main"):
                await validate_agy_default_configuration()
    assert "Timeout" in caplog.text
    mock_proc.kill.assert_called_once()

    # 3. FileNotFoundError branch
    with patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError("agy")):
        with caplog.at_level(logging.INFO, logger="app.main"):
            await validate_agy_default_configuration()
    assert "agy Executable nicht gefunden" in caplog.text

    # 4. Unexpected Exception branch
    with patch("asyncio.create_subprocess_exec", side_effect=PermissionError("denied")):
        with caplog.at_level(logging.WARNING, logger="app.main"):
            await validate_agy_default_configuration()
    assert "Unerwarteter Fehler bei Startup-Validierung" in caplog.text


def test_favicon_missing_returns_404_and_logs_warning(caplog):
    test_client = TestClient(app)
    with patch("os.path.exists", return_value=False):
        with caplog.at_level(logging.WARNING, logger="app.main"):
            res = test_client.get("/favicon.ico")
    assert res.status_code == 404
    assert "Favicon not found" in caplog.text


def test_serve_index_read_error_returns_500_and_logs_error(caplog):
    test_client = TestClient(app, raise_server_exceptions=False)
    with patch("builtins.open", side_effect=OSError("Read permission denied")):
        with caplog.at_level(logging.ERROR, logger="app.main"):
            res = test_client.get("/")
    assert res.status_code == 500
    assert "Failed to load index.html" in caplog.text


def test_get_static_asset_version_oserror_fallback():
    from app.main import _get_static_asset_version
    with patch("os.path.getmtime", side_effect=OSError("Missing file")):
        v = _get_static_asset_version("/nonexistent/file.js")
    assert v == "1"


def test_http_exception_handler_500_logs_error(caplog):
    test_client = TestClient(app, raise_server_exceptions=False)
    from fastapi import HTTPException

    @app.get("/api/test-http-503")
    async def throw_503():
        raise HTTPException(status_code=503, detail="Service Unavailable in Test")

    with caplog.at_level(logging.ERROR, logger="app.main"):
        res = test_client.get("/api/test-http-503")

    assert res.status_code == 503
    assert "HTTP 503 on GET /api/test-http-503" in caplog.text


def test_request_id_middleware_sets_header_and_sanitizes_input():
    test_client = TestClient(app)

    # 1. Auto-generated 8-char hex ID
    res1 = test_client.get("/api/auth/status")
    req_id1 = res1.headers.get("X-Request-ID", "")
    assert re.match(r"^[0-9a-f]{8}$", req_id1), f"Unexpected X-Request-ID: {req_id1!r}"

    # 2. Valid incoming X-Request-ID echoed back
    res2 = test_client.get("/api/auth/status", headers={"X-Request-ID": "custom-req_123"})
    assert res2.headers.get("X-Request-ID") == "custom-req_123"

    # 3. Malformed/adversarial X-Request-ID ignored and replaced
    res3 = test_client.get("/api/auth/status", headers={"X-Request-ID": "bad id with spaces!"})
    req_id3 = res3.headers.get("X-Request-ID", "")
    assert re.match(r"^[0-9a-f]{8}$", req_id3), f"Expected sanitized fallback ID, got: {req_id3!r}"


def test_http_5xx_exception_handler_logs_traceback(caplog):
    from fastapi import HTTPException
    test_client = TestClient(app, raise_server_exceptions=False)

    @app.get("/api/test-http-502-tb")
    async def throw_502():
        raise HTTPException(status_code=502, detail="Upstream Down")

    with caplog.at_level(logging.ERROR, logger="app.main"):
        res = test_client.get("/api/test-http-502-tb", headers={"X-Request-ID": "tb_req_1"})

    assert res.status_code == 502
    assert res.headers.get("X-Request-ID") == "tb_req_1"
    err_records = [r for r in caplog.records if "HTTP 502 on GET /api/test-http-502-tb" in r.message]
    assert len(err_records) >= 1
    assert err_records[-1].exc_info is not None


def test_auth_and_session_context_populated_in_logs(caplog):
    from app.logging_config import get_request_id, username_var, session_id_var, ContextFilter
    from app.services.auth_service import auth_service

    token = auth_service.create_session("alice")
    test_client = TestClient(app)
    test_client.cookies.set("session_token", token)

    # Attach ContextFilter to caplog handler so records get correlation fields
    ctx_filter = ContextFilter()
    caplog.handler.addFilter(ctx_filter)
    try:
        with caplog.at_level(logging.WARNING, logger="app.routers.sessions"):
            res = test_client.get(
                "/api/sessions/nonexistent_sess_42/status",
                headers={"X-Request-ID": "ctx_req_9"},
            )
        assert res.status_code == 404
        matching = [r for r in caplog.records if "nonexistent_sess_42" in r.message]
        assert len(matching) >= 1
        rec = matching[-1]
        assert getattr(rec, "request_id", "") == "ctx_req_9"
        assert getattr(rec, "username", "") == "alice"
        assert getattr(rec, "session_id", "") == "nonexistent_sess_42"
    finally:
        caplog.handler.removeFilter(ctx_filter)
        auth_service.active_sessions.pop(token, None)

    # Verify context does not leak after request completes
    assert get_request_id() == ""
    assert username_var.get() == ""
    assert session_id_var.get() == ""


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


def test_unhandled_500_preserves_request_id_header_and_log_context(caplog):
    from app.logging_config import ContextFilter
    test_client = TestClient(app, raise_server_exceptions=False)

    @app.get("/api/test-unhandled-500-ctx")
    async def crash_500_ctx():
        raise RuntimeError("Boom unhandled 500")

    ctx_filter = ContextFilter()
    caplog.handler.addFilter(ctx_filter)
    try:
        with caplog.at_level(logging.ERROR, logger="app.main"):
            res = test_client.get(
                "/api/test-unhandled-500-ctx",
                headers={"X-Request-ID": "crash500_id"},
            )
    finally:
        caplog.handler.removeFilter(ctx_filter)

    assert res.status_code == 500
    assert res.headers.get("X-Request-ID") == "crash500_id"
    err_records = [r for r in caplog.records if "Boom unhandled 500" in r.message]
    assert len(err_records) >= 1
    assert getattr(err_records[-1], "request_id", "") == "crash500_id"





