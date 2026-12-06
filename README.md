# NexSightS IC Markets cTrader API

A private Python backend that connects an existing web application to **cTrader Open API**. Deployment target: **AlmaLinux 10, Virtualmin/Apache, https://www.ctrader.nexsights.co**.

This implementation serves **one account owner / one cTrader ID** per deployment, with multiple explicitly granted trading accounts. Every holder of the connector bearer key can access that owner's granted data. A customer portal needs separate per-user grants, token stores, ownership checks, and access controls before it can use this connector for multiple owners.

The repository contains the API and an adapter for an existing PHP application. It does not include a new website, a replacement login system, or a trading strategy. Default configuration is **demo, view only, trading disabled**.

Version 1.1 adds an **Accounts & secret vault** page for that existing application. It lists all accounts included in the current cTrader OAuth grant, including demo/live accounts outside the active connector environment or allowlist. Each account can have a saved credential protected by a separate vault master password. See [docs/account-vault.md](docs/account-vault.md) for setup, API routes, and encryption behavior.

## Connection model

1. Your existing application authenticates its owner and applies its own authorization and CSRF checks.
2. Its backend calls this connector on `127.0.0.1:18090` using a server-side bearer key.
3. The owner signs in on cTrader's consent screen and grants access to selected accounts.
4. This connector authenticates the application and accounts over cTrader's JSON WebSocket endpoint.

Your cTrader website username, email, displayed account number, and a URL containing `?u=...` are not substitutes for an authorized Open API application and OAuth grant. No broker password is collected by this service. Choose the intended IC Markets account on the official consent screen, then verify its `brokerName` and internal ID through the account endpoints.

## Start on AlmaLinux / Virtualmin

See **[deploy/README.md](deploy/README.md)** for the hostname, systemd service, Apache callback proxy, SELinux configuration, and PHP integration.

For local development with Python 3.12 or newer:

```bash
git clone https://github.com/chrisfatienza/ctrader.git
cd ctrader
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python scripts/init_env.py
```

Edit `.env` locally: add the approved Open API application's client ID and client secret. For localhost testing, set `PUBLIC_BASE_URL=http://localhost:18090` and register `http://localhost:18090/oauth/callback` with that application. The public deployment uses `https://www.ctrader.nexsights.co/oauth/callback` instead.

```bash
.venv/bin/uvicorn app.main:create_app --factory --env-file .env --host 127.0.0.1 --port 18090 --workers 1 --no-access-log
```

From another server terminal, start a short-lived browser authorization session:

```bash
.venv/bin/python scripts/authorize.py --env-file .env
```

Open the printed one-time link within 60 seconds in your browser. Complete consent in that same browser. The flow validates both a one-use state value and its HttpOnly browser cookie. A missing, expired, mismatched, or reused state is rejected. If a provider response omits state, investigate the provider behavior; do not weaken callback verification. Tokens remain on the server and refresh automatically when close to expiry.

Interactive API documentation is available at `http://127.0.0.1:18090/docs` on the server. Importable schema: [openapi.json](openapi.json). Keep the API on loopback; your existing web backend is the public application's access-control boundary.

## Endpoints

All `/api/v1` endpoints require `Authorization: Bearer <CONNECTOR_API_KEY>`.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/healthz` | Process liveness; does not assert broker connectivity |
| GET | `/api/v1/status` | Local token and connection status; no tokens returned |
| POST | `/api/v1/auth/start` | Create a one-use browser connection link |
| DELETE | `/api/v1/auth` | Close connection and delete local tokens |
| GET | `/api/v1/accounts` | List granted accounts in the configured environment and allowlist |
| GET | `/api/v1/accounts/catalog` | List all OAuth-granted demo/live accounts, eligibility, and secret-mapping status |
| GET | `/api/v1/accounts/{account_id}` | Broker identity, deposit currency, balance, raw trader metadata |
| GET | `/api/v1/accounts/{account_id}/state` | Open positions and pending orders |
| GET | `/api/v1/accounts/{account_id}/pnl` | Broker-calculated gross/net unrealized P&L per position |
| GET | `/api/v1/accounts/{account_id}/symbols` | Available instrument IDs and names |
| GET | `/api/v1/accounts/{account_id}/symbols/{symbol_id}` | Symbol rules, volume limits, lot size, price digits |
| GET | `/api/v1/accounts/{account_id}/quotes/{symbol_id}` | Bid/ask snapshot with per-side receipt times |
| GET | `/api/v1/accounts/{account_id}/quotes/{symbol_id}/stream` | Server-sent quote events and heartbeat comments |
| GET | `/api/v1/accounts/{account_id}/deals` | Deal history; `from_ms`, `to_ms`, optional `limit` |
| GET | `/api/v1/accounts/{account_id}/candles/{symbol_id}` | Decoded OHLC bars; `from_ms`, `to_ms`, `period`, `limit` |
| POST | `/api/v1/accounts/{account_id}/orders/market` | Optional market BUY/SELL |
| POST | `/api/v1/accounts/{account_id}/positions/{position_id}/close` | Optional full or partial close by units |
| GET | `/api/v1/operations/{operation_id}` | Persistent submission status and latest correlated broker event |

Vault endpoints under `/api/v1/vault` support setup, unlock, lock, password rotation, masked mapping lists, audit history, and account-specific save/reveal/delete. Secret access additionally requires a short-lived `X-Vault-Session`; the main connector bearer key alone cannot unlock stored secrets.

The account ID is **`ctidTraderAccountId`**, obtained from `GET /api/v1/accounts`. It is not `traderLogin`. Symbol IDs must also come from this account's symbol list; they are not universally portable across brokers or environments. IDs are strings in normalized responses to avoid JavaScript integer rounding.

Server-side request example, after loading the connector key into your shell environment locally:

```bash
curl --fail-with-body -H "Authorization: Bearer $CONNECTOR_API_KEY" http://127.0.0.1:18090/api/v1/accounts
```

### Trading configuration and request semantics

Trading requires every relevant check to pass:

- `CTRADER_SCOPE=trading`, followed by a **new owner consent** if the previous grant was view only.
- `ENABLE_TRADING=true` and explicit `ALLOWED_ACCOUNT_IDS` containing the internal account ID.
- For live operation, `CTRADER_ENV=live`, a separate `DATA_DIR`, and `ALLOW_LIVE_TRADING=true`.
- Broker-reported trading permission and account rights, plus current symbol volume rules.

Opening spread-betting and limited-risk positions is refused because they require additional order-policy handling. Closing requests check the current account's position and open volume. Only market orders and position closes are implemented as write operations; pending-order creation, cancel/amend, withdrawals, and copy trading are outside this implementation.

An example market-order body is:

```json
{
  "symbol_id": 42,
  "side": "BUY",
  "units": "1000",
  "label": "NexSightS Web",
  "stop_loss_distance": "0.00100",
  "take_profit_distance": "0.00200"
}
```

`42` is an illustrative symbol ID. Obtain the real ID and volume rules first. Quantities are **instrument units**, not lots or deposit currency. `1000` units becomes protocol volume `100000` because cTrader expresses volume in hundredths of a unit. The optional protection fields are **price distances**, not pips or absolute prices, and become cTrader relative SL/TP fields. Broker constraints still apply.

`MAX_ORDER_UNITS` caps the size of an individual opening or closing instruction. It does **not** bound monetary loss, leverage, instrument notional, trade frequency, aggregate exposure, slippage, or daily drawdown. Those policies belong in the existing application's decision and risk layer.

Supply an `Idempotency-Key` of 16–64 letters, digits, underscores, or hyphens on every write. Generate it once per confirmed intent, preserve it with the original body, and reuse it after a lost HTTP response. Reusing a key for changed input returns `409`.

HTTP `202` means the instruction has a recorded operation; inspect its `status` and `broker_result`. `broker_event` preserves the actual execution event: `executionType=2` is accepted, `3` is filled, and `11` is partially filled. Acceptance is not proof of a fill. A broker rejection is recorded as `broker_rejected`.

An `unknown` status means a disconnect, timeout, cancellation, or process interruption prevented confirmation. **Do not resubmit with a new key.** Inspect the account's positions and deals and check the broker's own interface. A later correlated event can update the record; missing or uncorrelated events require reconciliation. This is durable local duplicate suppression, not a guarantee of broker-side exactly-once execution.

Keep the database and its original encryption key across restarts and upgrades. Do not delete operation records, reset storage, or restore an older database and then assume prior request keys remain protected. Reconcile against the broker after any storage recovery.

### Quotes, history, and scaling

- A quote can be the last available price while a market is closed. Use `broker_timestamp_ms` when supplied, plus the distinct bid/ask receipt times; receipt time alone does not establish market freshness.
- Bid-only and ask-only updates retain the other side and its original receipt time. Reconnecting starts a new subscription; cached prices from the old connection are not reused.
- Quote streams carry snapshots and can coalesce updates for a slow consumer. They are not a lossless tick archive. Streams end on broker disconnection; reconnect through your backend to resubscribe.
- Monetary normalization uses broker `moneyDigits`, with decimal strings. A missing `moneyDigits` leaves normalized balance `null`, avoiding an invented scale. Balance is not equity. Nested raw protocol objects retain their own scaling rules.
- Candle prices decode `low + deltaOpen/deltaHigh/deltaClose`, divide by `100000`, and convert nominal bar minutes to Unix milliseconds. `tick_volume` is a count of ticks, not traded units.
- Deal requests accept at most seven days; candle requests at most 31 days. Respect `hasMore`/`has_more`, split time ranges, and deduplicate history by broker record IDs. No automatic history pagination is claimed.
- Requests use conservative connection pacing below cTrader's published limits. One JSON WSS connection serves the configured environment; app and account authorization are repeated after reconnect. Application heartbeats run every ten seconds. In-flight reads and trades are not silently replayed.

## Existing web application integration

Use [examples/php/NexCTrader.php](examples/php/NexCTrader.php) in the website's PHP backend and [examples/php/ctrader-api.php](examples/php/ctrader-api.php) as a same-origin adapter after mapping it to your existing owner login. The adapter validates the owner, admin status, CSRF token, resource route, and idempotency header. It intentionally fails closed until that mapping and private configuration are set.

[examples/web-client.js](examples/web-client.js) supplies browser-side calls to that PHP adapter. The connector key and OAuth tokens never go in that JavaScript. For non-PHP backends, call the same private REST API and enforce equivalent user ownership and authorization.

The account selector and vault UI is [examples/php/accounts-vault.php](examples/php/accounts-vault.php), with its accompanying JS/CSS. Deploy it alongside the PHP adapter and web client, behind the existing owner login. It intentionally returns 403 before the owner session mapping is configured. This page does not provide a separate login or expose the internal API key.

## Verification

```bash
.venv/bin/python -m unittest discover -v
node --test tests/web-client.test.mjs
```

Tests exercise authorization and callback replay, encrypted storage and wrong-key recovery, deployment separation, volume and money scaling, durable duplicate suppression, concurrent duplicate requests, broker errors, partial prices, reconnects, candle decoding, trading guards, position checks, late fills, and uncertain trade responses. Protocol tests exchange real local WebSocket frames with a deterministic broker simulator. They do not call IC Markets or place real trades. The installer, actual Virtualmin/SELinux behavior, existing app sessions, and real broker approval must be verified on the target host.

Additional vault tests cover encrypted credentials, account/environment binding, idle and absolute expiry, failed-password throttling, master-password/key rotation, atomic failure recovery, stale edits, grant checks, and locks during in-progress unlocks. Browser-client tests verify CSRF headers, in-memory session handling, and explicit reveal requests. The workflow also runs a Chromium interaction test with a mocked PHP API; this does not validate the existing application's login integration or target host.

## Official references

- [IC Markets cTrader ID / Open API access](https://id-ct-sc.icmarkets.com/)
- [Open API application registration](https://help.ctrader.com/open-api/api-application/)
- [Authorization and token exchange](https://help.ctrader.com/open-api/account-authentication/)
- [Demo/live endpoints](https://help.ctrader.com/open-api/proxies-endpoints/)
- [JSON envelope format](https://help.ctrader.com/open-api/sending-receiving-json/)
- [Messages](https://help.ctrader.com/open-api/messages/) and [model/scaling definitions](https://help.ctrader.com/open-api/model-messages/)
- [Connection lifecycle and heartbeat](https://help.ctrader.com/open-api/connection/)
