import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.fernet import Fernet


def flag(name: str, default: str = "false") -> bool:
    value = os.getenv(name, default).lower()
    if value not in {"true", "false"}:
        raise ValueError(f"{name} must be true or false")
    return value == "true"


@dataclass(frozen=True)
class Settings:
    client_id: str
    client_secret: str
    api_key: str
    encryption_key: str
    public_url: str = "http://localhost:18090"
    environment: str = "demo"
    scope: str = "accounts"
    data_dir: Path = Path("data")
    enable_trading: bool = False
    allow_live_trading: bool = False
    account_ids: frozenset[int] = frozenset()
    max_order_units: Decimal = Decimal("1000")
    request_timeout: float = 15

    def __post_init__(self):
        if len(self.api_key) < 32:
            raise ValueError("CONNECTOR_API_KEY needs at least 32 characters")
        Fernet(self.encryption_key.encode())
        if not self.client_id or not self.client_secret:
            raise ValueError("CTRADER_CLIENT_ID and CTRADER_CLIENT_SECRET are required")
        if self.environment not in {"demo", "live"} or self.scope not in {"accounts", "trading"}:
            raise ValueError("Invalid CTRADER_ENV or CTRADER_SCOPE")
        url = urlsplit(self.public_url)
        local = url.hostname in {"localhost", "127.0.0.1", "::1"}
        if url.scheme != "https" and not (local and url.scheme == "http"):
            raise ValueError("PUBLIC_BASE_URL requires HTTPS except on loopback")
        if url.username or url.password or url.query or url.fragment or url.path not in {"", "/"}:
            raise ValueError("PUBLIC_BASE_URL must be an origin, without credentials or a path")
        if not self.max_order_units.is_finite() or self.max_order_units <= 0:
            raise ValueError("MAX_ORDER_UNITS must be positive and finite")
        if not 1 <= self.request_timeout <= 60:
            raise ValueError("REQUEST_TIMEOUT must be between 1 and 60 seconds")
        if self.enable_trading and (self.scope != "trading" or not self.account_ids):
            raise ValueError("Trading requires CTRADER_SCOPE=trading and ALLOWED_ACCOUNT_IDS")
        if any(x <= 0 or x > 2**63 - 1 for x in self.account_ids):
            raise ValueError("Invalid ALLOWED_ACCOUNT_IDS")

    @property
    def callback_url(self) -> str:
        return self.public_url.rstrip("/") + "/oauth/callback"

    @property
    def websocket_url(self) -> str:
        return f"wss://{self.environment}.ctraderapi.com:5036"

    @property
    def secure_cookie(self) -> bool:
        return self.public_url.startswith("https://")

    @classmethod
    def from_env(cls):
        return cls(
            client_id=os.getenv("CTRADER_CLIENT_ID", ""),
            client_secret=os.getenv("CTRADER_CLIENT_SECRET", ""),
            api_key=os.getenv("CONNECTOR_API_KEY", ""),
            encryption_key=os.getenv("TOKEN_ENCRYPTION_KEY", ""),
            public_url=os.getenv("PUBLIC_BASE_URL", "http://localhost:18090"),
            environment=os.getenv("CTRADER_ENV", "demo"),
            scope=os.getenv("CTRADER_SCOPE", "accounts"),
            data_dir=Path(os.getenv("DATA_DIR", "data")),
            enable_trading=flag("ENABLE_TRADING"),
            allow_live_trading=flag("ALLOW_LIVE_TRADING"),
            account_ids=frozenset(int(x.strip()) for x in os.getenv("ALLOWED_ACCOUNT_IDS", "").split(",") if x.strip()),
            max_order_units=Decimal(os.getenv("MAX_ORDER_UNITS", "1000")),
            request_timeout=float(os.getenv("REQUEST_TIMEOUT", "15")),
        )
