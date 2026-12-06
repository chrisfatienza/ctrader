import asyncio
import hmac
import json
import logging
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from .config import Settings
from .errors import APIError
from .oauth import OAuth
from .service import Service
from .storage import Store
from .transport import CTraderConnection
from .values import public_payload

ID = Annotated[int, Path(gt=0, le=2**63 - 1)]
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=16, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")]
Units = Annotated[Decimal, Field(gt=0, le=Decimal("1000000000000"), max_digits=15, decimal_places=2, allow_inf_nan=False)]
Distance = Annotated[Decimal, Field(gt=0, le=Decimal("1000000000"), max_digits=15, decimal_places=5, allow_inf_nan=False)]
Period = Literal["M1", "M2", "M3", "M4", "M5", "M10", "M15", "M30", "H1", "H4", "H12", "D1", "W1", "MN1"]
Environment = Literal["demo", "live"]
VaultSessionHeader = Annotated[str | None, Header(alias="X-Vault-Session", min_length=40, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")]
MasterPassword = Annotated[SecretStr, Field(min_length=14, max_length=256)]


class VaultPassword(BaseModel):
    model_config = ConfigDict(extra="forbid")
    master_password: MasterPassword


class VaultPasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: MasterPassword
    new_password: MasterPassword


class VaultSecret(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0, le=2**63 - 1)
    label: str = Field(default="Account credential", max_length=100)
    username: str = Field(default="", max_length=254)
    password: SecretStr = Field(min_length=1, max_length=4096)
    server: str = Field(default="", max_length=200)
    notes: str = Field(default="", max_length=1000)


class MarketOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol_id: int = Field(gt=0, le=2**63 - 1)
    side: Literal["BUY", "SELL"]
    units: Units
    label: str = Field(default="NexSightS Web", max_length=100)
    stop_loss_distance: Distance | None = None
    take_profit_distance: Distance | None = None


class ClosePosition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    units: Units


def create_app(settings: Settings | None = None, *, service_factory=None):
    cfg = settings or Settings.from_env()
    for logger in ("httpx", "httpcore", "websockets"):
        logging.getLogger(logger).setLevel(logging.WARNING)

    @asynccontextmanager
    async def lifespan(app):
        store = Store(cfg.data_dir, cfg.encryption_key, identity=cfg.client_id + ":" + cfg.environment)
        connection = CTraderConnection(cfg)
        oauth = OAuth(cfg, store, connection)
        app.state.service = service_factory(cfg, store, connection, oauth) if service_factory else Service(cfg, store, connection, oauth)
        try:
            yield
        finally:
            await app.state.service.close()
            store.close()

    app = FastAPI(title="NexSightS IC Markets cTrader Connector", version="1.1.0", lifespan=lifespan,
                  description="Private single-owner backend. Keep its bearer key out of browser JavaScript. Defaults: demo, read only.")
    bearer = HTTPBearer(auto_error=False)

    async def authorize(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
        if (not credentials or credentials.scheme.lower() != "bearer"
                or not hmac.compare_digest(credentials.credentials.encode(), cfg.api_key.encode())):
            raise APIError(401, "UNAUTHORIZED", "A valid server-side connector bearer key is required.")

    async def service(request: Request):
        return request.app.state.service

    Svc = Annotated[Service, Depends(service)]
    secure = [Depends(authorize)]

    @app.exception_handler(APIError)
    async def handle_api_error(request, exc):
        return JSONResponse(status_code=exc.status, content={"error": {"code": exc.code, "message": exc.message}},
                            headers={"WWW-Authenticate": "Bearer"} if exc.status == 401 else None)

    @app.exception_handler(RequestValidationError)
    async def handle_validation(request, exc):
        # FastAPI's default validation response can echo an authorization code or arbitrary request bodies.
        fields = [{"field": ".".join(str(x) for x in e["loc"]), "type": e["type"]} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"error": {"code": "INVALID_REQUEST", "fields": fields}})

    @app.middleware("http")
    async def private_responses(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'" if request.url.path.startswith("/oauth") else "frame-ancestors 'none'"
        return response

    @app.get("/healthz", tags=["status"])
    async def health():
        return {"status": "ok"}  # Process liveness only; does not claim broker connectivity.

    @app.get("/api/v1/status", dependencies=secure, tags=["status"])
    async def status(svc: Svc):
        token = svc.store.get_token()
        return {"environment": cfg.environment, "connected": svc.connection.connected,
                "token_stored": bool(token), "reauthorization_required": bool(token and token.get("needs_reauthorization")),
                "trading_enabled": cfg.enable_trading, "live_trading_allowed": cfg.allow_live_trading}

    @app.post("/api/v1/auth/start", dependencies=secure, tags=["authorization"])
    async def start(svc: Svc):
        ticket = svc.store.issue_nonce("ticket", 60)
        return {"connect_url": cfg.public_url.rstrip("/") + "/oauth/connect?ticket=" + ticket, "expires_in": 60}

    @app.get("/oauth/connect", include_in_schema=False)
    async def connect_browser(svc: Svc, ticket: str = Query(min_length=20, max_length=200)):
        svc.store.consume_nonce(ticket, "ticket")
        state = svc.store.issue_nonce("state", 300)
        response = RedirectResponse(svc.oauth.authorization_url(state), status_code=303)
        response.set_cookie("ctrader_oauth_state", state, max_age=300, secure=cfg.secure_cookie,
                            httponly=True, samesite="lax", path="/oauth")
        return response

    @app.get("/oauth/callback", include_in_schema=False)
    async def callback(request: Request, svc: Svc, state: str = Query(min_length=20, max_length=200),
                       code: str | None = Query(default=None, max_length=4096),
                       error: str | None = Query(default=None, max_length=200)):
        cookie = request.cookies.get("ctrader_oauth_state", "")
        if not cookie or not hmac.compare_digest(cookie.encode(), state.encode()):
            raise APIError(400, "OAUTH_STATE_MISMATCH", "Authorization does not match this browser session. Start again.")
        svc.store.consume_nonce(state, "state")
        if error or not code:
            raise APIError(400, "AUTHORIZATION_DENIED", "cTrader authorization was declined or returned no code.")
        await svc.oauth.accept_code(code)
        svc.vault.lock()
        response = PlainTextResponse("cTrader authorization completed. Return to your web application.")
        response.delete_cookie("ctrader_oauth_state", path="/oauth", secure=cfg.secure_cookie, httponly=True, samesite="lax")
        return response

    @app.delete("/api/v1/auth", dependencies=secure, tags=["authorization"])
    async def disconnect(svc: Svc):
        svc.vault.lock()
        await svc.oauth.disconnect()
        return {"disconnected": True, "note": "Local tokens deleted. To revoke the grant, remove the app in cTrader ID."}

    @app.get("/api/v1/accounts", dependencies=secure, tags=["accounts"])
    async def accounts(svc: Svc):
        return await svc.accounts()

    @app.get("/api/v1/accounts/catalog", dependencies=secure, tags=["accounts"])
    async def account_catalog(svc: Svc, refresh: bool = False):
        return await svc.accounts_catalog(refresh=refresh)

    @app.get("/api/v1/vault/status", dependencies=secure, tags=["vault"])
    async def vault_status(svc: Svc, vault_session: VaultSessionHeader = None):
        return svc.vault.status(vault_session)

    @app.post("/api/v1/vault/setup", status_code=201, dependencies=secure, tags=["vault"])
    async def vault_setup(body: VaultPassword, svc: Svc):
        return await svc.vault.setup(body.master_password.get_secret_value())

    @app.post("/api/v1/vault/unlock", dependencies=secure, tags=["vault"])
    async def vault_unlock(body: VaultPassword, svc: Svc):
        return await svc.vault.unlock(body.master_password.get_secret_value())

    @app.post("/api/v1/vault/lock", dependencies=secure, tags=["vault"])
    async def vault_lock(svc: Svc):
        return svc.vault.lock()

    @app.post("/api/v1/vault/password", dependencies=secure, tags=["vault"])
    async def vault_change_password(body: VaultPasswordChange, svc: Svc, vault_session: VaultSessionHeader = None):
        return await svc.vault.change_password(vault_session, body.current_password.get_secret_value(), body.new_password.get_secret_value())

    @app.get("/api/v1/vault/entries", dependencies=secure, tags=["vault"])
    async def vault_entries(svc: Svc):
        return {"entries": svc.vault.entries()}

    @app.get("/api/v1/vault/audit", dependencies=secure, tags=["vault"])
    async def vault_audit(svc: Svc, limit: int = Query(default=50, ge=1, le=200)):
        return {"events": svc.vault.audit(limit)}

    @app.put("/api/v1/vault/accounts/{environment}/{account_id}", dependencies=secure, tags=["vault"])
    async def vault_save_secret(environment: Environment, account_id: ID, body: VaultSecret, svc: Svc,
                                vault_session: VaultSessionHeader = None):
        svc.vault._session(vault_session, touch=False)  # Reject a locked vault before attempting broker access.
        await svc.require_granted_mapping(environment, account_id)
        value = body.model_dump(exclude={"expected_version", "password"})
        value["password"] = body.password.get_secret_value()
        return svc.vault.write(vault_session, environment, account_id, value, body.expected_version)

    @app.post("/api/v1/vault/accounts/{environment}/{account_id}/reveal", dependencies=secure, tags=["vault"])
    async def vault_reveal_secret(environment: Environment, account_id: ID, svc: Svc,
                                  vault_session: VaultSessionHeader = None):
        return svc.vault.reveal(vault_session, environment, account_id)

    @app.delete("/api/v1/vault/accounts/{environment}/{account_id}", dependencies=secure, tags=["vault"])
    async def vault_delete_secret(environment: Environment, account_id: ID, svc: Svc,
                                  expected_version: int = Query(ge=1, le=2**63 - 1), vault_session: VaultSessionHeader = None):
        return svc.vault.delete(vault_session, environment, account_id, expected_version)

    @app.get("/api/v1/accounts/{account_id}", dependencies=secure, tags=["accounts"])
    async def account(account_id: ID, svc: Svc):
        return await svc.summary(account_id)

    @app.get("/api/v1/accounts/{account_id}/state", dependencies=secure, tags=["accounts"])
    async def account_state(account_id: ID, svc: Svc):
        return await svc.state(account_id)

    @app.get("/api/v1/accounts/{account_id}/pnl", dependencies=secure, tags=["accounts"])
    async def account_pnl(account_id: ID, svc: Svc):
        return await svc.pnl(account_id)

    @app.get("/api/v1/accounts/{account_id}/symbols", dependencies=secure, tags=["market data"])
    async def symbols(account_id: ID, svc: Svc):
        return await svc.symbols(account_id)

    @app.get("/api/v1/accounts/{account_id}/symbols/{symbol_id}", dependencies=secure, tags=["market data"])
    async def symbol(account_id: ID, symbol_id: ID, svc: Svc):
        return public_payload(await svc.symbol(account_id, symbol_id))

    @app.get("/api/v1/accounts/{account_id}/quotes/{symbol_id}", dependencies=secure, tags=["market data"])
    async def quote(account_id: ID, symbol_id: ID, svc: Svc):
        return await svc.quote(account_id, symbol_id)

    @app.get("/api/v1/accounts/{account_id}/quotes/{symbol_id}/stream", dependencies=secure, tags=["market data"])
    async def quote_stream(account_id: ID, symbol_id: ID, request: Request, svc: Svc):
        await svc.symbol(account_id, symbol_id)

        async def events():
            try:
                async with svc.quotes.subscribe(account_id, symbol_id) as queue:
                    yield "retry: 3000\n\n"
                    while not await request.is_disconnected():
                        try:
                            event = await asyncio.wait_for(queue.get(), 10)
                        except TimeoutError:
                            yield ": heartbeat\n\n"
                            continue
                        if event is None:
                            yield 'event: disconnected\ndata: {"reconnect":true}\n\n'
                            return
                        yield "event: quote\ndata: " + json.dumps(event) + "\n\n"
            except APIError as exc:
                yield "event: error\ndata: " + json.dumps({"code": exc.code}) + "\n\n"

        return StreamingResponse(events(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    @app.get("/api/v1/accounts/{account_id}/deals", dependencies=secure, tags=["history"])
    async def deals(account_id: ID, svc: Svc, from_ms: int = Query(ge=0), to_ms: int = Query(gt=0),
                    limit: int = Query(default=500, ge=1, le=1000)):
        return await svc.deals(account_id, from_ms, to_ms, limit)

    @app.get("/api/v1/accounts/{account_id}/candles/{symbol_id}", dependencies=secure, tags=["history"])
    async def candles(account_id: ID, symbol_id: ID, svc: Svc, from_ms: int = Query(ge=0), to_ms: int = Query(gt=0),
                      period: Period = "M1", limit: int = Query(default=100, ge=1, le=500)):
        return await svc.candles(account_id, symbol_id, period, from_ms, to_ms, limit)

    @app.post("/api/v1/accounts/{account_id}/orders/market", status_code=202, dependencies=secure, tags=["trading"])
    async def order(account_id: ID, body: MarketOrder, svc: Svc, idempotency_key: Key):
        return await svc.market_order(account_id, body, idempotency_key)

    @app.post("/api/v1/accounts/{account_id}/positions/{position_id}/close", status_code=202, dependencies=secure, tags=["trading"])
    async def close_position(account_id: ID, position_id: ID, body: ClosePosition, svc: Svc, idempotency_key: Key):
        return await svc.close_position(account_id, position_id, body, idempotency_key)

    @app.get("/api/v1/operations/{operation_id}", dependencies=secure, tags=["trading"])
    async def operation(operation_id: str, svc: Svc):
        return svc.store.operation(operation_id)

    return app
