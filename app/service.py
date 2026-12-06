import asyncio
import time
from decimal import Decimal

from .errors import APIError, BrokerError
from .quotes import Quotes
from .values import public_payload, scaled, volume_in_cents
from .vault import Vault

PERIODS = {"M1": 1, "M2": 2, "M3": 3, "M4": 4, "M5": 5, "M10": 6, "M15": 7,
           "M30": 8, "H1": 9, "H4": 10, "H12": 11, "D1": 12, "W1": 13, "MN1": 14}


class Service:
    def __init__(self, settings, store, connection, oauth):
        self.settings, self.store, self.connection, self.oauth = settings, store, connection, oauth
        self.quotes = Quotes(connection)
        self.vault = Vault(settings, store)
        self._session_lock = asyncio.Lock()
        self._session_key = None
        self._accounts, self._authorized = {}, set()
        self._granted_accounts = []
        self._catalog_time, self._permission = 0, None
        connection.listeners.add(self._execution_event)

    def _execution_event(self, event):
        if event["payloadType"] not in {2126, 2132}:
            return
        payload = event.get("payload", {})
        identifiers = {event.get("clientMsgId"), payload.get("order", {}).get("clientOrderId")}
        safe = public_payload(payload) if event["payloadType"] == 2126 else {
            k: public_payload(v) for k, v in payload.items() if k in {"ctidTraderAccountId", "orderId", "positionId", "errorCode"}}
        for operation_id in identifiers - {None, ""}:
            self.store.record_event(str(operation_id), str(payload.get("ctidTraderAccountId", "")), safe,
                                    event["payloadType"] == 2132)

    async def ready(self, account: int | None = None, *, refresh=False):
        async with self._session_lock:
            token = await self.oauth.access_token()
            await self.connection.ensure_connected()
            key = (self.connection.generation, token)
            if key != self._session_key:
                self._session_key = key
                self._authorized.clear()
                self._catalog_time = 0
            if refresh or time.monotonic() - self._catalog_time > 60 or not self._catalog_time:
                result = await self.connection.request(2149, {"accessToken": token}, {2150}, reconnect=False)
                self._permission = result.get("permissionScope", 0)
                self._granted_accounts = result.get("ctidTraderAccount", [])
                self._accounts = {
                    int(x["ctidTraderAccountId"]): x for x in self._granted_accounts
                    if bool(x.get("isLive", False)) == (self.settings.environment == "live")
                    and (not self.settings.account_ids or int(x["ctidTraderAccountId"]) in self.settings.account_ids)
                }
                self._catalog_time = time.monotonic()
            if account is not None:
                if account not in self._accounts:
                    raise APIError(403, "ACCOUNT_NOT_GRANTED", "Account is not authorized for this owner, environment, or allowlist.")
                if account not in self._authorized:
                    await self.connection.request(2102, {"ctidTraderAccountId": account, "accessToken": token}, {2103}, reconnect=False)
                    self._authorized.add(account)

    async def accounts(self):
        await self.ready()
        return {"environment": self.settings.environment, "permission_scope": self._permission,
                "accounts": public_payload(list(self._accounts.values()))}

    async def accounts_catalog(self, *, refresh=False):
        await self.ready(refresh=refresh)
        mapped = {(v["environment"], v["account_id"]): v for v in self.vault.entries()}
        accounts = []
        for granted in self._granted_accounts:
            account_id = int(granted["ctidTraderAccountId"])
            environment = "live" if granted.get("isLive", False) else "demo"
            allowed = not self.settings.account_ids or account_id in self.settings.account_ids
            entry = mapped.get((environment, str(account_id)))
            accounts.append({"account_id": str(account_id), "trader_login": str(granted["traderLogin"]) if "traderLogin" in granted else None,
                             "environment": environment, "matches_connector_environment": environment == self.settings.environment,
                             "allowed_by_configuration": allowed, "available_for_operations": allowed and environment == self.settings.environment,
                             "secret_mapped": entry is not None, "secret_version": entry["version"] if entry else 0})
        return {"connector_environment": self.settings.environment, "permission_scope": self._permission,
                "accounts": accounts, "scope": "Accounts explicitly granted to this application through cTrader OAuth."}

    async def require_granted_mapping(self, environment: str, account: int):
        await self.ready()
        if not any(int(x["ctidTraderAccountId"]) == account and
                   ("live" if x.get("isLive", False) else "demo") == environment for x in self._granted_accounts):
            raise APIError(403, "ACCOUNT_NOT_GRANTED", "Only an account granted through cTrader OAuth can receive a new secret mapping.")

    async def account_request(self, account: int, kind: int, fields: dict, expected: int, *, historical=False):
        await self.ready(account)
        return await self.connection.request(kind, {"ctidTraderAccountId": account, **fields}, {expected},
                                             historical=historical, reconnect=False)

    async def summary(self, account: int):
        data = await self.account_request(account, 2121, {}, 2122)
        trader = data["trader"]
        assets = await self.account_request(account, 2112, {}, 2113)
        currency = next((a.get("name") for a in assets.get("asset", [])
                         if str(a["assetId"]) == str(trader["depositAssetId"])), None)
        digits = trader.get("moneyDigits")
        return {"account_id": str(account), "environment": self.settings.environment, "currency": currency,
                "balance": scaled(trader["balance"], int(digits)) if digits is not None else None,
                "money_digits": digits, "broker": trader.get("brokerName"), "trader": public_payload(trader),
                "note": "Balance is not equity. Missing moneyDigits leaves the normalized balance unset."}

    async def state(self, account: int):
        return public_payload(await self.account_request(account, 2124, {}, 2125))

    async def symbols(self, account: int):
        return public_payload(await self.account_request(account, 2114, {"includeArchivedSymbols": False}, 2115))

    async def symbol(self, account: int, symbol: int):
        result = await self.account_request(account, 2116, {"symbolId": [symbol]}, 2117)
        found = next((x for x in result.get("symbol", []) if int(x["symbolId"]) == symbol), None)
        if not found:
            raise APIError(404, "SYMBOL_NOT_FOUND", "Symbol is unavailable for this account.")
        return found

    async def pnl(self, account: int):
        result = await self.account_request(account, 2187, {}, 2188)
        digits = int(result["moneyDigits"])
        return {"account_id": str(account), "money_digits": digits, "positions": [
            {"position_id": str(p["positionId"]), "gross": scaled(p["grossUnrealizedPnL"], digits),
             "net": scaled(p["netUnrealizedPnL"], digits)} for p in result.get("positionUnrealizedPnL", [])]}

    async def quote(self, account: int, symbol: int):
        await self.symbol(account, symbol)
        return await self.quotes.snapshot(account, symbol)

    def _check_dates(self, start: int, end: int, days: int):
        if not (0 <= start < end <= 2147483646000) or end - start > days * 86400000:
            raise APIError(422, "INVALID_TIME_RANGE", f"Use Unix milliseconds, start < end, and a range of at most {days} days.")

    async def deals(self, account: int, start: int, end: int, limit: int):
        self._check_dates(start, end, 7)
        return public_payload(await self.account_request(
            account, 2133, {"fromTimestamp": start, "toTimestamp": end, "maxRows": limit}, 2134, historical=True))

    async def candles(self, account: int, symbol: int, period: str, start: int, end: int, limit: int):
        self._check_dates(start, end, 31)
        if period not in PERIODS:
            raise APIError(422, "INVALID_PERIOD", "Unsupported period. See the API schema.")
        result = await self.account_request(account, 2137, {"symbolId": symbol, "period": PERIODS[period],
                          "fromTimestamp": start, "toTimestamp": end, "count": limit}, 2138, historical=True)
        bars = []
        for bar in result.get("trendbar", []):
            low = int(bar.get("low", 0))
            bars.append({"timestamp_ms": int(bar["utcTimestampInMinutes"]) * 60000,
                         "open": scaled(low + int(bar.get("deltaOpen", 0)), 5), "low": scaled(low, 5),
                         "high": scaled(low + int(bar.get("deltaHigh", 0)), 5),
                         "close": scaled(low + int(bar.get("deltaClose", 0)), 5),
                         "tick_volume": str(bar["volume"])})
        return {"account_id": str(account), "symbol_id": str(symbol), "period": period,
                "has_more": result.get("hasMore"), "candles": sorted(bars, key=lambda b: b["timestamp_ms"])}

    def _trading_gate(self):
        if not self.settings.enable_trading:
            raise APIError(403, "TRADING_DISABLED", "ENABLE_TRADING is false.")
        if self.settings.environment == "live" and not self.settings.allow_live_trading:
            raise APIError(403, "LIVE_TRADING_DISABLED", "ALLOW_LIVE_TRADING is false.")

    async def _trade_permissions(self, account: int, closing=False):
        await self.ready(account)
        if self._permission not in {1, "SCOPE_TRADE"}:
            raise APIError(403, "TRADING_SCOPE_REQUIRED", "Reauthorize the account with the trading scope.")
        data = await self.account_request(account, 2121, {}, 2122)
        trader = data["trader"]
        rights = trader.get("accessRights", 0)
        permitted = {0, "FULL_ACCESS", 1, "CLOSE_ONLY"} if closing else {0, "FULL_ACCESS"}
        if rights not in permitted:
            raise APIError(403, "ACCOUNT_TRADING_RESTRICTED", "Account trading rights do not allow this operation.")
        if not closing and (trader.get("isLimitedRisk") or trader.get("accountType") in {2, "SPREAD_BETTING"}):
            raise APIError(422, "UNSUPPORTED_ACCOUNT_POLICY", "Opening limited-risk or spread-betting positions needs additional order handling.")

    async def market_order(self, account: int, body, idem: str):
        payload = body.model_dump(mode="json")
        payload["environment"] = self.settings.environment
        payload["units"] = format(body.units.normalize(), "f")
        existing = self.store.find_operation(idem, account, "market_order", payload)
        if existing:
            return existing
        self._trading_gate()
        await self._trade_permissions(account)
        symbol = await self.symbol(account, body.symbol_id)
        if symbol.get("tradingMode", 0) not in {0, "ENABLED"}:
            raise APIError(422, "SYMBOL_NOT_TRADEABLE", "Symbol does not currently allow opening trades.")
        volume = volume_in_cents(body.units, symbol, self.settings.max_order_units)
        fields = {"ctidTraderAccountId": account, "symbolId": body.symbol_id, "orderType": 1,
                  "tradeSide": 1 if body.side == "BUY" else 2, "volume": volume, "label": body.label}
        for name, field in (("stop_loss_distance", "relativeStopLoss"), ("take_profit_distance", "relativeTakeProfit")):
            distance = getattr(body, name)
            if distance is not None:
                raw = distance * Decimal(100000)
                if raw != raw.to_integral_value() or raw > 2**63 - 1:
                    raise APIError(422, "STOP_PRECISION", "Protective price distances must fit five decimal places and int64.")
                fields[field] = int(raw)
        record, fresh = self.store.claim_operation(idem, account, "market_order", payload)
        if not fresh:
            return record
        fields["clientOrderId"] = record["operation_id"]
        return await self._dispatch(record, 2106, fields)

    async def close_position(self, account: int, position: int, body, idem: str):
        payload = {"position_id": str(position), "units": format(body.units.normalize(), "f"), "environment": self.settings.environment}
        existing = self.store.find_operation(idem, account, "close_position", payload)
        if existing:
            return existing
        self._trading_gate()
        await self._trade_permissions(account, closing=True)
        state = await self.state(account)
        found = next((p for p in state.get("position", []) if int(p["positionId"]) == position), None)
        if not found:
            raise APIError(404, "POSITION_NOT_FOUND", "Position is not open on this account.")
        trade = found["tradeData"]
        symbol = await self.symbol(account, int(trade["symbolId"]))
        volume = volume_in_cents(body.units, symbol, self.settings.max_order_units)
        if volume > int(trade["volume"]):
            raise APIError(422, "EXCESS_CLOSE_VOLUME", "Close volume exceeds the open position.")
        record, fresh = self.store.claim_operation(idem, account, "close_position", payload)
        if not fresh:
            return record
        return await self._dispatch(record, 2111, {"ctidTraderAccountId": account, "positionId": position, "volume": volume})

    async def _dispatch(self, record: dict, kind: int, fields: dict):
        operation_id = record["operation_id"]
        try:
            result = await self.connection.request(kind, fields, {2126}, message_id=operation_id, reconnect=False)
            # The reader persists every correlated event. Avoid overwriting a later fill with an earlier acceptance.
            current = self.store.operation(operation_id)
            if current["status"] == "dispatching":
                self.store.update_operation(operation_id, "broker_event", public_payload(result))
        except BrokerError as exc:
            self.store.update_operation(operation_id, "broker_rejected", {"code": exc.code})
        except asyncio.CancelledError:
            self._mark_unknown(operation_id)
            raise
        except Exception:
            self._mark_unknown(operation_id)
        return self.store.operation(operation_id)

    def _mark_unknown(self, operation_id: str):
        if self.store.operation(operation_id)["status"] == "dispatching":
            self.store.update_operation(operation_id, "unknown", {
                "code": "OUTCOME_UNKNOWN", "message": "Do not resend with a new key. Reconcile positions and deals in cTrader."})

    async def close(self):
        await self.vault.close()
        await self.connection.close()
        await self.oauth.close()
