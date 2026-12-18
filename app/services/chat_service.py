import os
import json
import uuid
import asyncio
import logging
from collections import defaultdict
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional, AsyncGenerator, Tuple, Set

from app.logging_config import get_request_id, set_log_context, reset_log_context
from app.core.formatters import format_local_links
from app.core.tasks import supervisor, fire_and_forget
from app.services.storage_service import StorageService, storage_service as default_storage_service
from app.services.session_service import SessionService, session_service as default_session_service
from app.services.agy_service import AGYService, agy_service as default_agy_service

# Alias for backwards compatibility with tests
agy_client = default_agy_service

logger = logging.getLogger(__name__)

class ChatService:
    def __init__(
        self,
        storage_service: StorageService = default_storage_service,
        session_service: SessionService = default_session_service,
        agy_service: AGYService = default_agy_service
    ):
        self.storage_service = storage_service
        self.session_service = session_service
        self.agy_service = agy_service
        self._session_turn_locks: Dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._active_or_queued_count: Dict[str, int] = defaultdict(int)
        self._cancelled_messages: Dict[str, Set[str]] = defaultdict(set)
        self._cancel_events: Dict[Tuple[str, str], asyncio.Event] = {}

    def get_queued_count(self, session_id: str) -> int:
        return max(0, self._active_or_queued_count[session_id] - 1)

    @staticmethod
    def _format_user_error_message() -> str:
        req_id = get_request_id()
        if req_id:
            return (
                f"Streaming-Fehler: Die Antwort konnte nicht erzeugt werden "
                f"(Referenz: req={req_id}). Bitte prüfe die Server-Logs."
            )
        return "Streaming-Fehler: Die Antwort konnte nicht erzeugt werden. Bitte prüfe die Server-Logs."

    async def cancel_queued_message(self, username: str, session_id: str, message_id: str) -> bool:
        # Remove from persistent session storage
        removed = await self.session_service.remove_queued_message(username, session_id, message_id)
        if removed:
            self._cancelled_messages[session_id].add(message_id)
            cancel_ev = self._cancel_events.get((session_id, message_id))
            if cancel_ev:
                cancel_ev.set()
            logger.info("Removed queued message %s from session %s for user '%s'", message_id, session_id, username)
            return True

        return False

    @property
    def _agy(self):
        import sys
        main_mod = sys.modules.get("app.main")
        if main_mod and hasattr(main_mod, "agy_client"):
            from unittest.mock import MagicMock, AsyncMock
            if isinstance(main_mod.agy_client, (MagicMock, AsyncMock)):
                return main_mod.agy_client
        return self.agy_service

    def format_display_message(self, message: str, num_images: int, num_docs: int) -> str:
        if num_images > 0 and num_docs > 0:
            tag = f"[{num_images} Bild(er), {num_docs} Datei(en) angehängt]"
            return f"{message} {tag}".strip() if message else f"[{num_images} Bild(er), {num_docs} Datei(en) gesendet]"
        elif num_images > 0:
            tag = f"[{num_images} Bild(er) angehängt]"
            return f"{message} {tag}".strip() if message else f"[{num_images} Bild(er) gesendet]"
        elif num_docs > 0:
            tag = f"[{num_docs} Datei(en) angehängt]"
            return f"{message} {tag}".strip() if message else f"[{num_docs} Datei(en) gesendet]"
        return message

    def _build_session_system_prompt(self, username: str, session_id: str, settings: dict, location: Optional[str] = None) -> Tuple[str, str]:
        user_data_dir = os.path.abspath(os.path.join(self.storage_service.data_dir, username, "sessions", session_id, "data"))
        os.makedirs(user_data_dir, exist_ok=True)

        technical_prompt = (
            f"TECHNISCHE VORAUSSETZUNG: Dein persistentes Datenverzeichnis lautet: {user_data_dir}\n"
            "Speichere und lese generierte Dateien IMMER in diesem absoluten Verzeichnis. "
            "Verwende in generierten Skripten (z.B. Python) zwingend diesen absoluten Pfad. "
            "Erstelle für alle generierten Dateien einen Markdown-Link in der Antwort. "
            "Nutze als Link-Ziel AUSSCHLIESSLICH den reinen Dateinamen ohne Pfade (z.B. `[datei.ext](datei.ext)`). "
            "Setze kein Leerzeichen zwischen die eckigen und runden Klammern. "
            "Gib niemals Platzhalter, Beispiele oder Formatierungshinweise in deiner Antwort an den Nutzer aus."
        )

        include_gps = settings.get("include_gps", False)
        if include_gps and location:
            technical_prompt += f"\n\nStandort des Nutzers: {location}"

        session_prompt = settings.get("prompt", "")
        combined_prompt = f"{technical_prompt}\n\n{session_prompt}".strip() if session_prompt else technical_prompt
        return combined_prompt, user_data_dir

    async def _handle_first_message_title(self, username: str, session_id: str, is_first_message: bool, message: str, valid_uploads: list):
        if is_first_message:
            auto_title = message[:30].strip() if message else (
                f"{len(valid_uploads)} Datei(en)" if valid_uploads else "Neuer Chat"
            )
            if not auto_title:
                auto_title = "Neuer Chat"
            await self.session_service.update_session_title(username, session_id, auto_title)

    async def _prepare_chat_turn(
        self,
        username: str,
        session_id: str,
        message: str,
        location: str = "",
        valid_uploads: list = None,
        image_paths: list = None,
        image_urls: list = None,
        images_data: list = None,
        files_data: list = None,
        attachments: list = None,
        display_msg: str = None,
        message_id: str = None,
        already_saved: bool = False,
        is_queued: bool = False
    ) -> dict:
        valid_uploads = valid_uploads or []
        image_paths = image_paths or []
        image_urls = image_urls or []
        images_data = images_data or []
        files_data = files_data or []
        attachments = attachments or []

        if display_msg is None:
            num_images = sum(1 for f in files_data if f.get("is_image"))
            num_docs = sum(1 for f in files_data if not f.get("is_image"))
            display_msg = self.format_display_message(message, num_images, num_docs)

        if not message_id:
            message_id = uuid.uuid4().hex

        # Save user message if not already saved
        if not already_saved:
            user_msg_data = {
                "id": message_id,
                "text": display_msg,
                "is_user": True,
                "image_urls": image_urls,
                "images": images_data if images_data else None,
                "files": files_data if files_data else None,
                "timestamp": datetime.now(timezone.utc).isoformat()
            }
            if is_queued:
                user_msg_data["status"] = "queued"
            await self.session_service.save_session_message(username, session_id, user_msg_data)

        # Get existing history to construct context for agy
        full_history = await self.session_service.get_session_history(username, session_id)
        if message_id:
            target_idx = next((i for i, m in enumerate(full_history) if m.get("id") == message_id), len(full_history))
            history = [m for m in full_history[:target_idx] if m.get("status") != "queued"]
        elif is_queued:
            history = [m for m in full_history if m.get("status") != "queued"]
        else:
            history = [m for m in full_history[:-1] if m.get("status") != "queued"]

        is_first_message = len(history) == 0

        # Auto-title on first message
        if not is_queued:
            await self._handle_first_message_title(username, session_id, is_first_message, message, valid_uploads)

        # Settings
        settings = await self.session_service.get_session_settings(username, session_id)
        system_prompt, cwd = self._build_session_system_prompt(username, session_id, settings, location)
        model = settings.get("model")
        thinking_effort = settings.get("thinking_effort")

        stored_conv_id = await self.session_service.get_session_conversation_id(username, session_id)
        has_conv_exists = hasattr(self._agy, "conversation_exists")

        if stored_conv_id:
            if not has_conv_exists or self._agy.conversation_exists(stored_conv_id):
                logger.info("[CONVERSATION RESUMING] Resuming agy conversation '%s' for session %s (user '%s').", stored_conv_id, session_id, username)
                conversation_id = stored_conv_id
            else:
                logger.warning("[CONVERSATION FALLBACK] Stored agy conversation '%s' not found locally for session %s (user '%s'). Triggering re-seeding with full history (%d messages).", stored_conv_id, session_id, username, len(history))
                conversation_id = None
        elif history:
            logger.info("[CONVERSATION SEEDING] Initiating one-time history seeding for session %s (%d messages) for user '%s'.", session_id, len(history), username)
            conversation_id = None
        else:
            logger.info("Starting brand new agy conversation for session %s (user '%s').", session_id, username)
            conversation_id = None

        return {
            "history": history,
            "is_first_message": is_first_message,
            "system_prompt": system_prompt,
            "cwd": cwd,
            "conversation_id": conversation_id,
            "stored_conv_id": stored_conv_id,
            "model": model,
            "thinking_effort": thinking_effort,
        }

    async def _finalize_chat_turn(
        self,
        username: str,
        session_id: str,
        raw_reply: str,
        cwd: str,
        is_first_message: bool,
        user_message: str
    ) -> dict:
        ai_reply = format_local_links(raw_reply, username, session_id, user_data_dir=cwd).strip()
        timestamp = datetime.now(timezone.utc).isoformat()
        ai_msg_data = {
            "text": ai_reply,
            "is_user": False,
            "timestamp": timestamp
        }
        await self.session_service.save_session_message(username, session_id, ai_msg_data)

        if is_first_message:
            target_path = self.storage_service.get_session_icon_target_path(username, session_id)
            title = await self.session_service.get_session_title(username, session_id)
            fire_and_forget(self._agy.generate_chat_icon(
                title=title or "Neuer Chat",
                output_path=target_path,
                user_context=user_message[:600],
                ai_context=ai_reply[:600]
            ))

        return {
            "reply": ai_reply,
            "timestamp": timestamp
        }

    async def process_chat(
        self,
        username: str,
        session_id: str,
        message: str,
        location: str = "",
        valid_uploads: list = None,
        image_paths: list = None,
        image_urls: list = None,
        images_data: list = None,
        files_data: list = None,
        attachments: list = None,
        display_msg: str = None,
        message_id: str = None
    ) -> dict:
        if not message_id:
            message_id = uuid.uuid4().hex

        ctx_tokens = set_log_context(username=username, session_id=session_id)

        turn_lock = self._session_turn_locks[session_id]
        is_queued = self._active_or_queued_count[session_id] > 0
        self._active_or_queued_count[session_id] += 1
        supervisor.register_session(username, session_id, turn_id=message_id)

        try:
            if is_queued:
                await self._prepare_chat_turn(
                    username=username,
                    session_id=session_id,
                    message=message,
                    location=location,
                    valid_uploads=valid_uploads,
                    image_paths=image_paths,
                    image_urls=image_urls,
                    images_data=images_data,
                    files_data=files_data,
                    attachments=attachments,
                    display_msg=display_msg,
                    message_id=message_id,
                    already_saved=False,
                    is_queued=True
                )
                await turn_lock.acquire()
                if message_id in self._cancelled_messages[session_id]:
                    return {"reply": "", "context_truncated": False, "timestamp": datetime.now(timezone.utc).isoformat()}
                await self.session_service.activate_queued_message(username, session_id, message_id)
                prep = await self._prepare_chat_turn(
                    username=username,
                    session_id=session_id,
                    message=message,
                    location=location,
                    valid_uploads=valid_uploads,
                    image_paths=image_paths,
                    image_urls=image_urls,
                    images_data=images_data,
                    files_data=files_data,
                    attachments=attachments,
                    display_msg=display_msg,
                    message_id=message_id,
                    already_saved=True,
                    is_queued=False
                )
            else:
                await turn_lock.acquire()
                prep = await self._prepare_chat_turn(
                    username=username,
                    session_id=session_id,
                    message=message,
                    location=location,
                    valid_uploads=valid_uploads,
                    image_paths=image_paths,
                    image_urls=image_urls,
                    images_data=images_data,
                    files_data=files_data,
                    attachments=attachments,
                    display_msg=display_msg,
                    message_id=message_id,
                    already_saved=False,
                    is_queued=False
                )

            result = await self._agy.process_message(
                context_messages=prep["history"],
                new_message=message,
                image_paths=image_paths or [],
                attachments=attachments or [],
                system_prompt=prep["system_prompt"],
                cwd=prep["cwd"],
                conversation_id=prep["conversation_id"],
                model=prep["model"],
                thinking_effort=prep["thinking_effort"]
            )

            finalized = await self._finalize_chat_turn(
                username=username,
                session_id=session_id,
                raw_reply=result.get("reply", ""),
                cwd=prep["cwd"],
                is_first_message=prep["is_first_message"],
                user_message=message
            )

            return {
                "reply": finalized["reply"],
                "context_truncated": result.get("context_truncated", False),
                "timestamp": finalized["timestamp"]
            }
        finally:
            if turn_lock.locked():
                try:
                    turn_lock.release()
                except RuntimeError as lock_err:
                    logger.debug("Turn lock already released for session %s: %s", session_id, lock_err)
            self._active_or_queued_count[session_id] = max(0, self._active_or_queued_count[session_id] - 1)
            supervisor.unregister_session(username, session_id, turn_id=message_id)

    async def stream_chat_generator(
        self,
        username: str,
        session_id: str,
        message: str,
        location: str = "",
        valid_uploads: list = None,
        image_paths: list = None,
        image_urls: list = None,
        images_data: list = None,
        files_data: list = None,
        attachments: list = None,
        display_msg: str = None,
        message_id: str = None
    ) -> AsyncGenerator[str, None]:
        if not message_id:
            message_id = uuid.uuid4().hex

        ctx_tokens = set_log_context(username=username, session_id=session_id)

        turn_lock = self._session_turn_locks[session_id]
        lock_acquire_task = asyncio.create_task(turn_lock.acquire())
        cancel_event = asyncio.Event()
        self._cancel_events[(session_id, message_id)] = cancel_event

        is_queued = self._active_or_queued_count[session_id] > 0
        self._active_or_queued_count[session_id] += 1

        supervisor.register_session(username, session_id, turn_id=message_id)

        queue = asyncio.Queue()

        # Save user message immediately in persistent history in strict arrival order
        prep_task = supervisor.create_task(self._prepare_chat_turn(
            username=username,
            session_id=session_id,
            message=message,
            location=location,
            valid_uploads=valid_uploads,
            image_paths=image_paths,
            image_urls=image_urls,
            images_data=images_data,
            files_data=files_data,
            attachments=attachments,
            display_msg=display_msg,
            message_id=message_id,
            already_saved=False,
            is_queued=is_queued
        ))

        async def background_stream_consumer():
            full_raw_reply = ""
            done_saved = False
            lock_acquired = False
            try:
                try:
                    await prep_task
                except BaseException as e:
                    logger.error(
                        "Preparation failed for session %s (turn %s): %s",
                        session_id,
                        message_id,
                        e,
                        exc_info=True,
                    )
                    await queue.put({"type": "error", "error": self._format_user_error_message()})
                    lock_acquire_task.cancel()
                    return

                if is_queued:
                    cancel_task = asyncio.create_task(cancel_event.wait())
                    done_tasks, pending = await asyncio.wait(
                        [lock_acquire_task, cancel_task],
                        return_when=asyncio.FIRST_COMPLETED
                    )
                    for p in pending:
                        p.cancel()

                    if cancel_task in done_tasks or message_id in self._cancelled_messages[session_id]:
                        if lock_acquire_task in done_tasks:
                            turn_lock.release()
                        logger.info("Queued turn %s was cancelled before execution.", message_id)
                        return

                    lock_acquired = True

                    if message_id in self._cancelled_messages[session_id]:
                        return

                    await self.session_service.activate_queued_message(username, session_id, message_id)
                    await queue.put({"type": "processing", "message_id": message_id})

                    prep = await self._prepare_chat_turn(
                        username=username,
                        session_id=session_id,
                        message=message,
                        location=location,
                        valid_uploads=valid_uploads,
                        image_paths=image_paths,
                        image_urls=image_urls,
                        images_data=images_data,
                        files_data=files_data,
                        attachments=attachments,
                        display_msg=display_msg,
                        message_id=message_id,
                        already_saved=True,
                        is_queued=False
                    )
                else:
                    await lock_acquire_task
                    lock_acquired = True
                    prep = await prep_task

                current_conv_id = prep["conversation_id"]
                async for event in self._agy.stream_message(
                    context_messages=prep["history"],
                    new_message=message,
                    image_paths=image_paths or [],
                    attachments=attachments or [],
                    system_prompt=prep["system_prompt"],
                    cwd=prep["cwd"],
                    conversation_id=prep["conversation_id"],
                    model=prep["model"],
                    thinking_effort=prep["thinking_effort"]
                ):
                    event_type = event.get("type")
                    if event_type == "init":
                        new_conv_id = event.get("conversation_id")
                        if new_conv_id and new_conv_id != current_conv_id:
                            current_conv_id = new_conv_id
                            prefix = "[CONVERSATION SEEDING] Captured new agy conversation" if not prep["stored_conv_id"] else "Captured updated agy conversation"
                            logger.info("%s '%s' for session %s (user '%s'). Persisting to session storage.", prefix, new_conv_id, session_id, username)
                            await self.session_service.set_session_conversation_id(username, session_id, new_conv_id)
                    elif event_type == "delta":
                        text_chunk = event.get("text", "")
                        full_raw_reply += text_chunk
                        await queue.put({"type": "delta", "text": text_chunk})
                    elif event_type == "error":
                        err_detail = event.get("error", "Unknown agy stream error")
                        logger.error(
                            "Stream error from agy for session %s (turn %s): %s",
                            session_id,
                            message_id,
                            err_detail,
                        )
                        done_saved = True
                        await queue.put({"type": "error", "error": self._format_user_error_message()})
                        break
                    elif event_type == "done":
                        raw_reply = event.get("reply", full_raw_reply)
                        finalized = await self._finalize_chat_turn(
                            username=username,
                            session_id=session_id,
                            raw_reply=raw_reply,
                            cwd=prep["cwd"],
                            is_first_message=prep["is_first_message"],
                            user_message=message
                        )
                        done_saved = True
                        await queue.put({
                            "type": "done",
                            "reply": finalized["reply"],
                            "context_truncated": event.get("context_truncated", False),
                            "timestamp": finalized["timestamp"]
                        })
                        break

                if not done_saved:
                    finalized = await self._finalize_chat_turn(
                        username=username,
                        session_id=session_id,
                        raw_reply=full_raw_reply,
                        cwd=prep["cwd"],
                        is_first_message=prep["is_first_message"],
                        user_message=message
                    )
                    await queue.put({
                        "type": "done",
                        "reply": finalized["reply"],
                        "context_truncated": False,
                        "timestamp": finalized["timestamp"]
                    })
            except Exception as e:
                logger.error(f"Error in background_stream_consumer for session {session_id}: {e}", exc_info=True)
                await queue.put({"type": "error", "error": self._format_user_error_message()})
            finally:
                if lock_acquired:
                    try:
                        turn_lock.release()
                    except RuntimeError as lock_err:
                        logger.debug("Turn lock already released in stream consumer for session %s: %s", session_id, lock_err)
                else:
                    lock_acquire_task.cancel()
                self._active_or_queued_count[session_id] = max(0, self._active_or_queued_count[session_id] - 1)
                self._cancel_events.pop((session_id, message_id), None)
                self._cancelled_messages[session_id].discard(message_id)
                await queue.put(None)
                supervisor.unregister_session(username, session_id, turn_id=message_id)

        # Run consumer in supervisor background task shielded against client disconnect
        consumer_task = supervisor.create_task(background_stream_consumer())

        try:
            try:
                await asyncio.shield(prep_task)
            except asyncio.CancelledError:
                raise
            except BaseException:
                supervisor.unregister_session(username, session_id, turn_id=message_id)
                err_payload = json.dumps(
                    {"type": "error", "error": self._format_user_error_message()},
                    ensure_ascii=False,
                )
                yield f"event: error\ndata: {err_payload}\n\n"
                return

            if is_queued:
                await queue.put({"type": "queued", "message_id": message_id})

            while True:
                item = await queue.get()
                if item is None:
                    break
                event_type = item.get("type", "message")
                payload = json.dumps(item, ensure_ascii=False)
                yield f"event: {event_type}\ndata: {payload}\n\n"
        except asyncio.CancelledError:
            logger.info(f"SSE client disconnected for session {session_id} (user '{username}'). Task continues in background.")
            raise
        finally:
            try:
                reset_log_context(ctx_tokens)
            except ValueError:
                pass



# Global instance
chat_service = ChatService()
