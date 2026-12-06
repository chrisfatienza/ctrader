"""cTrader's documented JSON WebSocket protocol; no browser-side broker secrets."""
import asyncio
import contextlib
import json
import re
import ssl
import time
import uuid
from collections.abc import Callable

from websockets.asyncio.client import connect

from .errors import APIError, BrokerError, BrokerTimeout, ConnectionLost


class CTraderConnection:
    def __init__(self, settings, *, dial=connect):
        self.settings, self._dial = settings, dial
        self.ws = None
        self.generation = 0
        self._connect_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        self._last_send, self._last_history = 0.0, 0.0
        self._pending = {}
        self._reader_task = self._heartbeat_task = None
        self.listeners: set[Callable[[dict], None]] = set()

    @property
    def connected(self):
        return self.ws is not None and self._reader_task is not None and not self._reader_task.done()

    async def ensure_connected(self):
        async with self._connect_lock:
            if self.connected:
                return
            try:
                self.ws = await self._dial(
                    self.settings.websocket_url, ssl=ssl.create_default_context(),
                    open_timeout=10, ping_interval=20, max_size=16 * 1024 * 1024, max_queue=128, proxy=None,
                )
                self.generation += 1
                self._reader_task = asyncio.create_task(self._read(self.ws))
                await self._request_connected(2100, {"clientId": self.settings.client_id,
                                                    "clientSecret": self.settings.client_secret}, {2101})
                self._heartbeat_task = asyncio.create_task(self._heartbeat(self.ws))
            except BaseException as exc:
                await self.close()
                if isinstance(exc, (APIError, asyncio.CancelledError)):
                    raise
                raise ConnectionLost() from None

    async def request(self, payload_type: int, payload: dict, expected: set[int], *,
                      message_id: str | None = None, historical=False, reconnect=True):
        if reconnect:
            await self.ensure_connected()
        elif not self.connected:
            raise ConnectionLost()
        return await self._request_connected(payload_type, payload, expected, message_id, historical)

    async def _request_connected(self, payload_type, payload, expected, message_id=None, historical=False):
        if len(self._pending) >= 64:
            raise APIError(429, "CONNECTOR_BUSY", "Too many requests are waiting for cTrader.")
        message_id = message_id or str(uuid.uuid4())
        if message_id in self._pending:
            raise APIError(409, "DUPLICATE_MESSAGE", "Message is already in flight.")
        future = asyncio.get_running_loop().create_future()
        self._pending[message_id] = (future, expected)
        try:
            await self._send({"clientMsgId": message_id, "payloadType": payload_type, "payload": payload}, historical)
            return await asyncio.wait_for(future, timeout=self.settings.request_timeout)
        except TimeoutError:
            raise BrokerTimeout() from None
        finally:
            self._pending.pop(message_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()  # Retrieve exceptions even if sending failed concurrently.

    async def _send(self, message: dict, historical=False):
        async with self._send_lock:
            if self.ws is None:
                raise ConnectionLost()
            # Conservative pacing: <34 total requests/s and <=4 history requests/s.
            delay = max(0, self._last_send + 0.031 - time.monotonic(),
                        self._last_history + 0.26 - time.monotonic() if historical else 0)
            if delay:
                await asyncio.sleep(delay)
            if self.ws is None:
                raise ConnectionLost()
            self._last_send = time.monotonic()
            if historical:
                self._last_history = self._last_send
            try:
                await asyncio.wait_for(self.ws.send(json.dumps(message, allow_nan=False)), self.settings.request_timeout)
            except (TimeoutError, OSError):
                raise ConnectionLost() from None
            except asyncio.CancelledError:
                raise
            except Exception:
                raise ConnectionLost() from None

    async def _read(self, websocket):
        try:
            async for frame in websocket:
                event = json.loads(frame)
                event_type = int(event["payloadType"])
                payload = event.get("payload", {})
                message_id = event.get("clientMsgId")
                for listener in tuple(self.listeners):
                    listener(event)
                pending = self._pending.get(message_id)
                if pending:
                    future, expected = pending
                    if not future.done():
                        if event_type in {50, 2142, 2132}:
                            code = str(payload.get("errorCode", "BROKER_ERROR"))
                            code = code if re.fullmatch(r"[A-Za-z0-9_]{1,64}", code) else "BROKER_ERROR"
                            future.set_exception(BrokerError(code))
                        elif event_type in expected:
                            future.set_result(payload)
                if event_type in {2147, 2148, 2164}:
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            pass  # Surface a sanitized disconnection; never print raw frames or credentials.
        finally:
            if self.ws is websocket:
                self.ws = None
                self._fail_pending()
                self._notify_disconnected()
                if self._heartbeat_task:
                    self._heartbeat_task.cancel()
            with contextlib.suppress(Exception):
                await websocket.close()

    def _fail_pending(self):
        for future, _ in tuple(self._pending.values()):
            if not future.done():
                future.set_exception(ConnectionLost())

    def _notify_disconnected(self):
        for listener in tuple(self.listeners):
            listener({"payloadType": -1, "payload": {}})

    async def _heartbeat(self, websocket):
        try:
            while self.ws is websocket:
                await asyncio.sleep(10)
                await self._send({"payloadType": 51, "payload": {}})
        except asyncio.CancelledError:
            raise
        except Exception:
            await self.close()

    async def close(self):
        websocket, self.ws = self.ws, None
        tasks = [x for x in (self._reader_task, self._heartbeat_task)
                 if x is not None and x is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        self._fail_pending()
        self._notify_disconnected()
        if websocket:
            with contextlib.suppress(Exception):
                await websocket.close()
        await asyncio.gather(*tasks, return_exceptions=True)
