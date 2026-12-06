import asyncio
import contextlib
import time
from contextlib import asynccontextmanager

from anyio import CancelScope

from .errors import APIError, ConnectionLost
from .values import scaled


class Quotes:
    def __init__(self, connection):
        self.connection = connection
        self.watchers = {}
        self.latest = {}
        self._lock = asyncio.Lock()
        connection.listeners.add(self._on_message)

    def _on_message(self, event):
        kind, payload = event["payloadType"], event.get("payload", {})
        if kind == -1:
            self.latest.clear()
            for queues in tuple(self.watchers.values()):
                for queue in tuple(queues):
                    while not queue.empty():
                        queue.get_nowait()
                    queue.put_nowait(None)
        elif kind == 2131:
            key = (self.connection.generation, int(payload["ctidTraderAccountId"]), int(payload["symbolId"]))
            if key not in self.watchers:
                return
            now = time.time()
            quote = self.latest.setdefault(key, {"account_id": str(key[1]), "symbol_id": str(key[2]),
                                                  "bid": None, "ask": None})
            for side in ("bid", "ask"):
                if side in payload:
                    quote[side] = scaled(payload[side], 5)
                    quote[side + "_received_at"] = now
            quote["received_at"] = now
            quote["broker_timestamp_ms"] = payload.get("timestamp")
            for queue in tuple(self.watchers[key]):
                if queue.full():
                    # Snapshot prices may be coalesced. Execution events never use this queue.
                    queue.get_nowait()
                queue.put_nowait(dict(quote))

    @asynccontextmanager
    async def subscribe(self, account: int, symbol: int):
        generation = self.connection.generation
        key = (generation, account, symbol)
        queue = asyncio.Queue(maxsize=1)
        async with self._lock:
            if sum(len(x) for x in self.watchers.values()) >= 100:
                raise APIError(429, "QUOTE_LIMIT", "At most 100 concurrent quote consumers are supported.")
            first = key not in self.watchers
            self.watchers.setdefault(key, set()).add(queue)
            try:
                if first:
                    await self.connection.request(2127, {"ctidTraderAccountId": account, "symbolId": [symbol],
                                                          "subscribeToSpotTimestamp": True}, {2128}, reconnect=False)
                elif key in self.latest:
                    queue.put_nowait(dict(self.latest[key]))
            except BaseException:
                self.watchers[key].discard(queue)
                if not self.watchers[key]:
                    self.watchers.pop(key)
                    self.latest.pop(key, None)
                raise
        try:
            yield queue
        finally:
            # Starlette cancels streaming responses through an AnyIO cancel scope.
            # Finish broker unsubscription even after the browser disconnects.
            with CancelScope(shield=True):
                async with self._lock:
                    self.watchers[key].discard(queue)
                    if not self.watchers[key]:
                        self.watchers.pop(key)
                        self.latest.pop(key, None)
                        if self.connection.connected and self.connection.generation == generation:
                            with contextlib.suppress(APIError):
                                await self.connection.request(2129, {"ctidTraderAccountId": account, "symbolId": [symbol]},
                                                              {2130}, reconnect=False)

    async def snapshot(self, account: int, symbol: int):
        async with self.subscribe(account, symbol) as queue:
            try:
                quote = await asyncio.wait_for(queue.get(), 10)
            except TimeoutError:
                raise APIError(504, "NO_QUOTE", "No quote arrived. Symbol or market may be unavailable.") from None
            if quote is None:
                raise ConnectionLost()
            return quote
