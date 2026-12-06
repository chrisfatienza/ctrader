import asyncio
import tempfile
import time
import unittest
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi.testclient import TestClient

from app.errors import APIError
from app.main import create_app
from app.oauth import OAuth
from app.storage import Store
from tests.helpers import settings


class APITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = settings(self.tmp.name)
        self.app = create_app(self.cfg)
        self.context = TestClient(self.app, base_url="http://localhost:18090", follow_redirects=False)
        self.client = self.context.__enter__()
        self.headers = {"Authorization": "Bearer " + self.cfg.api_key}

    def tearDown(self):
        self.context.__exit__(None, None, None)
        self.tmp.cleanup()

    def test_auth_and_broker_status_do_not_confuse_liveness(self):
        self.assertEqual(self.client.get("/healthz").json(), {"status": "ok"})
        self.assertEqual(self.client.get("/api/v1/status").status_code, 401)
        result = self.client.get("/api/v1/status", headers=self.headers)
        self.assertEqual(result.status_code, 200)
        self.assertFalse(result.json()["connected"])
        self.assertFalse(result.json()["token_stored"])
        self.assertEqual(result.headers["cache-control"], "no-store")
        self.assertNotIn("accessToken", result.text)

    def auth_session(self):
        start = self.client.post("/api/v1/auth/start", headers=self.headers)
        connect = self.client.get(start.json()["connect_url"])
        self.assertEqual(connect.status_code, 303)
        self.assertIn("HttpOnly", connect.headers["set-cookie"])
        state = parse_qs(urlsplit(connect.headers["location"]).query)["state"][0]
        return start.json()["connect_url"], state

    def test_ticket_one_time_and_cookie_bound_callback_rejects_tampering(self):
        url, state = self.auth_session()
        self.assertEqual(self.client.get(url).status_code, 400)
        forged = "a" * len(state)
        self.assertEqual(self.client.get("/oauth/callback", params={"state": forged, "code": "test"}).status_code, 400)
        self.app.state.service.oauth._exchange = AsyncMock(return_value={
            "accessToken": "test-only-access", "refreshToken": "test-only-refresh", "expires_at": time.time() + 3600})
        accepted = self.client.get("/oauth/callback", params={"state": state, "code": "valid-test-code"})
        self.assertEqual(accepted.status_code, 200)
        self.assertNotIn("test-only-access", accepted.text)
        replay = self.client.get("/oauth/callback", params={"state": state, "code": "valid-test-code"})
        self.assertEqual(replay.status_code, 400)
        self.assertEqual(self.app.state.service.oauth._exchange.await_count, 1)

    def test_callback_never_accepts_missing_state(self):
        self.auth_session()
        self.assertEqual(self.client.get("/oauth/callback?code=do-not-echo-this-code").status_code, 422)

    def test_validation_does_not_echo_sensitive_input(self):
        result = self.client.post("/api/v1/accounts/7/orders/market", headers={**self.headers, "Idempotency-Key": "test-key-123456789"},
                                  json={"symbol_id": 42, "side": "secret-private-input", "units": "1"})
        self.assertEqual(result.status_code, 422)
        self.assertNotIn("secret-private-input", result.text)

    def test_orders_disabled_before_broker_authentication(self):
        result = self.client.post("/api/v1/accounts/7/orders/market", headers={**self.headers, "Idempotency-Key": "test-key-123456789"},
                                  json={"symbol_id": 42, "side": "BUY", "units": "1000"})
        self.assertEqual(result.status_code, 403)
        self.assertEqual(result.json()["error"]["code"], "TRADING_DISABLED")

    def test_schema_exposes_bearer_and_idempotency_requirements(self):
        schema = self.app.openapi()
        route = schema["paths"]["/api/v1/accounts/{account_id}/orders/market"]["post"]
        self.assertTrue(route["security"])
        self.assertTrue(any(x["name"] == "Idempotency-Key" and x["required"] for x in route["parameters"]))


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = settings(self.tmp.name)
        self.store = Store(self.cfg.data_dir, self.cfg.encryption_key)
        self.connection = AsyncMock()

    async def asyncTearDown(self):
        self.store.close()
        self.tmp.cleanup()

    async def test_concurrent_refresh_rotates_and_persists_once(self):
        count = 0

        def handler(request):
            nonlocal count
            count += 1
            self.assertEqual(request.url.params["refresh_token"], "old-refresh")
            return httpx.Response(200, json={"accessToken": "new-access", "refreshToken": "new-refresh", "expiresIn": 3600})

        self.store.put_token({"accessToken": "old-access", "refreshToken": "old-refresh", "expires_at": 0})
        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        oauth = OAuth(self.cfg, self.store, self.connection, http=http)
        try:
            results = await asyncio.gather(oauth.access_token(), oauth.access_token(), oauth.access_token())
            self.assertEqual(results, ["new-access"] * 3)
            self.assertEqual(count, 1)
            self.assertEqual(self.store.get_token()["refreshToken"], "new-refresh")
        finally:
            await oauth.close()

    async def test_uncertain_refresh_fails_closed_without_retry(self):
        count = 0

        def handler(request):
            nonlocal count
            count += 1
            raise httpx.ReadTimeout("test timeout")

        self.store.put_token({"accessToken": "old-access", "refreshToken": "old-refresh", "expires_at": 0})
        oauth = OAuth(self.cfg, self.store, self.connection,
                      http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        try:
            with self.assertRaises(APIError):
                await oauth.access_token()
            with self.assertRaises(APIError) as ctx:
                await oauth.access_token()
            self.assertEqual(ctx.exception.code, "CTRADER_AUTH_REQUIRED")
            self.assertEqual(count, 1)
        finally:
            await oauth.close()
