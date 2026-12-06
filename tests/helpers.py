from pathlib import Path

from cryptography.fernet import Fernet

from app.config import Settings


def settings(directory, **overrides):
    return Settings(**{
        "client_id": "test-client", "client_secret": "test-client-secret",
        "api_key": "test-connector-key-" + "x" * 40,
        "encryption_key": Fernet.generate_key().decode(), "data_dir": Path(directory),
        **overrides,
    })
