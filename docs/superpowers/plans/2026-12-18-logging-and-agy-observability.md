# Logging, Request Correlation & `agy` Observability Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate HTTP access-log noise at `INFO`, add end-to-end `request_id`/`username`/`session_id` log correlation, make every `agy` CLI call and stream failure cleanly observable in `docker logs`, and replace silent empty reply bubbles with a clear SSE error event referencing `req=<id>`.

**Architecture:** Extend `app/logging_config.py` with `contextvars`-backed log correlation, a `ContextFilter`, and `LOG_LEVEL`-coupled `uvicorn.access` gating (overridable via `ACCESS_LOG_LEVEL`). Wire request/user/session context in `app/main.py`, `app/services/auth_service.py`, and routers/services. Harden `AGYService` to drain `stderr` concurrently, log structured start/end/anomaly diagnostics, and emit `{"type": "error"}` on failures or empty streams, which `ChatService.stream_chat_generator` translates into a safe SSE `event: error` without persisting empty assistant messages.

**Tech Stack:** Python 3.11, FastAPI, Uvicorn, standard-library `logging` & `contextvars`, `pytest` (executed strictly inside Docker via `docker compose run --rm web pytest ...`).

**Spec:** [docs/superpowers/specs/2026-12-18-logging-and-agy-observability-design.md](file:///apps/docs/superpowers/specs/2026-12-18-logging-and-agy-observability-design.md)

## Global Constraints

- Standard-library `logging` and `contextvars` only — **no** new third-party dependencies.
- Never log plaintext passwords, session tokens, API keys, OAuth secrets, or raw user prompt text.
- Never leak raw stack traces or raw `stderr` into browser error messages (only short user-facing text + `req=<id>` reference).
- Preserve existing text log format verbatim when no request context is set (`YYYY-MM-DD HH:MM:SS [LEVEL  ] logger (file:line) - message`).
- Keep `LOG_LEVEL` (default `INFO`) and `LOG_FORMAT` (`text` | `json`, default `text`) backwards compatible.
- All test commands run inside Docker via `docker compose run --rm web pytest ...` following strict TDD (Phase 1: Red -> Phase 2: Green -> Phase 3: Refactor).
- Preserve all RememberBot core invariants: thinking box (`<details class="ai-reasoning">`), chat streaming & abort, session history integrity across switches/reloads.

## Review Focus

1. **Malformed or adversarial `X-Request-ID` header** (e.g., newlines/log-injection, overly long strings, spaces) -> middleware ignores it and generates a fresh 8-char hex `request_id` instead of injecting untrusted text into logs (tested in Task 2).
2. **`agy` exits with `returncode == 0` and writes warnings/errors to `stderr` while returning an empty `stdout`** -> `stderr` is drained concurrently and logged, empty reply is detected, and stream emits `{"type": "error"}` instead of `{"type": "done", "reply": ""}` (tested in Task 3).
3. **Partial `delta` chunks streamed before `agy` fails (`returncode != 0` or JSON `error` event)** -> stream still emits `{"type": "error"}`, logs full diagnostics, and `ChatService` sends SSE `event: error` without saving a broken/empty assistant turn (tested in Tasks 3 & 4).
4. **Background task (`background_stream_consumer` / `fire_and_forget`) logging after HTTP handler starts** -> inherits `request_id`, `username`, and `session_id` via `contextvars` copy so `docker logs` correlates background errors to the originating request (tested in Task 4).
5. **Pre-existing `AsyncMock` tests that mock `process.stderr.read = AsyncMock(return_value=b"...")` without `readline`** -> concurrent `stderr` draining uses `asyncio.create_task(process.stderr.read())` so it works identically with real `asyncio.StreamReader` pipes and existing unit/integration mocks without infinite loops (verified in Task 3).

---

## File Map

- **Modify:** `app/logging_config.py` — `contextvars` helpers, `ContextFilter`, updated `JsonFormatter` & text formatter, `uvicorn.access` gating via `LOG_LEVEL` / `ACCESS_LOG_LEVEL`.
- **Modify:** `app/main.py` — HTTP correlation middleware (`X-Request-ID`), `exc_info=True` for 5xx in `http_exception_handler`, enriched `validate_agy_default_configuration` startup log.
- **Modify:** `app/services/auth_service.py` — set `username_var` in `AuthService.get_current_user`.
- **Modify:** `app/routers/chat.py`, `app/routers/sessions.py` — set `session_id_var` once `session_id` is validated.
- **Modify:** `app/services/agy_service.py` — sanitized command formatter, structured `INFO` start/end logs, concurrent `stderr` draining, JSON `error`/unknown-event/non-JSON handling, `type: "error"` emission on stream failure or empty reply, `WARNING` on empty non-streaming reply, audit cleanup `except` blocks.
- **Modify:** `app/services/chat_service.py` — set `session_id_var`/`username_var` in `stream_chat_generator`, handle `event_type == "error"` without persisting empty history, safe user-facing error with `req=<id>`, `exc_info=True` + SSE error on preparation failure.
- **Modify:** `app/services/storage_service.py` — remove silent `except (OSError, FileNotFoundError): pass` around `os.replace` in `atomic_write_json` and log cleanup failures at `DEBUG`.
- **Modify:** `docker-compose.yml`, `.env.example`, `docs/spec.md`, `README.md` — default `LOG_LEVEL=INFO`, forward `ACCESS_LOG_LEVEL` & `LOG_FORMAT`, document new logging behavior.
- **Create:** `tests/unit/test_logging_config.py` — unit tests for `contextvars`, `ContextFilter`, text/JSON formatting, and `ACCESS_LOG_LEVEL` / `LOG_LEVEL` gating.
- **Modify:** `tests/unit/test_services_agy.py`, `tests/unit/test_services_chat.py`, `tests/unit/test_services_storage.py`, `tests/integration/test_logging.py` — TDD tests covering all new behaviors and `caplog` assertions.

---

## Mental Walkthrough (Lifecycle Simulation)

1. **Startup (no request context):** `setup_logging()` configures root handler + Uvicorn handlers with `ContextFilter`. Because `request_id_var`/`username_var`/`session_id_var` are `""`, `context_prefix` is `""`, so startup logs match the exact existing format. With `LOG_LEVEL=INFO` and unset `ACCESS_LOG_LEVEL`, `uvicorn.access` is set to `WARNING` (silent for routine 200/304 requests).
2. **Normal SSE chat turn:** Request hits middleware -> generates 8-char hex `req` -> `get_current_user` sets `user` -> `chat_endpoint` validates `session_id` and sets `sess` -> `supervisor.create_task(background_stream_consumer())` inherits `(req, user, sess)` -> `agy_service.stream_message` logs start with flags/model/effort/conv/prompt_len/PID, drains `stderr` concurrently, yields deltas + `done`, logs duration/exit/deltas/reply_len -> response includes `X-Request-ID`.
3. **Failed or empty `agy` stream (the empty-bubble bug):**
   - Case 3a (`returncode != 0`, `stderr` has error): `stderr` task finishes, `agy_service` logs `ERROR` with exit code, sanitized command, and `stderr`, yields `{"type": "error", "error": ...}`. `chat_service` catches `event_type == "error"`, skips `_finalize_chat_turn`, enqueues `{"type": "error", "error": "Die Antwort konnte nicht erzeugt werden (Referenz: req=<id>). Bitte prüfe die Server-Logs."}`. Frontend `onError` removes the empty bubble and shows the error banner.
   - Case 3b (`returncode == 0`, empty stdout or only unknown/error JSON events): `agy_service` logs `ERROR` with seen event types, non-JSON stdout snippet, and `stderr` (if any), yields `{"type": "error", ...}`. Same clean UI error, no empty message persisted.
   - Case 3c (partial deltas followed by `returncode != 0`): `agy_service` logs `ERROR` and yields `{"type": "error", ...}`. `chat_service` sends `event: error` and does not mark the turn as a successful empty/broken reply.
4. **Preparation failure before stream:** `prep_task` raises -> `background_stream_consumer` logs `ERROR` with `exc_info=True`, puts `{"type": "error", ...}` onto `queue`, releases resources, and closes cleanly.

---

### Task 1: Logging Config, Access-Log Gating & `contextvars` Filter

**Files:**
- Modify: `app/logging_config.py:1-61`
- Test: `tests/unit/test_logging_config.py` (create)
- Reference Test: `tests/integration/test_logging.py:21-93`

**Interfaces:**
- Consumes: standard library `contextvars`, `logging`, `os`, `json`.
- Produces (exported from `app.logging_config`):
  - `request_id_var: ContextVar[str]` (default `""`)
  - `username_var: ContextVar[str]` (default `""`)
  - `session_id_var: ContextVar[str]` (default `""`)
  - `set_log_context(*, request_id: Optional[str] = None, username: Optional[str] = None, session_id: Optional[str] = None) -> dict[str, Token]`
  - `reset_log_context(tokens: dict[str, Token]) -> None`
  - `get_request_id() -> str`
  - `ContextFilter(logging.Filter)`
  - `JsonFormatter(logging.Formatter)` (includes `request_id`, `username`, `session_id` when non-empty)
  - `setup_logging() -> None` (configures root + `uvicorn`/`uvicorn.error`/`uvicorn.access`, couples `uvicorn.access` to `LOG_LEVEL == DEBUG` unless `ACCESS_LOG_LEVEL` is set)

#### Phase 1: Red

- [ ] **Step 1: Write failing unit tests in `tests/unit/test_logging_config.py`**

```python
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
    rec_plain = logging.LogRecord("app.test", logging.INFO, "/app/app/main.py", 10, "Plain msg", (), None)
    for f in handler.filters:
        f.filter(rec_plain)
    plain_out = handler.formatter.format(rec_plain)
    assert re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[INFO\s*\] app\.test \(main\.py:10\) - Plain msg$", plain_out)

    # With context: compact [req=... user=... sess=...] prefix
    tokens = set_log_context(request_id="a1b2c3d4", username="alice", session_id="sess_1")
    try:
        assert get_request_id() == "a1b2c3d4"
        rec_ctx = logging.LogRecord("app.test", logging.INFO, "/app/app/main.py", 10, "Ctx msg", (), None)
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
```

- [ ] **Step 2: Run tests to verify they fail (Red)**

Run: `docker compose run --rm web pytest tests/unit/test_logging_config.py -v`
Expected: FAIL (`ImportError: cannot import name 'ContextFilter' from 'app.logging_config'`).

#### Phase 2: Green

- [ ] **Step 3: Implement `contextvars` helpers, `ContextFilter`, `JsonFormatter`, and `uvicorn.access` gating in `app/logging_config.py`**

Implement:
- `request_id_var`, `username_var`, `session_id_var` (`ContextVar[str]`, default `""`).
- `set_log_context(*, request_id=None, username=None, session_id=None) -> dict[str, Token]`, `reset_log_context(tokens) -> None`, `get_request_id() -> str`.
- `ContextFilter(logging.Filter)`: sets `record.request_id`, `record.username`, `record.session_id`, and `record.context_prefix` (`"[req=... user=... sess=...] "` with only non-empty parts, or `""` when all empty).
- Text formatter using `%(context_prefix)s%(message)s`; make sure `ContextFilter` is attached to the root handler AND every handler of `uvicorn`, `uvicorn.error`, `uvicorn.access` (avoiding duplicate filters on repeated `setup_logging()` calls).
- Safe fallback in text formatting if a unit test calls `formatter.format(record)` directly without running filters (subclass `logging.Formatter` as `ContextTextFormatter` that defaults `record.context_prefix` to `""` when missing — guarantees `tests/integration/test_logging.py::test_setup_logging_text_format` passes verbatim!).
- `JsonFormatter.format`: include `"request_id"`, `"username"`, `"session_id"` keys only when non-empty on `record`.
- `setup_logging()`: resolve `ACCESS_LOG_LEVEL` env var (if set & valid, use it; otherwise `logging.INFO` if `log_level <= logging.DEBUG` else `logging.WARNING`) and apply it to `logging.getLogger("uvicorn.access")`.

- [ ] **Step 4: Run unit & existing logging tests to verify they pass (Green)**

Run: `docker compose run --rm web pytest tests/unit/test_logging_config.py tests/integration/test_logging.py -k "setup_logging or access_log or context_filter" -v`
Expected: PASS.

#### Phase 3: Refactor & Commit

- [ ] **Step 5: Review `app/logging_config.py` for cleanliness and commit**

```bash
git add app/logging_config.py tests/unit/test_logging_config.py
git commit -m "feat(logging): add contextvars correlation and gate uvicorn access logs to DEBUG"
```

---

### Task 2: Request/User/Session Context Wiring & HTTP Error Tracebacks

**Files:**
- Modify: `app/main.py:121-172`
- Modify: `app/services/auth_service.py:172-178`
- Modify: `app/routers/chat.py:33-46, 148-156`
- Modify: `app/routers/sessions.py:60-345` (set `session_id` after validation in session endpoints)
- Test: `tests/integration/test_logging.py`

**Interfaces:**
- Consumes: `set_log_context`, `reset_log_context`, `get_request_id` from `app.logging_config`.
- Produces:
  - HTTP middleware `add_request_context` in `app/main.py` setting `request_id_var` and response header `X-Request-ID`.
  - Sanitization regex `^[a-zA-Z0-9_-]{1,32}$` for incoming `X-Request-ID`.
  - `username_var` populated in `AuthService.get_current_user`.
  - `session_id_var` populated in `chat.py` and `sessions.py` endpoints after `is_safe_session_id` check.

#### Phase 1: Red

- [ ] **Step 1: Add failing integration tests to `tests/integration/test_logging.py`**

Add tests:
1. `test_request_id_middleware_sets_header_and_sanitizes_input(caplog)`:
   - Request without `X-Request-ID` returns `X-Request-ID` header matching `^[0-9a-f]{8}$`.
   - Request with valid `X-Request-ID: custom-req_123` echoes `custom-req_123`.
   - Request with invalid `X-Request-ID: bad\nid with spaces!` ignores it and generates a fresh 8-char hex ID.
2. `test_http_5xx_exception_handler_logs_traceback(caplog)`:
   - Endpoint raising `HTTPException(status_code=503, detail="Down")` logs `ERROR` with `record.exc_info is not None` and includes `request_id` on the log record.
3. `test_auth_and_session_context_populated_in_logs(caplog)`:
   - Authenticated request to a session endpoint populates `record.username` and `record.session_id` on emitted log records (and resets context after request finishes).

- [ ] **Step 2: Run new tests to verify they fail (Red)**

Run: `docker compose run --rm web pytest tests/integration/test_logging.py -k "request_id_middleware or 5xx_exception_handler or context_populated" -v`
Expected: FAIL (`X-Request-ID` header missing / `exc_info` is `None`).

#### Phase 2: Green

- [ ] **Step 3: Wire middleware, `exc_info=True`, and user/session context**

1. In `app/main.py`:
   - Add HTTP middleware `add_request_context(request: Request, call_next)` (registered so it wraps requests including security headers): validate incoming `X-Request-ID` against `^[a-zA-Z0-9_-]{1,32}$`, else `uuid.uuid4().hex[:8]`, call `tokens = set_log_context(request_id=req_id)`, set `response.headers["X-Request-ID"] = req_id`, and `reset_log_context(tokens)` in `finally`.
   - In `http_exception_handler`: pass `exc_info=(exc.status_code >= 500)` to `log_fn(...)`.
2. In `app/services/auth_service.py`:
   - In `AuthService.get_current_user`: after `username` is verified, call `set_log_context(username=username)`.
3. In `app/routers/chat.py` and `app/routers/sessions.py`:
   - After `is_safe_session_id(session_id)` passes, call `set_log_context(session_id=session_id)`.

- [ ] **Step 4: Run integration tests to verify they pass (Green)**

Run: `docker compose run --rm web pytest tests/integration/test_logging.py -v`
Expected: PASS.

#### Phase 3: Refactor & Commit

- [ ] **Step 5: Verify no context leaks across requests and commit**

```bash
git add app/main.py app/services/auth_service.py app/routers/chat.py app/routers/sessions.py tests/integration/test_logging.py
git commit -m "feat(logging): wire request_id middleware, user/session context, and 5xx tracebacks"
```

---

### Task 3: `AGYService` Observability, Concurrent `stderr` Draining & Stream Error Emission

**Files:**
- Modify: `app/services/agy_service.py:50-101, 190-540`
- Test: `tests/unit/test_services_agy.py`
- Reference Test: `tests/integration/test_logging.py:284-358`

**Interfaces:**
- Consumes: `logger` (with automatic `ContextFilter` from Task 1).
- Produces:
  - Helper `_format_sanitized_cmd(cmd: list[str]) -> str` (replaces `--prompt <text>` with `--prompt <len=N chars>`, never exposes prompt content).
  - Helper `_truncate_log_text(text: str, max_chars: int = 4000) -> str`.
  - `AGYService.stream_message(...)` event contract:
    - `{"type": "init", "conversation_id": str}`
    - `{"type": "delta", "text": str}`
    - `{"type": "done", "reply": str, "context_truncated": bool, "usage": ...}` (only when `returncode == 0`, no error event, and `reply.strip()` is non-empty)
    - `{"type": "error", "error": str}` (emitted whenever `event == "error"`, `result.is_error` / `result.error`, `returncode != 0`, unexpected exception, or empty final reply).

#### Phase 1: Red

- [ ] **Step 1: Add failing unit tests to `tests/unit/test_services_agy.py`**

Add tests:
1. `test_stream_message_logs_sanitized_cmd_and_metadata_at_info(caplog)`:
   - Verifies `INFO` logs include model, effort, conversation_id, `prompt_len=`, PID, duration, `Exit-Code: 0`, `deltas=`, `reply_len=`, and do **not** contain the secret prompt text.
2. `test_stream_message_drains_stderr_and_logs_warning_on_exit_zero(caplog)`:
   - Process exits `0` with valid reply AND non-empty `stderr` (`b"deprecation notice"`).
   - Verifies `WARNING` log contains `"deprecation notice"` and stream still succeeds with `done`.
3. `test_stream_message_empty_reply_exit_zero_emits_error_and_logs(caplog)`:
   - Process exits `0` with empty stdout (or only unknown JSON event `{"event":"telemetry"}`) and `stderr=b"auth expired"`.
   - Verifies `ERROR` log mentions empty reply, seen event types, and `auth expired`, and generator yields `{"type": "error", ...}` (NOT `{"type": "done", "reply": ""}`).
4. `test_stream_message_json_error_event_emits_error_and_logs(caplog)`:
   - Process outputs `{"event":"error","error":{"message":"Quota exceeded"}}` and exits `0`.
   - Verifies `ERROR` log contains `"Quota exceeded"` and generator yields `{"type": "error", ...}`.
5. `test_stream_message_nonzero_exit_after_partial_deltas_emits_error(caplog)`:
   - Process outputs one `step_update` delta `"Partial"`, then exits `1` with `stderr=b"segfault"`.
   - Verifies `ERROR` log contains exit code `1` and `"segfault"`, and terminal yielded event is `{"type": "error", ...}`.
6. `test_stream_message_non_json_stdout_logged_at_warning(caplog)`:
   - Process outputs plain text `"Fatal CLI panic"` on stdout and exits `1`.
   - Verifies `WARNING` (or `ERROR`) log contains `"Fatal CLI panic"`.
7. `test_process_message_empty_stdout_logs_warning(caplog, tmp_path)`:
   - Non-streaming `process_message` with `returncode == 0` and empty `stdout` logs `WARNING` while keeping existing return dict shape.

- [ ] **Step 2: Run tests to verify they fail (Red)**

Run: `docker compose run --rm web pytest tests/unit/test_services_agy.py -v`
Expected: FAIL on the 7 new tests.

#### Phase 2: Green

- [ ] **Step 3: Implement `AGYService` observability and stream error emission in `app/services/agy_service.py`**

Implement:
- `_format_sanitized_cmd(cmd: list[str]) -> str` and `_truncate_log_text(text: str, max_chars: int = 4000) -> str`.
- Enrich `INFO` start/end logs in `stream_message`, `process_message`, `generate_chat_icon`, and `get_model_catalog` (preserving existing German phrases checked by `tests/integration/test_logging.py`, e.g., `"Starte agy CLI (Stream)"`, `"agy CLI (Stream) beendet in ... (Exit-Code: ...)"`, while appending `model=...`, `effort=...`, `conv=...`, `cmd=...`, `deltas=...`, `reply_len=...`).
- In `stream_message`:
  - Immediately after `create_subprocess_exec`, launch `stderr_task = asyncio.create_task(process.stderr.read())` (with cleanup/cancel in `finally` if still pending) so `stderr` is drained concurrently and works with both real pipes and existing `AsyncMock` tests.
  - Track `delta_count`, `unknown_events: set[str]`, `non_json_lines: list[str]` (capped at 20 lines, 300 chars each), `stream_error: Optional[str]`, `final_reply: str`, `result_usage`.
  - On `event_name == "error"`: extract message, log `ERROR`, set `stream_error`.
  - On `event_name == "result"`: check for `result.get("is_error")` or `result.get("error")`; if set, log `ERROR` and set `stream_error`. Otherwise capture `final_reply = resp if resp else full_reply` and defer yielding `done` until `process.wait()` + `stderr_task` complete so `returncode != 0` after `result` is never misreported as success.
  - On unknown `event_name`: add to `unknown_events`, log at `DEBUG`.
  - On `json.JSONDecodeError`: append truncated line to `non_json_lines`, log at `WARNING`.
  - After `await process.wait()` and `stderr_bytes = await stderr_task`:
    - Decode `stderr_text` (truncated via `_truncate_log_text`).
    - If `process.returncode != 0`: log `ERROR` (exit code, sanitized cmd, `stderr_text or '<empty>'`, `non_json_lines` if any), yield `{"type": "error", "error": ...}`, return.
    - If `stderr_text`: log `WARNING` (`agy stream stderr (Exit-Code 0): ...`).
    - If `stream_error`: log `ERROR`, yield `{"type": "error", "error": stream_error}`, return.
    - If not `final_reply.strip()`: log `ERROR` (empty reply, exit code 0, seen unknown events, non-JSON snippet, stderr snippet), yield `{"type": "error", "error": "Empty response from agy"}`, return.
    - Otherwise yield `{"type": "done", "reply": final_reply, "context_truncated": False, "usage": result_usage}`.
  - In `except Exception as e`: log `ERROR` with `exc_info=True` and yield `{"type": "error", "error": str(e)}` (instead of `type: "done"`).
- In `process_message`: log `WARNING` if `returncode == 0` and `not output`.
- In `generate_chat_icon`: replace silent `except OSError: pass` on temp-file cleanup with `logger.debug(...)`.

- [ ] **Step 4: Run `test_services_agy.py` and `test_logging.py` to verify all pass (Green)**

Run: `docker compose run --rm web pytest tests/unit/test_services_agy.py tests/integration/test_logging.py -v`
Expected: PASS.

#### Phase 3: Refactor & Commit

- [ ] **Step 5: Check diff for clarity and commit**

```bash
git add app/services/agy_service.py tests/unit/test_services_agy.py
git commit -m "feat(agy): drain stderr concurrently, enrich INFO logs, and emit stream errors on failure/empty reply"
```

---

### Task 4: `ChatService` SSE Error Handling, History Protection & Exception Gaps

**Files:**
- Modify: `app/services/chat_service.py:341-555`
- Modify: `app/services/storage_service.py:85-108`
- Test: `tests/unit/test_services_chat.py`
- Test: `tests/unit/test_services_storage.py`
- Reference Test: `tests/integration/test_streaming_api.py`

**Interfaces:**
- Consumes: `get_request_id`, `set_log_context` from `app.logging_config`; `{"type": "error", "error": str}` event from `AGYService.stream_message`.
- Produces:
  - SSE `event: error` payload `{"type": "error", "error": "Die Antwort konnte nicht erzeugt werden (Referenz: req=<id>). Bitte prüfe die Server-Logs."}` (or without `(Referenz: ...)` if no `request_id` is active).
  - Helper `_format_user_error_message() -> str` in `ChatService`.

#### Phase 1: Red

- [ ] **Step 1: Add failing unit tests to `tests/unit/test_services_chat.py` and `tests/unit/test_services_storage.py`**

In `tests/unit/test_services_chat.py`:
1. `test_stream_chat_generator_emits_sse_error_and_skips_empty_history(caplog)`:
   - Mock `agy_service.stream_message` yielding `{"type": "error", "error": "raw internal stderr"}`.
   - Run with `set_log_context(request_id="deadbeef")`.
   - Assert yielded SSE contains `event: error`, payload includes `req=deadbeef`, does **not** include `"raw internal stderr"`, and `session_service.save_session_message` was **not** called with an assistant message (`is_user: False`).
2. `test_stream_chat_generator_partial_delta_then_error_emits_sse_error_and_skips_history()`:
   - Mock `agy_service.stream_message` yielding `{"type": "delta", "text": "Hi"}` then `{"type": "error", "error": "crash"}`.
   - Assert terminal SSE event is `event: error` (no `event: done`) and no assistant message is persisted.
3. `test_stream_chat_generator_preparation_failure_logs_traceback_and_emits_error(caplog)`:
   - Mock `_prepare_chat_turn` raising `RuntimeError("disk full")`.
   - Assert `ERROR` log has `record.exc_info is not None` and error is propagated/logged cleanly.
4. `test_stream_chat_generator_propagates_context_to_background_consumer(caplog)`:
   - Run inside `set_log_context(request_id="req99999", username="alice", session_id="sess_bg")` and verify logs emitted inside `background_stream_consumer` carry `request_id == "req99999"`.

In `tests/unit/test_services_storage.py`:
5. `test_atomic_write_json_os_replace_failure_logs_and_raises(storage_service, tmp_path, caplog)`:
   - Patch `os.replace` to raise `OSError("cross-device link")`.
   - Assert `atomic_write_json` raises `OSError`, logs `ERROR` with `exc_info`, and cleans up the temporary file.

- [ ] **Step 2: Run tests to verify they fail (Red)**

Run: `docker compose run --rm web pytest tests/unit/test_services_chat.py tests/unit/test_services_storage.py -k "sse_error or preparation_failure or propagates_context or os_replace_failure" -v`
Expected: FAIL.

#### Phase 2: Green

- [ ] **Step 3: Implement `ChatService` error handling and `StorageService` fix**

1. In `app/services/chat_service.py`:
   - Add helper `_format_user_error_message() -> str`: includes `(Referenz: req={req_id})` when `get_request_id()` is non-empty.
   - In `stream_chat_generator`: set `set_log_context(username=username, session_id=session_id)` before spawning `prep_task` and `background_stream_consumer` so both tasks inherit `(request_id, username, session_id)`.
   - In `background_stream_consumer`:
     - On `prep_task` failure: log with `exc_info=True`, enqueue `{"type": "error", "error": self._format_user_error_message()}`, cancel `lock_acquire_task`, return.
     - Handle `elif event_type == "error":` -> log `ERROR` with internal reason, set `done_saved = True`, enqueue `{"type": "error", "error": self._format_user_error_message()}`, `break`.
     - In `except Exception as e:`: log `ERROR` with `exc_info=True`, enqueue `{"type": "error", "error": self._format_user_error_message()}` (no raw `str(e)` leaked to browser).
     - Replace silent `except RuntimeError: pass` on `turn_lock.release()` with `logger.debug(...)`.
2. In `app/services/storage_service.py`:
   - In `atomic_write_json`: remove the silent `try: os.replace(...) except (OSError, FileNotFoundError): pass` wrapper so `os.replace` failures fall into the outer `except Exception as e:` block (which cleans up `tmp_path`, logs `ERROR` with `exc_info=True`, and re-raises). Log temp-file cleanup `OSError` at `DEBUG`.

- [ ] **Step 4: Run unit & streaming integration tests to verify they pass (Green)**

Run: `docker compose run --rm web pytest tests/unit/test_services_chat.py tests/unit/test_services_storage.py tests/integration/test_streaming_api.py -v`
Expected: PASS.

#### Phase 3: Refactor & Commit

- [ ] **Step 5: Check diff and commit**

```bash
git add app/services/chat_service.py app/services/storage_service.py tests/unit/test_services_chat.py tests/unit/test_services_storage.py
git commit -m "feat(chat,storage): handle agy stream errors without empty bubbles and remove silent os.replace catch"
```

---

### Task 5: Configuration Defaults, Documentation & Full-Suite Verification

**Files:**
- Modify: `docker-compose.yml:17-22`
- Modify: `.env.example:120-130`
- Modify: `docs/spec.md` (logging section)
- Modify: `README.md` (logging/env section)

**Interfaces:**
- Consumes: `LOG_LEVEL`, `LOG_FORMAT`, `ACCESS_LOG_LEVEL` from Task 1.
- Produces: Updated operational defaults and user/operator documentation.

#### Phase 1: Red / Check

- [ ] **Step 1: Verify current references to `LOG_LEVEL` / `LOG_FORMAT` across config & docs**

Run: `grep -rn "LOG_LEVEL\|LOG_FORMAT\|ACCESS_LOG_LEVEL" docker-compose.yml .env.example docs/ README.md`

#### Phase 2: Green

- [ ] **Step 2: Update config defaults and documentation**

1. `docker-compose.yml`: change `LOG_LEVEL=${LOG_LEVEL:-DEBUG}` to `LOG_LEVEL=${LOG_LEVEL:-INFO}`, add `LOG_FORMAT=${LOG_FORMAT:-text}` and `ACCESS_LOG_LEVEL=${ACCESS_LOG_LEVEL:-}`.
2. `.env.example`: document `ACCESS_LOG_LEVEL` (default empty: automatic `WARNING` at `INFO`, `INFO` at `DEBUG`).
3. `docs/spec.md` & `README.md`: document request correlation (`req`, `user`, `sess`, `X-Request-ID`), access-log gating (`ACCESS_LOG_LEVEL`), and `agy` stream observability / error handling.

- [ ] **Step 3: Run full test suite (Unit + Integration + E2E) and Diff Audit**

Run:
1. `docker compose run --rm web pytest tests/unit tests/integration -v`
2. `docker compose run --rm web pytest tests/e2e -v` (verifies Thinking Box, Streaming & Session Integrity invariants!)
3. `git diff` audit against AGENTS.md checklist (no unintended CSS/JS/prompt removals, no silent catches).

Expected: All tests PASS.

- [ ] **Step 4: Commit config & docs**

```bash
git add docker-compose.yml .env.example docs/spec.md README.md
git commit -m "docs(logging): default compose LOG_LEVEL to INFO and document ACCESS_LOG_LEVEL and correlation"
```

---

## Verification

1. **Components fit together:** Grepped all logging call sites, `get_current_user`, `atomic_write_json`, `uvicorn` config, and frontend SSE `onError` handlers (`app/static/js/main.js:1045-1052`, `app/static/js/api/sse.js:34-37`). All affected files (`app/logging_config.py`, `app/main.py`, `app/services/auth_service.py`, `app/routers/chat.py`, `app/routers/sessions.py`, `app/services/agy_service.py`, `app/services/chat_service.py`, `app/services/storage_service.py`, `docker-compose.yml`, `.env.example`, `docs/spec.md`, `README.md`) and test files are listed.
2. **Completeness:** Every task has explicit Interfaces, TDD Phase 1 (Red), Phase 2 (Green), Phase 3 (Refactor), exact file paths, concrete test names/assertions, and Docker `pytest` verification commands. No TBD or implicit steps.
3. **Syntax and semantics:** Verified in-container via `docker compose run --rm web python -c ...` that `uvicorn 0.55.0` loads `app.main:app`, applies `setup_logging()`, and runs `uvicorn.access` at level 20 (`INFO`) with `propagate=False`. Verified existing `tests/integration/test_logging.py` regex patterns and `AsyncMock` conventions (`stderr.read`).
4. **External facts:** Python `contextvars` propagation across `asyncio.create_task()` and `uvicorn.access` logging level behavior (`INFO` hardcoded in Uvicorn's access logger) were verified against the installed Python 3.11 + Uvicorn 0.55.0 runtime in the project container.
5. **Unverified assumptions:** None for core design; the only runtime check deferred to Task 4/5 execution is confirming whether any existing unit/integration test outside `test_services_storage.py` triggers `FileNotFoundError` inside `os.replace` via mocked `open()` — this will be verified immediately by running the full `tests/unit` and `tests/integration` suite in Task 4/5.
