import pytest
from unittest.mock import patch, MagicMock, AsyncMock

from app.services.agy_service import AGYService

@pytest.fixture
def agy_service():
    return AGYService()

@pytest.mark.asyncio
async def test_agy_service_generate_chat_icon(agy_service, tmp_path):
    target_path = str(tmp_path / "icon.svg")
    
    mock_process = AsyncMock()
    mock_process.communicate.return_value = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><circle cx="50" cy="50" r="40"/></svg>', b'')
    mock_process.returncode = 0
    
    with patch("asyncio.create_subprocess_exec", return_value=mock_process) as mock_exec:
        await agy_service.generate_chat_icon(
            title="Meeting Notes",
            output_path=target_path,
            user_context="Besprechung über Roadmap",
            ai_context="Hier ist die Zusammenfassung der Meilensteine"
        )
        
    import os
    assert os.path.exists(target_path)
    with open(target_path, "r", encoding="utf-8") as f:
        content = f.read()
        assert "<circle" in content

    mock_exec.assert_called_once()
    called_cmd = mock_exec.call_args[0]
    assert "--effort" in called_cmd
    effort_idx = called_cmd.index("--effort")
    assert called_cmd[effort_idx + 1] == "low"
    assert "--disable-slash-commands" in called_cmd


@pytest.mark.asyncio
async def test_agy_service_generate_chat_icon_timeout_uses_configured_constant(agy_service, tmp_path, caplog):
    import os
    import logging
    import asyncio
    from app.core.config import ICON_GENERATION_TIMEOUT_SECONDS

    target_path = str(tmp_path / "icon.svg")
    mock_process = AsyncMock()
    mock_process.communicate = AsyncMock(return_value=(b"", b""))
    mock_process.kill = MagicMock()

    with patch("asyncio.create_subprocess_exec", return_value=mock_process):
        with patch("asyncio.wait_for", side_effect=asyncio.TimeoutError()) as mock_wait_for:
            with caplog.at_level(logging.WARNING):
                await agy_service.generate_chat_icon("Meeting Notes", target_path)

            mock_wait_for.assert_called_once()
            call_kwargs = mock_wait_for.call_args[1]
            assert call_kwargs.get("timeout") == ICON_GENERATION_TIMEOUT_SECONDS
            assert ICON_GENERATION_TIMEOUT_SECONDS == 180.0
            assert mock_process.kill.called
            # No fallback file created on timeout
            assert not os.path.exists(target_path)
            assert f"timed out after {ICON_GENERATION_TIMEOUT_SECONDS}s" in caplog.text


@pytest.mark.asyncio
async def test_agy_service_generate_chat_icon_failure_logs_stderr(agy_service, tmp_path, caplog):
    import os
    import logging

    target_path = str(tmp_path / "icon.svg")
    mock_process = MagicMock()
    async def mock_comm():
        return (b"", b"Fatal CLI error")
    mock_process.communicate = mock_comm
    mock_process.returncode = 1

    with patch("asyncio.create_subprocess_exec", return_value=mock_process):
        with caplog.at_level(logging.ERROR):
            await agy_service.generate_chat_icon("Meeting Notes", target_path)

    assert not os.path.exists(target_path)
    assert "Fatal CLI error" in caplog.text



@pytest.mark.asyncio
async def test_generate_chat_icon_deduplicates_concurrent_calls_for_same_path(agy_service, tmp_path):
    import asyncio
    import os

    target_path = str(tmp_path / "icon.svg")
    mock_process = MagicMock()

    async def slow_communicate():
        await asyncio.sleep(0.05)
        return (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><circle cx="50" cy="50" r="40"/></svg>', b'')

    mock_process.communicate = slow_communicate
    mock_process.returncode = 0

    with patch("asyncio.create_subprocess_exec", return_value=mock_process) as mock_exec:
        await asyncio.gather(
            agy_service.generate_chat_icon("Meeting Notes", target_path),
            agy_service.generate_chat_icon("Meeting Notes", target_path),
            agy_service.generate_chat_icon("Meeting Notes", target_path)
        )

    assert mock_exec.call_count == 1
    assert os.path.exists(target_path)


@pytest.mark.asyncio
async def test_generate_chat_icon_skips_existing_when_not_forced(agy_service, tmp_path):
    import os

    target_path = str(tmp_path / "icon.svg")
    with open(target_path, "w", encoding="utf-8") as f:
        f.write('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><rect width="100" height="100"/></svg>')

    with patch("asyncio.create_subprocess_exec") as mock_exec:
        await agy_service.generate_chat_icon("Neuer Titel", target_path, force=False)

    mock_exec.assert_not_called()


@pytest.mark.asyncio
async def test_generate_chat_icon_overwrites_existing_when_forced(agy_service, tmp_path):
    import os

    target_path = str(tmp_path / "icon.svg")
    with open(target_path, "w", encoding="utf-8") as f:
        f.write('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><rect width="100" height="100"/></svg>')

    mock_process = AsyncMock()
    mock_process.communicate.return_value = (
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><circle cx="50" cy="50" r="35" fill="#10b981"/></svg>',
        b''
    )
    mock_process.returncode = 0

    with patch("asyncio.create_subprocess_exec", return_value=mock_process) as mock_exec:
        await agy_service.generate_chat_icon("Aktualisierter Titel", target_path, force=True)

    mock_exec.assert_called_once()
    assert os.path.exists(target_path)
    with open(target_path, "r", encoding="utf-8") as f:
        content = f.read()
    assert "<circle" in content
    assert "#10b981" in content


@pytest.mark.asyncio
async def test_is_generating_icon_tracks_active_generation(agy_service, tmp_path):
    import asyncio

    target_path = str(tmp_path / "icon.svg")
    started_event = asyncio.Event()
    finish_event = asyncio.Event()

    mock_process = AsyncMock()

    async def controlled_communicate():
        started_event.set()
        await finish_event.wait()
        return (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><circle cx="50" cy="50" r="40"/></svg>', b'')

    mock_process.communicate.side_effect = controlled_communicate
    mock_process.returncode = 0

    assert agy_service.is_generating_icon(target_path) is False

    with patch("asyncio.create_subprocess_exec", return_value=mock_process):
        task = asyncio.create_task(agy_service.generate_chat_icon("Live Check", target_path))
        await asyncio.wait_for(started_event.wait(), timeout=2.0)

        assert agy_service.is_generating_icon(target_path) is True

        finish_event.set()
        await task

    assert agy_service.is_generating_icon(target_path) is False


@pytest.mark.asyncio
async def test_get_model_catalog_timeout_and_fallback(agy_service, caplog):
    import asyncio
    import logging
    from app.core.config import MODEL_CATALOG

    # Clear catalog cache
    agy_service._model_catalog_cache = None

    mock_process = AsyncMock()
    mock_process.kill = MagicMock()

    with patch("asyncio.create_subprocess_exec", return_value=mock_process):
        with patch("asyncio.wait_for", side_effect=asyncio.TimeoutError()):
            with caplog.at_level(logging.WARNING):
                catalog = await agy_service.get_model_catalog()

    assert catalog == MODEL_CATALOG
    assert "Timeout beim Abrufen von 'agy models'" in caplog.text


@pytest.mark.asyncio
async def test_get_model_catalog_nonzero_and_unparseable(agy_service, caplog):
    import logging
    from app.core.config import MODEL_CATALOG

    # 1. Nonzero exit code
    agy_service._cached_model_catalog = None
    mock_nonzero = MagicMock()
    async def mock_nz_comm():
        return (b"", b"Unknown subcommand: models")
    mock_nonzero.communicate = mock_nz_comm
    mock_nonzero.returncode = 1

    with patch("asyncio.create_subprocess_exec", return_value=mock_nonzero):
        with caplog.at_level(logging.WARNING):
            catalog = await agy_service.get_model_catalog(force_refresh=True)
    assert catalog == MODEL_CATALOG
    assert "Exit-Code 1" in caplog.text

    # 2. Output with empty/no valid models
    agy_service._cached_model_catalog = None
    mock_empty = MagicMock()
    async def mock_empty_comm():
        return (b"No models found", b"")
    mock_empty.communicate = mock_empty_comm
    mock_empty.returncode = 0

    with patch("asyncio.create_subprocess_exec", return_value=mock_empty):
        with caplog.at_level(logging.WARNING):
            catalog = await agy_service.get_model_catalog(force_refresh=True)
    assert catalog == MODEL_CATALOG
    assert "Keine Modelle in der Ausgabe" in caplog.text


@pytest.mark.asyncio
async def test_stream_message_edge_cases(agy_service, caplog):
    import logging

    # 1. FileNotFoundError triggers mock stream
    with patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError("agy not found")):
        with caplog.at_level(logging.WARNING):
            events = [ev async for ev in agy_service.stream_message([], "hello")]
    assert any(ev.get("type") == "done" for ev in events)
    assert "mock stream" in caplog.text.lower()

    # 2. Invalid non-JSON lines are ignored cleanly (logged as debug)
    mock_lines = [
        b'Invalid line that is not json\n',
        b'{"event":"step_update","step_update":{"text_delta":"Hi"}}\n',
        b'{"event":"result","result":{"response":"Hi"}}\n'
    ]
    mock_proc = MagicMock()
    mock_proc.returncode = 0
    async def mock_readline():
        if mock_lines:
            return mock_lines.pop(0)
        return b''
    mock_proc.stdout.readline = mock_readline
    mock_proc.stderr.read = MagicMock(return_value=b'')
    async def mock_wait(): return 0
    mock_proc.wait = mock_wait

    with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
        with caplog.at_level(logging.DEBUG):
            events = [ev async for ev in agy_service.stream_message([], "hello")]
    assert any(ev.get("text") == "Hi" for ev in events)
    assert any(ev.get("type") == "done" for ev in events)

    # 3. Stream ending without result event falls back to accumulated done event
    mock_lines_no_result = [
        b'{"event":"step_update","step_update":{"text_delta":"Only delta"}}\n'
    ]
    mock_proc_no_result = MagicMock()
    mock_proc_no_result.returncode = 0
    async def mock_readline_no_result():
        if mock_lines_no_result:
            return mock_lines_no_result.pop(0)
        return b''
    mock_proc_no_result.stdout.readline = mock_readline_no_result
    mock_proc_no_result.stderr.read = MagicMock(return_value=b'')
    mock_proc_no_result.wait = mock_wait

    with patch("asyncio.create_subprocess_exec", return_value=mock_proc_no_result):
        events = [ev async for ev in agy_service.stream_message([], "hello")]
    done_events = [ev for ev in events if ev.get("type") == "done"]
    assert len(done_events) == 1
    assert done_events[0]["reply"] == "Only delta"


@pytest.mark.asyncio
async def test_generate_chat_icon_invalid_svg_logged(agy_service, tmp_path, caplog):
    import logging
    import os

    target_path = str(tmp_path / "invalid_icon.svg")
    mock_process = AsyncMock()
    mock_process.communicate.return_value = (b"I am not an SVG format", b"")
    mock_process.returncode = 0

    with patch("asyncio.create_subprocess_exec", return_value=mock_process):
        with caplog.at_level(logging.WARNING):
            await agy_service.generate_chat_icon("Test Title", target_path)

    assert not os.path.exists(target_path)
    assert "Failed to extract valid SVG" in caplog.text


def test_agy_client_facade_alias():
    from app.agy_client import AgyClient, agy_client
    assert AgyClient is AGYService
    assert agy_client is not None


def _make_stream_proc(stdout_lines, stderr_bytes=b"", returncode=0, pid=4242):
    proc = MagicMock()
    proc.returncode = returncode
    proc.pid = pid
    lines = list(stdout_lines)

    async def _readline():
        if lines:
            return lines.pop(0)
        return b""

    proc.stdout.readline = _readline
    proc.stderr.read = AsyncMock(return_value=stderr_bytes)
    proc.wait = AsyncMock(return_value=returncode)
    return proc


@pytest.mark.asyncio
async def test_stream_message_logs_sanitized_cmd_and_metadata_at_info(agy_service, caplog):
    import logging
    secret_prompt = "SUPER_SECRET_USER_PROMPT_98765"
    proc = _make_stream_proc(
        [
            b'{"event":"step_update","step_update":{"text_delta":"Hello"}}\n',
            b'{"event":"result","result":{"response":"Hello"}}\n',
        ],
        returncode=0,
        pid=7777,
    )

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        with caplog.at_level(logging.INFO, logger="app.services.agy_service"):
            events = [
                ev
                async for ev in agy_service.stream_message(
                    [],
                    secret_prompt,
                    conversation_id="conv_abc",
                    model="gemini-3.8-flash",
                    thinking_effort="medium",
                )
            ]

    assert any(ev.get("type") == "done" and ev.get("reply") == "Hello" for ev in events)
    assert secret_prompt not in caplog.text
    assert "model=gemini-3.8-flash" in caplog.text
    assert "conv=conv_abc" in caplog.text
    assert "prompt_len=" in caplog.text
    assert "7777" in caplog.text
    assert "deltas=1" in caplog.text
    assert "reply_len=5" in caplog.text


@pytest.mark.asyncio
async def test_stream_message_drains_stderr_and_logs_warning_on_exit_zero(agy_service, caplog):
    import logging
    proc = _make_stream_proc(
        [
            b'{"event":"step_update","step_update":{"text_delta":"OK"}}\n',
            b'{"event":"result","result":{"response":"OK"}}\n',
        ],
        stderr_bytes=b"deprecation notice from agy",
        returncode=0,
    )

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        with caplog.at_level(logging.WARNING, logger="app.services.agy_service"):
            events = [ev async for ev in agy_service.stream_message([], "hello")]

    assert any(ev.get("type") == "done" and ev.get("reply") == "OK" for ev in events)
    assert any(
        r.levelno == logging.WARNING and "deprecation notice from agy" in r.message
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_stream_message_empty_reply_exit_zero_emits_error_and_logs(agy_service, caplog):
    import logging
    proc = _make_stream_proc(
        [b'{"event":"telemetry","data":{"ok":true}}\n'],
        stderr_bytes=b"auth expired",
        returncode=0,
    )

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        with caplog.at_level(logging.ERROR, logger="app.services.agy_service"):
            events = [ev async for ev in agy_service.stream_message([], "hello")]

    assert not any(ev.get("type") == "done" for ev in events)
    error_events = [ev for ev in events if ev.get("type") == "error"]
    assert len(error_events) == 1
    assert any(
        r.levelno >= logging.ERROR and "telemetry" in r.message and "auth expired" in r.message
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_stream_message_json_error_event_emits_error_and_logs(agy_service, caplog):
    import logging
    proc = _make_stream_proc(
        [b'{"event":"error","error":{"message":"Quota exceeded"}}\n'],
        returncode=0,
    )

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        with caplog.at_level(logging.ERROR, logger="app.services.agy_service"):
            events = [ev async for ev in agy_service.stream_message([], "hello")]

    assert not any(ev.get("type") == "done" for ev in events)
    error_events = [ev for ev in events if ev.get("type") == "error"]
    assert len(error_events) == 1
    assert "Quota exceeded" in caplog.text


@pytest.mark.asyncio
async def test_stream_message_nonzero_exit_after_partial_deltas_emits_error(agy_service, caplog):
    import logging
    proc = _make_stream_proc(
        [b'{"event":"step_update","step_update":{"text_delta":"Partial"}}\n'],
        stderr_bytes=b"segfault in worker",
        returncode=1,
    )

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        with caplog.at_level(logging.ERROR, logger="app.services.agy_service"):
            events = [ev async for ev in agy_service.stream_message([], "hello")]

    assert any(ev.get("type") == "delta" and ev.get("text") == "Partial" for ev in events)
    assert not any(ev.get("type") == "done" for ev in events)
    assert events[-1].get("type") == "error"
    assert "segfault in worker" in caplog.text


@pytest.mark.asyncio
async def test_stream_message_non_json_stdout_logged_at_warning(agy_service, caplog):
    import logging
    proc = _make_stream_proc(
        [b"Fatal CLI panic on stdout\n"],
        returncode=1,
    )

    with patch("asyncio.create_subprocess_exec", return_value=proc):
        with caplog.at_level(logging.WARNING, logger="app.services.agy_service"):
            events = [ev async for ev in agy_service.stream_message([], "hello")]

    assert events[-1].get("type") == "error"
    assert any(
        r.levelno >= logging.WARNING and "Fatal CLI panic on stdout" in r.message
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_process_message_empty_stdout_logs_warning(agy_service, tmp_path, caplog):
    import logging
    mock_process = AsyncMock()
    mock_process.communicate = AsyncMock(return_value=(b"", b""))
    mock_process.returncode = 0
    mock_process.pid = 5555

    with patch("asyncio.create_subprocess_exec", return_value=mock_process):
        with caplog.at_level(logging.WARNING, logger="app.services.agy_service"):
            res = await agy_service.process_message([], "hello", cwd=str(tmp_path))

    assert res["reply"] == ""
    assert any(
        r.levelno == logging.WARNING and "empty" in r.message.lower()
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_drain_stderr_bounds_memory_on_stream_reader():
    import asyncio
    from app.services.agy_service import _drain_stderr

    reader = asyncio.StreamReader()
    payload = b"x" * (100 * 1024)  # 100 KB > 64 KB cap
    reader.feed_data(payload)
    reader.feed_eof()

    captured = await _drain_stderr(reader)
    assert len(captured) <= 65536
    assert reader.at_eof()


@pytest.mark.asyncio
async def test_agy_icon_and_catalog_log_enriched_metadata(agy_service, tmp_path, caplog):
    import logging
    from app.core.config import MODEL_CATALOG

    # 1. get_model_catalog logs sanitized command, PID, duration, and exit-0 stderr warning
    cat_proc = AsyncMock()
    cat_proc.communicate = AsyncMock(return_value=(b"  test-custom-model-medium  Custom Flash\n", b"catalog warning"))
    cat_proc.returncode = 0
    cat_proc.pid = 8181

    with patch.dict(MODEL_CATALOG, dict(MODEL_CATALOG), clear=True):
        with patch("asyncio.create_subprocess_exec", return_value=cat_proc):
            with caplog.at_level(logging.INFO, logger="app.services.agy_service"):
                await agy_service.get_model_catalog(force_refresh=True)

    assert "8181" in caplog.text
    assert "catalog warning" in caplog.text

    # 2. generate_chat_icon logs PID, prompt_len, and exit-0 stderr warning
    caplog.clear()
    icon_proc = AsyncMock()
    icon_proc.communicate = AsyncMock(return_value=(b"<svg><rect/></svg>", b"icon stderr note"))
    icon_proc.returncode = 0
    icon_proc.pid = 9292

    with patch("asyncio.create_subprocess_exec", return_value=icon_proc):
        with caplog.at_level(logging.INFO, logger="app.services.agy_service"):
            await agy_service.generate_chat_icon("Icon Test", str(tmp_path / "icon.svg"))

    assert "9292" in caplog.text
    assert "prompt_len=" in caplog.text
    assert "icon stderr note" in caplog.text



