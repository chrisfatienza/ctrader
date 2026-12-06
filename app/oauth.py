import asyncio
import time
from urllib.parse import urlencode

import httpx

from .errors import APIError


class OAuth:
    def __init__(self, settings, store, connection, *, http=None):
        self.settings, self.store, self.connection = settings, store, connection
        self.http = http or httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False)
        self._lock = asyncio.Lock()

    def authorization_url(self, state: str):
        return "https://id.ctrader.com/my/settings/openapi/grantingaccess/?" + urlencode({
            "client_id": self.settings.client_id, "redirect_uri": self.settings.callback_url,
            "scope": self.settings.scope, "product": "web", "state": state,
        })

    async def _exchange(self, params: dict):
        # cTrader documents credentials in this HTTPS query. Never log request URLs.
        params = {**params, "client_id": self.settings.client_id, "client_secret": self.settings.client_secret}
        try:
            response = await self.http.get("https://openapi.ctrader.com/apps/token", params=params,
                                           headers={"Accept": "application/json"})
            response.raise_for_status()
            data = response.json()
            ttl = int(data["expiresIn"])
            if (not isinstance(data.get("accessToken"), str) or not data["accessToken"]
                    or not isinstance(data.get("refreshToken"), str) or not data["refreshToken"]
                    or data.get("errorCode") or not 120 < ttl <= 366 * 86400):
                raise ValueError("Invalid token response")
            return {"accessToken": data["accessToken"], "refreshToken": data["refreshToken"],
                    "expires_at": time.time() + ttl}
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise APIError(502, "TOKEN_EXCHANGE_FAILED", "Token exchange failed. Start a new authorization session.") from None

    async def accept_code(self, code: str):
        async with self._lock:
            token = await self._exchange({"grant_type": "authorization_code", "code": code,
                                          "redirect_uri": self.settings.callback_url})
            await self.connection.close()
            self.store.put_token(token)

    async def access_token(self):
        async with self._lock:
            token = self.store.get_token()
            if not token or token.get("needs_reauthorization"):
                raise APIError(401, "CTRADER_AUTH_REQUIRED", "Authorize this connector with your cTrader ID first.")
            if token["expires_at"] <= time.time() + 120:
                try:
                    refreshed = await self._exchange({"grant_type": "refresh_token", "refresh_token": token["refreshToken"]})
                    self.store.put_token(refreshed)  # Persist rotated tokens before serving them.
                except BaseException:
                    # A lost refresh response may have already rotated the broker token.
                    token["needs_reauthorization"] = True
                    self.store.put_token(token)
                    await self.connection.close()
                    raise
                await self.connection.close()
                token = refreshed
            return token["accessToken"]

    async def disconnect(self):
        async with self._lock:
            await self.connection.close()
            self.store.delete_token()

    async def close(self):
        await self.http.aclose()
