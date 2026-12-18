# Design: Logging, Request Correlation & `agy` Observability

**Date:** 2026-12-18  
**Status:** Approved

---

## 1. Intent & Why

Operators inspect RememberBot logs primarily via `docker logs`. Today, diagnosing failures—especially when the UI shows an empty AI reply bubble—is difficult because:

1. **Access-log noise:** Uvicorn logs every HTTP request (including frequent session-status polling and static assets) at `INFO`, drowning out application logs.
2. **Silent `agy` stream failures:** In `AGYService.stream_message`, `stderr` is not drained while `agy` runs and is never logged when `returncode == 0`. Unknown or `error` JSON events from `agy` are ignored, non-JSON `stdout` lines are logged only at `DEBUG`, and an empty/failed stream still emits a normal `done` event with `reply: ""`—producing an empty bubble in the UI with no clear error in the logs.
3. **Missing context & correlation:** `agy` `INFO` logs omit user, session, model, effort, conversation ID, and CLI flags (the command is `DEBUG`-only). Concurrent requests, background tasks, and `agy` subprocesses cannot be traced together in `docker logs`.
4. **Exception gaps:** A few error paths omit `exc_info=True` or swallow exceptions silently (`except ...: pass`).

The goal is clear, low-noise `docker logs` at `INFO` where every error, exception, and `agy` call is immediately visible and traceable, and failed/empty `agy` streams surface a clean error state instead of an empty chat bubble.

---

## 2. Goals, Non-Goals & Anti-Goals

### Goals
- Suppress routine HTTP access logs at `INFO` and show them automatically when `LOG_LEVEL=DEBUG` (with an optional env override).
- Automatically attach request/user/session correlation context (`request_id`, `username`, `session_id`) to all logs, including deep service calls and background `asyncio` tasks.
- Log complete, safe diagnostics for every `agy` CLI call at `INFO` (start, parameters without prompt text, PID, duration, exit code, reply size) and capture `stderr` concurrently without deadlocks.
- Log anomalies in `agy` streams (`error` events, non-JSON stdout, empty replies, non-zero exit codes) at `WARNING`/`ERROR`.
- Replace empty/failed `agy` stream completions with an SSE `error` event containing a short user-friendly message and the `request_id` reference, without persisting an empty assistant message to session history.
- Close remaining silent-failure and missing-traceback gaps in backend error handlers and services.

### Non-Goals
- Adding third-party logging libraries (e.g., `structlog`, OpenTelemetry).
- Writing log dumps or crash snapshots to disk under `DATA_DIR`.
- Redesigning the frontend error UI (the existing `onError` -> `chatView.appendErrorMessage(...)` flow in `app/static/js/main.js` is reused).
- Logging sensitive data (passwords, session tokens, OAuth secrets, raw user prompt content).

### Anti-Goals
- Showing an empty AI reply bubble or saving an empty AI message in history when `agy` fails or produces no output.
- Subprocess pipe deadlocks caused by unread `stderr`.
- Breaking existing log-format compatibility when no request context is active (e.g., startup logs or unit tests).
- Leaking raw stack traces or `stderr` internals into the browser UI.

---

## 3. Constraints

- **Stack:** Python 3.11 / FastAPI / Uvicorn, Vanilla JS frontend, standard-library `logging` and `contextvars` only (no new dependencies).
- **Security & Privacy:** Never log plaintext passwords, session tokens, API keys, or full user prompt bodies. Keep browser error messages concise and non-internal (reference via `req=<id>` only).
- **Execution & Testing:** All tests run inside Docker via `docker compose run --rm web pytest ...` following TDD (Red, Green, Refactor). Existing `caplog` tests and core UI invariants (thinking box, streaming, session integrity) must remain intact.
- **Configuration Compatibility:** Keep `LOG_LEVEL` (default `INFO`) and `LOG_FORMAT` (`text` | `json`, default `text`) working as documented.

---

## 4. Approaches Considered

### Approach A: Targeted Log & `agy` Hardening (Minimal)
- Tie `uvicorn.access` to `DEBUG`, enrich `agy_service.py` logs with concurrent `stderr` draining and error/empty-reply handling, and fix missing `exc_info` / silent catches.
- **Trade-off:** Smallest footprint, zero new abstractions, but no automatic cross-log correlation across middleware, services, and background tasks when multiple requests/sessions run concurrently.

### Approach B: Targeted Hardening + `contextvars` Request/Session Correlation *(Selected)*
- Everything in Approach A, plus standard-library `contextvars` (`request_id`, `username`, `session_id`) injected automatically into every log record via a `logging.Filter` and an HTTP middleware (also returned in `X-Request-ID`).
- **Trade-off:** ~40–50 lines of extra plumbing in `logging_config.py` and `main.py`, still zero external dependencies. Every log line—including `agy` calls, storage errors, and background tasks—can be grepped by `req=<id>` directly from `docker logs`, and the same `req=<id>` can be shown in UI error messages.

### Approach C: Full Observability Upgrade (`structlog` + Disk Error Dumps)
- Everything in Approach B, plus migrating to `structlog`, replacing Uvicorn access logs with a custom HTTP summary middleware, and persisting full `stdout`/`stderr` failure dumps to `DATA_DIR/logs/`.
- **Trade-off:** Adds external dependencies, disk-cleanup concerns, and broad refactoring overhead—disproportionate for a single-container `docker logs` workflow.

**Why Approach B was selected:** It directly solves the empty-bubble blind spot and access-log noise while giving instant end-to-end traceability in `docker logs` without adding dependencies or operational complexity.

---

## 5. Architecture & Design Details

### 5.1 Logging Configuration & Access-Log Control (`app/logging_config.py`)

- **Access-log gating:**
  - Uvicorn emits access logs via `uvicorn.access` at `INFO`.
  - By default (when `ACCESS_LOG_LEVEL` is unset/empty):
    - If `LOG_LEVEL == DEBUG`: set `uvicorn.access` level to `INFO` (access logs visible).
    - Otherwise (`INFO`, `WARNING`, `ERROR`, `CRITICAL`): set `uvicorn.access` level to `WARNING` (routine HTTP requests suppressed).
  - If `ACCESS_LOG_LEVEL` is explicitly set (e.g., `INFO`, `WARNING`, `ERROR`), honor that level directly.
- **Uvicorn logger alignment:**
  - Apply the configured formatter (text or JSON) and context filter to `uvicorn`, `uvicorn.error`, and `uvicorn.access` handlers so all logs share one format.
  - Document `ACCESS_LOG_LEVEL` in `.env.example` and `docs/`.
- **Docker Compose defaults *(Agent call)*:**
  - Update `docker-compose.yml` to default `LOG_LEVEL=${LOG_LEVEL:-INFO}` (instead of `DEBUG`) and forward `ACCESS_LOG_LEVEL=${ACCESS_LOG_LEVEL:-}` and `LOG_FORMAT=${LOG_FORMAT:-text}`, so `docker compose up` gets the low-noise `INFO` output out of the box while allowing `LOG_LEVEL=DEBUG` via `.env` whenever needed.

### 5.2 Request / User / Session Correlation (`app/logging_config.py`, `app/main.py`, routers/services)

- **Context variables (`app/logging_config.py`):**
  - Define `request_id_var`, `username_var`, `session_id_var` (default `""`) with small helper functions (`set_log_context(...)`, `reset_log_context(...)`, `get_request_id()`).
  - Because `asyncio.create_task()` copies the current `contextvars.Context`, background tasks (`background_stream_consumer`, `prep_task`, `fire_and_forget`) automatically inherit the originating request's context.
- **ContextFilter (`logging.Filter`):**
  - Attached to the root handler (and Uvicorn handlers).
  - Populates `record.request_id`, `record.username`, `record.session_id`, and a pre-formatted `record.context_prefix`:
    - When at least one value is set: `"[req=<id> user=<user> sess=<sess>] "` (omitting unset parts).
    - When none are set: `""` (preserves exact existing text log format for startup logs and existing unit tests).
- **Formatting:**
  - **Text:** `%(asctime)s [%(levelname)-7s] %(name)s (%(filename)s:%(lineno)d) - %(context_prefix)s%(message)s`
  - **JSON (`JsonFormatter`):** Includes `"request_id"`, `"username"`, `"session_id"` keys whenever non-empty.
- **Context population:**
  - HTTP middleware in `app/main.py` generates an 8-char hex `request_id` (or accepts a sanitized `X-Request-ID` matching `^[a-zA-Z0-9_-]{1,32}$`), sets `request_id_var`, adds `X-Request-ID` to the response headers, and resets the context token in `finally`.
  - `get_current_user` (auth dependency) sets `username_var` upon successful authentication.
  - Session/chat endpoints (and `chat_service`) set `session_id_var` once `session_id` is validated/known.

### 5.3 `agy` CLI Observability & Stream Diagnostics (`app/services/agy_service.py`)

- **Structured start/end logs at `INFO`:**
  - Across `stream_message`, `process_message`, `generate_chat_icon`, `get_model_catalog`, and startup validation:
    - On start: log operation type, sanitized command flags (with `--prompt <len=N chars>` instead of prompt text), effective model, effort, conversation ID, and PID.
    - On completion: log duration (seconds), exit code, response length (chars), and for streaming: counts of `delta` chunks, unknown JSON events, and non-JSON stdout lines.
- **Concurrent `stderr` draining in `stream_message`:**
  - Start a concurrent `asyncio` task to read `process.stderr` line-by-line (or chunk-by-chunk) while `process.stdout` is being consumed, preventing pipe-buffer deadlocks.
  - Keep a bounded buffer (e.g., max 64 KB) to avoid unbounded memory growth.
  - After process exit:
    - If `returncode != 0`: log `ERROR` with exit code, sanitized command, and captured `stderr` (or `<empty>` if stderr was empty).
    - If `returncode == 0` and `stderr` is non-empty: log `WARNING` with captured `stderr`.
- **Stream event & non-JSON anomaly handling:**
  - If an `agy` stream JSON line has `event == "error"` (or a `result` event indicates an error / non-empty `error` field): log `ERROR` with details and track the error.
  - Non-JSON `stdout` lines: record them in a bounded snippet buffer and log at `WARNING` (truncated per line) instead of hiding them at `DEBUG`.
  - Unknown JSON event names: log at `DEBUG` and record their names in a set/counter so they can be included in an `ERROR` summary if the stream produces no reply.

### 5.4 Preventing Empty Reply Bubbles (`app/services/agy_service.py`, `app/services/chat_service.py`)

- **Error event emission from `AGYService.stream_message`:**
  - Instead of yielding `{"type": "done", "reply": ""}` on failure or empty output, yield `{"type": "error", "error": <internal_reason>}` when any of the following occurs:
    1. `agy` emits an explicit `error` JSON event.
    2. `process.returncode != 0` (even if partial deltas were streamed earlier).
    3. An unexpected exception occurs in `stream_message`.
    4. The process finishes with an empty final reply (`not final_reply.strip()`).
  - Always log the full diagnostic reason (`ERROR`) before yielding `type: "error"` (including exit code, stderr snippet, non-JSON stdout snippet, and seen event types).
- **Handling `event_type == "error"` in `ChatService.stream_chat_generator`:**
  - Explicitly handle `event_type == "error"` in `background_stream_consumer`:
    - Do **not** call `_finalize_chat_turn` / do **not** save an empty assistant message to session history.
    - Build a concise, safe user-facing message referencing the current `request_id` if present (e.g., `"Die Antwort konnte nicht erzeugt werden (Referenz: req=a1b2c3d4). Bitte prüfe die Server-Logs."`).
    - Put `{"type": "error", "error": user_message}` onto the SSE queue and exit the consumer cleanly (marking `done_saved = True` so the fallback finalizer does not persist an empty reply).
  - The existing frontend SSE handler (`readSSEStream` -> `onError` in `app/static/js/main.js`) automatically removes the in-progress streaming bubble and renders `chatView.appendErrorMessage(event.error)`.
  - If `background_stream_consumer` catches an unhandled exception, include the same `req=<id>` reference in the SSE error message and log with `exc_info=True`.
- **Non-streaming chat (`process_chat` / `process_message`) scope *(Agent call)*:**
  - Error/empty-reply blocking in Section 5.4 applies to the **streaming path only** (which the UI uses exclusively). The legacy non-streaming `process_message` / `process_chat` endpoint keeps its existing HTTP 200 contract to preserve backwards compatibility with existing API callers and tests, while gaining the enriched `INFO` start/end logging and an explicit `WARNING` log if `agy` returns empty `stdout`.

### 5.5 Closing Exception & Silent-Failure Gaps

- `app/services/chat_service.py`: Add `exc_info=True` to `"Preparation failed for session ..."` error logging; ensure `queue.put({"type": "error", ...})` is also emitted if preparation fails before the stream starts (so the client does not hang or get a silent close).
- `app/main.py`: In `http_exception_handler`, include `exc_info=True` when `exc.status_code >= 500`.
- `app/services/storage_service.py`: Audit and remove silent `except (OSError, FileNotFoundError): pass` around `os.replace` in `atomic_write_json` (preserving any intentional test-mock behavior safely while logging real failures at `ERROR` with `exc_info=True`).
- `app/services/agy_service.py` & `app/services/chat_service.py`: Audit remaining `except ...: pass` cleanup blocks and log at `DEBUG` where appropriate.

---

## 6. What's Left to the Builder

- Exact helper signatures and internal organization in `app/logging_config.py`.
- Exact wording of log messages and bounded buffer truncation helpers for `stderr` / non-JSON `stdout`.
- Investigating why `os.replace` in `storage_service.py` had `except (OSError, FileNotFoundError): pass` (checking git history/tests) before tightening it so no existing test mocks break unexpectedly.
- Designing and implementing the TDD test suite across `tests/unit/` and `tests/integration/` (including `caplog` verification for `stderr`, empty replies, unknown events, access-log gating, `contextvars` propagation, and `event: error` SSE output).
- Updating `.env.example`, `docs/`, and `README.md` to document `ACCESS_LOG_LEVEL` and the updated logging behavior.
