from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import httpx

logger = logging.getLogger(__name__)


class TelegramNotifier:
    """Best-effort Telegram delivery kept off the paper-trading hot path."""

    def __init__(
        self,
        *,
        enabled: bool,
        bot_token: str | None,
        chat_id: str | None,
        api_base_url: str = "https://api.telegram.org",
        timeout_seconds: float = 8,
        poll_seconds: float = 3,
        command_handler: Callable[[str], Awaitable[str | list[str]]] | None = None,
    ) -> None:
        self.enabled = bool(enabled and bot_token and chat_id)
        self._configured = bool(bot_token and chat_id)
        self._url = (
            f"{api_base_url.rstrip('/')}/bot{bot_token}/sendMessage"
            if bot_token
            else ""
        )
        self._chat_id = chat_id
        self._poll_seconds = poll_seconds
        self._command_handler = command_handler
        self._get_updates_url = (
            f"{api_base_url.rstrip('/')}/bot{bot_token}/getUpdates"
            if bot_token
            else ""
        )
        self._client = httpx.AsyncClient(timeout=timeout_seconds)
        self._queue: asyncio.Queue[tuple[str, dict[str, object] | None]] = (
            asyncio.Queue(maxsize=256)
        )
        self._task: asyncio.Task[None] | None = None
        self._poll_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is None and self.enabled:
            self._task = asyncio.create_task(
                self._run(), name="weather-telegram-notifier"
            )
            if self._command_handler is not None:
                self._poll_task = asyncio.create_task(
                    self._poll_commands(), name="weather-telegram-commands"
                )
        elif not self.enabled and self._configured:
            logger.warning("Telegram notifications disabled by configuration")
        elif not self.enabled:
            logger.info("Telegram notifications not configured")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
        await self._client.aclose()

    def notify(
        self, message: str, *, reply_markup: dict[str, object] | None = None
    ) -> None:
        """Queue a message without waiting on Telegram or blocking trading."""

        if not self.enabled:
            return
        try:
            self._queue.put_nowait((message, reply_markup))
        except asyncio.QueueFull:
            logger.warning("Telegram notification queue full; dropping message")

    async def _run(self) -> None:
        while True:
            message, reply_markup = await self._queue.get()
            try:
                await self._send(message, reply_markup=reply_markup)
            except asyncio.CancelledError:
                raise
            except Exception:
                # A notification outage must never affect paper decisions.
                logger.exception("Telegram notification failed")
            finally:
                self._queue.task_done()

    async def _send(
        self, message: str, *, reply_markup: dict[str, object] | None = None
    ) -> None:
        payload: dict[str, object] = {
            "chat_id": self._chat_id,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        response = await self._client.post(
            self._url,
            json=payload,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            raise RuntimeError("Telegram API returned an unsuccessful response")

    async def _poll_commands(self) -> None:
        offset: int | None = None
        while True:
            try:
                params: dict[str, str | int] = {
                    "timeout": 1,
                    "allowed_updates": '["message"]',
                }
                if offset is not None:
                    params["offset"] = offset
                response = await self._client.get(self._get_updates_url, params=params)
                response.raise_for_status()
                payload = response.json()
                updates = payload.get("result", []) if isinstance(payload, dict) else []
                if not isinstance(updates, list):
                    raise RuntimeError("Telegram updates response is invalid")
                for update in updates:
                    if not isinstance(update, dict):
                        continue
                    update_id = update.get("update_id")
                    if isinstance(update_id, int):
                        offset = update_id + 1
                    message = update.get("message")
                    if not isinstance(message, dict):
                        continue
                    chat = message.get("chat")
                    text = message.get("text")
                    if (
                        not isinstance(chat, dict)
                        or str(chat.get("id")) != str(self._chat_id)
                        or not isinstance(text, str)
                        or not text.startswith("/")
                    ):
                        continue
                    handler = self._command_handler
                    if handler is None:
                        continue
                    reply = await handler(text)
                    # A list means the reply already exceeded Telegram's
                    # per-message limit and was split at safe boundaries; the
                    # keyboard only needs to ride on the final part.
                    chunks = reply if isinstance(reply, list) else [reply]
                    for chunk_index, chunk in enumerate(chunks):
                        self.notify(
                            chunk,
                            reply_markup=(
                                self._menu_markup()
                                if chunk_index == len(chunks) - 1
                                else None
                            ),
                        )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Telegram command polling failed")
                await asyncio.sleep(self._poll_seconds)
            else:
                await asyncio.sleep(self._poll_seconds)

    @staticmethod
    def _menu_markup() -> dict[str, object]:
        return {
            "keyboard": [
                [{"text": "/estado"}, {"text": "/diagnostico"}],
                [{"text": "/posiciones"}, {"text": "/ordenes"}],
                [{"text": "/rendimiento"}, {"text": "/hoy"}],
                [{"text": "/pausar"}, {"text": "/reanudar"}],
                [{"text": "/porque"}, {"text": "/ayuda"}],
            ],
            "resize_keyboard": True,
            "is_persistent": True,
            "one_time_keyboard": False,
        }
