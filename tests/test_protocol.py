import asyncio
import json
import tempfile
import time
import unittest
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from app.errors import APIError, BrokerError
from app.main import ClosePosition, MarketOrder
from app.oauth import OAuth
from app.service import Service
from app.storage import Store
from app.transport import CTraderConnection
from tests.helpers import settings


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    """Exercise real local WebSocket frames against a deterministic broker simulator.

    The local fixture uses plain WS; production only dials the hard-coded cTrader WSS endpoint.
    No test connects to IC Markets or submits real trades.
    """

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = settings(self.tmp.name, scope="trading", enable_trading=True, account_ids=frozenset({7}))
        self.frames = []
        self.mode = "normal"
        self.permission = 1
        self.money_digits = 8
        self.account_type = 0
        self.server = await serve(self.broker, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]

        async def dial(url, **kwargs):
            self.assertEqual(url, "wss://demo.ctraderapi.com:5036")
            kwargs.pop("ssl")
            return await connect(f"ws://127.0.0.1:{port}", **kwargs)

        self.store = Store(self.cfg.data_dir, self.cfg.encryption_key)
        self.store.put_token({"accessToken": "test-only-token", "refreshToken": "test-only-refresh", "expires_at": time.time() + 3600})
        self.connection = CTraderConnection(self.cfg, dial=dial)
        self.oauth = OAuth(self.cfg, self.store, self.connection)
        self.svc = Service(self.cfg, self.store, self.connection, self.oauth)

    async def asyncTearDown(self):
        await self.svc.close()
        self.server.close()
        await self.server.wait_closed()
        self.store.close()
        self.tmp.cleanup()

    async def broker(self, ws):
        self.broker_ws = ws
        async for frame in ws:
            message = json.loads(frame)
            self.frames.append(message)
            kind = message["payloadType"]
            fields = message.get("payload", {})
            rid = message.get("clientMsgId")

            async def respond(event_type, payload, include_id=True):
                await ws.send(json.dumps({"payloadType": event_type, "payload": payload,
                                          **({"clientMsgId": rid} if include_id else {})}))

            if kind == 2100:
                await respond(2101, {})
            elif kind == 2149:
                await respond(2150, {"accessToken": "must-not-leak", "permissionScope": self.permission,
                    "ctidTraderAccount": [{"ctidTraderAccountId": "7", "isLive": False, "traderLogin": 9007199254740993},
                                          {"ctidTraderAccountId": "8", "isLive": True},
                                          {"ctidTraderAccountId": "9", "isLive": False}]})
            elif kind == 2102:
                await respond(2103, {"ctidTraderAccountId": fields["ctidTraderAccountId"]})
            elif kind == 2121:
                trader = {"ctidTraderAccountId": 7, "balance": 10053099944, "depositAssetId": 1,
                          "brokerName": "IC Markets (test fixture)", "accessRights": 0, "accountType": self.account_type}
                if self.money_digits is not None:
                    trader["moneyDigits"] = self.money_digits
                await respond(2122, {"trader": trader})
            elif kind == 2112:
                await respond(2113, {"asset": [{"assetId": 1, "name": "USD"}]})
            elif kind == 2116:
                await respond(2117, {"symbol": [{"symbolId": 42, "digits": 5, "pipPosition": 4,
                    "minVolume": "100000", "maxVolume": "100000000", "stepVolume": "100000", "lotSize": "10000000"}]})
            elif kind == 2124:
                if self.mode == "drop_read":
                    await ws.close()
                    return
                await respond(2125, {"ctidTraderAccountId": 7, "position": [{"positionId": 101,
                    "tradeData": {"symbolId": 42, "volume": "200000", "tradeSide": 1}}], "order": []})
            elif kind == 2137:
                await respond(2138, {"trendbar": [{"low": 123000, "deltaOpen": 20, "deltaHigh": 100,
                    "deltaClose": 50, "utcTimestampInMinutes": 100, "volume": 50}], "hasMore": False})
            elif kind == 2127:
                await respond(2128, {})
                await respond(2131, {"ctidTraderAccountId": 7, "symbolId": 42, "bid": 123456, "ask": 123460}, False)
            elif kind == 2129:
                await respond(2130, {})
            elif kind in {2106, 2111}:
                if self.mode == "drop_trade":
                    await ws.close()
                    return
                if self.mode == "timeout_trade":
                    continue
                if self.mode == "reject_trade":
                    await respond(2132, {"ctidTraderAccountId": 7, "errorCode": "NOT_ENOUGH_MONEY",
                                          "description": "private-sensitive-description"})
                    continue
                order = {"orderId": 10001, "clientOrderId": fields.get("clientOrderId", "")}
                await respond(2126, {"ctidTraderAccountId": 7, "executionType": 2, "order": order})
                if self.mode == "fill_trade":
                    await respond(2126, {"ctidTraderAccountId": 7, "executionType": 3, "order": order}, False)

    def sent(self, kind):
        return [x for x in self.frames if x["payloadType"] == kind]

    async def test_auth_sequence_account_allowlist_and_redaction(self):
        catalog = await self.svc.accounts()
        self.assertEqual([x["ctidTraderAccountId"] for x in catalog["accounts"]], ["7"])
        self.assertEqual(catalog["accounts"][0]["traderLogin"], "9007199254740993")
        self.assertNotIn("must-not-leak", json.dumps(catalog))
        await self.svc.state(7)
        self.assertEqual([x["payloadType"] for x in self.frames[:4]], [2100, 2149, 2102, 2124])
        with self.assertRaises(APIError):
            await self.svc.state(8)
        self.assertEqual(len(self.sent(2102)), 1)

    async def test_balance_scale_uses_broker_digits(self):
        result = await self.svc.summary(7)
        self.assertEqual(result["balance"], "100.53099944")
        self.assertEqual(result["currency"], "USD")
        self.money_digits = None
        self.assertIsNone((await self.svc.summary(7))["balance"])

    async def test_quote_subscribe_decode_and_cleanup(self):
        result = await self.svc.quote(7, 42)
        self.assertEqual(result["bid"], "1.23456")
        self.assertEqual(result["ask"], "1.23460")
        self.assertEqual(len(self.sent(2127)), 1)
        self.assertEqual(len(self.sent(2129)), 1)
        self.assertFalse(self.svc.quotes.watchers)

    async def test_partial_quote_updates_preserve_other_side_and_age(self):
        await self.svc.ready(7)
        async with self.svc.quotes.subscribe(7, 42) as queue:
            first = await queue.get()
            self.svc.quotes._on_message({"payloadType": 2131, "payload": {"ctidTraderAccountId": 7, "symbolId": 42, "bid": 123450}})
            second = await queue.get()
            self.assertEqual(second["ask"], first["ask"])
            self.assertEqual(second["ask_received_at"], first["ask_received_at"])
            self.assertEqual(second["bid"], "1.23450")

    async def test_candle_delta_price_and_timestamp_conversion(self):
        result = await self.svc.candles(7, 42, "M1", 1, 1000000, 100)
        bar = result["candles"][0]
        self.assertEqual((bar["open"], bar["high"], bar["low"], bar["close"]),
                         ("1.23020", "1.23100", "1.23000", "1.23050"))
        self.assertEqual(bar["timestamp_ms"], 6000000)
        self.assertEqual(bar["tick_volume"], "50")

    async def test_market_order_units_relative_stops_and_replay(self):
        body = MarketOrder(symbol_id=42, side="BUY", units="1000", stop_loss_distance="0.001")
        first = await self.svc.market_order(7, body, "a-stable-request-key")
        replay = await self.svc.market_order(7, body, "a-stable-request-key")
        self.assertEqual(first["operation_id"], replay["operation_id"])
        self.assertEqual(len(self.sent(2106)), 1)
        fields = self.sent(2106)[0]["payload"]
        self.assertEqual(fields["volume"], 100000)
        self.assertEqual(fields["relativeStopLoss"], 100)
        self.assertEqual(fields["clientOrderId"], first["operation_id"])
        self.assertEqual(first["broker_result"]["executionType"], 2)
        self.assertEqual(first["status"], "broker_event")  # Acceptance is not a fill.

    async def test_later_fill_does_not_get_overwritten_by_acceptance(self):
        self.mode = "fill_trade"
        record = await self.svc.market_order(7, MarketOrder(symbol_id=42, side="SELL", units="1000"), "a-stable-request-key")
        await asyncio.sleep(0.02)
        current = self.store.operation(record["operation_id"])
        self.assertEqual(current["broker_result"]["executionType"], 3)

    async def test_lost_trade_response_is_unknown_and_never_resent(self):
        self.mode = "drop_trade"
        body = MarketOrder(symbol_id=42, side="BUY", units="1000")
        record = await self.svc.market_order(7, body, "a-stable-request-key")
        self.assertEqual(record["status"], "unknown")
        replay = await self.svc.market_order(7, body, "a-stable-request-key")
        self.assertEqual(replay["operation_id"], record["operation_id"])
        self.assertEqual(len(self.sent(2106)), 1)

    async def test_trade_timeout_not_automatically_retried(self):
        self.mode = "timeout_trade"
        self.connection.settings = SimpleNamespace(**{**self.cfg.__dict__, "websocket_url": self.cfg.websocket_url, "request_timeout": 0.1})
        body = MarketOrder(symbol_id=42, side="BUY", units="1000")
        record = await self.svc.market_order(7, body, "a-stable-request-key")
        self.assertEqual(record["status"], "unknown")
        await self.svc.market_order(7, body, "a-stable-request-key")
        self.assertEqual(len(self.sent(2106)), 1)

    async def test_broker_rejection_sanitized(self):
        self.mode = "reject_trade"
        record = await self.svc.market_order(7, MarketOrder(symbol_id=42, side="BUY", units="1000"), "a-stable-request-key")
        self.assertEqual(record["status"], "broker_rejected")
        self.assertNotIn("private-sensitive-description", json.dumps(record))

    async def test_read_reconnect_reauthenticates_next_request(self):
        self.mode = "drop_read"
        with self.assertRaises(APIError):
            await self.svc.state(7)
        self.mode = "normal"
        await self.svc.state(7)
        self.assertEqual(len(self.sent(2100)), 2)
        self.assertEqual(len(self.sent(2102)), 2)

    async def test_view_only_token_and_live_switch_block_writes(self):
        self.permission = 0
        body = MarketOrder(symbol_id=42, side="BUY", units="1000")
        with self.assertRaises(APIError) as ctx:
            await self.svc.market_order(7, body, "a-stable-request-key")
        self.assertEqual(ctx.exception.code, "TRADING_SCOPE_REQUIRED")
        self.assertFalse(self.sent(2106))
        self.svc.settings = replace(self.cfg, environment="live", allow_live_trading=False)
        with self.assertRaises(APIError) as ctx:
            await self.svc.market_order(7, body, "another-stable-request-key")
        self.assertEqual(ctx.exception.code, "LIVE_TRADING_DISABLED")

    async def test_limited_account_policy_and_invalid_volume_block_dispatch(self):
        self.account_type = 2
        with self.assertRaises(APIError):
            await self.svc.market_order(7, MarketOrder(symbol_id=42, side="BUY", units="1000"), "a-stable-request-key")
        self.account_type = 0
        with self.assertRaises(APIError):
            await self.svc.market_order(7, MarketOrder(symbol_id=42, side="BUY", units="1001"), "a-stable-request-key")
        self.assertFalse(self.sent(2106))

    async def test_close_checks_account_position_and_size(self):
        with self.assertRaises(APIError):
            await self.svc.close_position(7, 999, ClosePosition(units="1000"), "close-request-key-1")
        result = await self.svc.close_position(7, 101, ClosePosition(units="1000"), "close-request-key-2")
        self.assertEqual(result["action"], "close_position")
        self.assertEqual(self.sent(2111)[0]["payload"]["volume"], 100000)
        await self.svc.close_position(7, 101, ClosePosition(units="1000"), "close-request-key-2")
        self.assertEqual(len(self.sent(2111)), 1)

    async def test_concurrent_duplicate_intent_is_dispatched_once(self):
        body = MarketOrder(symbol_id=42, side="BUY", units="1000")
        results = await asyncio.gather(*(self.svc.market_order(7, body, "concurrent-request-key") for _ in range(3)))
        self.assertEqual(len({r["operation_id"] for r in results}), 1)
        self.assertEqual(len(self.sent(2106)), 1)
        with self.assertRaises(APIError) as ctx:
            await self.svc.market_order(7, MarketOrder(symbol_id=42, side="SELL", units="1000"), "concurrent-request-key")
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_CONFLICT")

    async def test_late_fill_resolves_unknown_using_client_order_id(self):
        self.mode = "timeout_trade"
        self.connection.settings = SimpleNamespace(**{**self.cfg.__dict__, "websocket_url": self.cfg.websocket_url, "request_timeout": 0.1})
        result = await self.svc.market_order(7, MarketOrder(symbol_id=42, side="BUY", units="1000"), "late-response-request-key")
        self.assertEqual(result["status"], "unknown")
        await self.broker_ws.send(json.dumps({"payloadType": 2126, "clientMsgId": "different-event-message-id",
            "payload": {"ctidTraderAccountId": 7, "executionType": 3,
                        "order": {"clientOrderId": result["operation_id"], "orderId": 10001}}}))
        await asyncio.sleep(0.02)
        result = self.store.operation(result["operation_id"])
        self.assertEqual(result["status"], "broker_event")
        self.assertEqual(result["broker_result"]["executionType"], 3)

    async def test_quotes_from_old_connection_are_not_reused_after_reconnect(self):
        await self.svc.ready(7)
        async with self.svc.quotes.subscribe(7, 42) as old_queue:
            await old_queue.get()
            await self.connection.close()
            self.assertIsNone(await old_queue.get())
            await self.svc.ready(7)
            async with self.svc.quotes.subscribe(7, 42) as new_queue:
                fresh = await asyncio.wait_for(new_queue.get(), 1)
                self.assertEqual(fresh["bid"], "1.23456")
        self.assertEqual(len(self.sent(2127)), 2)
        self.assertFalse(self.svc.quotes.watchers)

    async def test_http_stream_cancellation_still_unsubscribes(self):
        import anyio
        await self.svc.ready(7)
        with anyio.CancelScope() as scope:
            async with self.svc.quotes.subscribe(7, 42) as queue:
                await queue.get()
                scope.cancel()
                await anyio.sleep(0)
        self.assertFalse(self.svc.quotes.watchers)
        self.assertEqual(len(self.sent(2129)), 1)

    async def test_full_catalog_lists_all_grants_without_bypassing_trading_allowlist(self):
        catalog = await self.svc.accounts_catalog()
        indexed = {x["account_id"]: x for x in catalog["accounts"]}
        self.assertEqual(set(indexed), {"7", "8", "9"})
        self.assertTrue(indexed["7"]["available_for_operations"])
        self.assertFalse(indexed["8"]["matches_connector_environment"])
        self.assertFalse(indexed["9"]["allowed_by_configuration"])
        self.assertEqual(indexed["7"]["trader_login"], "9007199254740993")
        self.assertNotIn("must-not-leak", json.dumps(catalog))
        # Mapping a secret is permitted for another granted environment; trading remains blocked.
        await self.svc.require_granted_mapping("live", 8)
        with self.assertRaises(APIError):
            await self.svc.state(8)
        with self.assertRaises(APIError):
            await self.svc.require_granted_mapping("demo", 8)
        with self.assertRaises(APIError):
            await self.svc.require_granted_mapping("demo", 999)

    async def test_catalog_only_displays_secret_presence_and_version(self):
        token = (await self.svc.vault.setup("test-only master passphrase"))["vault_session"]
        self.svc.vault.write(token, "live", 8, {"password": "private-account-password"}, 0)
        catalog = await self.svc.accounts_catalog()
        mapped = next(a for a in catalog["accounts"] if a["account_id"] == "8")
        self.assertTrue(mapped["secret_mapped"])
        self.assertEqual(mapped["secret_version"], 1)
        self.assertNotIn("private-account-password", json.dumps(catalog))
