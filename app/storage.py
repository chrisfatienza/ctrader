import fcntl
import hashlib
import json
import os
import secrets
import sqlite3
import time
import uuid
from pathlib import Path

from cryptography.fernet import Fernet

from .errors import APIError


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class Store:
    """One process, one owner. Persistent idempotency records must never be discarded."""

    def __init__(self, directory: Path, encryption_key: str, identity: str = "standalone"):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(directory, 0o700)
        self._lock_file = open(directory / "instance.lock", "a+b")
        try:
            fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock_file.close()
            raise RuntimeError("Only one connector process may use DATA_DIR. Use one Uvicorn worker.") from None
        self.db = sqlite3.connect(directory / "connector.sqlite3", check_same_thread=False)
        os.chmod(directory / "connector.sqlite3", 0o600)
        self.cipher = Fernet(encryption_key.encode())
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS deployment (id INTEGER PRIMARY KEY CHECK (id=1), identity TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS token (id INTEGER PRIMARY KEY CHECK (id=1), data BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS nonce (hash TEXT PRIMARY KEY, kind TEXT NOT NULL, expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS operation (
                id TEXT PRIMARY KEY, idem TEXT UNIQUE NOT NULL, fingerprint TEXT NOT NULL,
                account TEXT NOT NULL, action TEXT NOT NULL, status TEXT NOT NULL,
                result TEXT, created REAL NOT NULL, updated REAL NOT NULL
            );
        """)
        existing = self.db.execute("SELECT identity FROM deployment WHERE id=1").fetchone()
        if existing and existing[0] != identity:
            self.close()
            raise RuntimeError("DATA_DIR belongs to a different client or environment. Choose a separate directory.")
        try:
            self.get_token()  # Refuse a wrong encryption key before changing operation records.
        except Exception:
            self.close()
            raise RuntimeError("Stored tokens cannot be decrypted. Restore the original TOKEN_ENCRYPTION_KEY.") from None
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO deployment VALUES (1, ?)", (identity,))
        # A crash between durable claim and broker response has an uncertain outcome.
        with self.db:
            self.db.execute("UPDATE operation SET status='unknown' WHERE status='dispatching'")

    def close(self):
        self.db.close()
        fcntl.flock(self._lock_file, fcntl.LOCK_UN)
        self._lock_file.close()

    def get_token(self):
        row = self.db.execute("SELECT data FROM token WHERE id=1").fetchone()
        return json.loads(self.cipher.decrypt(row[0])) if row else None

    def put_token(self, token: dict):
        data = self.cipher.encrypt(json.dumps(token).encode())
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO token VALUES (1, ?)", (data,))

    def delete_token(self):
        with self.db:
            self.db.execute("DELETE FROM token")

    def issue_nonce(self, kind: str, lifetime: int = 300):
        value = secrets.token_urlsafe(32)
        with self.db:
            self.db.execute("DELETE FROM nonce WHERE expires < ?", (time.time(),))
            self.db.execute("INSERT INTO nonce VALUES (?, ?, ?)", (digest(value), kind, time.time() + lifetime))
        return value

    def consume_nonce(self, value: str, kind: str):
        with self.db:
            row = self.db.execute("SELECT kind, expires FROM nonce WHERE hash=?", (digest(value),)).fetchone()
            if not row or row[0] != kind or row[1] < time.time():
                raise APIError(400, "INVALID_AUTH_SESSION", "Authorization session is missing, expired, or already used.")
            self.db.execute("DELETE FROM nonce WHERE hash=?", (digest(value),))

    def claim_operation(self, idem: str, account: int, action: str, payload: dict):
        existing = self.find_operation(idem, account, action, payload)
        if existing:
            return existing, False
        fingerprint = digest(json.dumps([str(account), action, payload], sort_keys=True, separators=(",", ":")))
        operation_id = str(uuid.uuid4())
        now = time.time()
        with self.db:
            self.db.execute(
                "INSERT INTO operation VALUES (?, ?, ?, ?, ?, 'dispatching', NULL, ?, ?)",
                (operation_id, idem, fingerprint, str(account), action, now, now),
            )
        return self.operation(operation_id), True

    def find_operation(self, idem: str, account: int, action: str, payload: dict):
        fingerprint = digest(json.dumps([str(account), action, payload], sort_keys=True, separators=(",", ":")))
        row = self.db.execute("SELECT id, fingerprint FROM operation WHERE idem=?", (idem,)).fetchone()
        if row and row[1] != fingerprint:
            raise APIError(409, "IDEMPOTENCY_CONFLICT", "This Idempotency-Key was already used for a different request.")
        return self.operation(row[0]) if row else None

    def operation(self, operation_id: str):
        row = self.db.execute(
            "SELECT id, account, action, status, result, created, updated FROM operation WHERE id=?", (operation_id,)
        ).fetchone()
        if not row:
            raise APIError(404, "OPERATION_NOT_FOUND", "Operation not found.")
        return dict(operation_id=row[0], account_id=row[1], action=row[2], status=row[3],
                    broker_result=json.loads(row[4]) if row[4] else None, created_at=row[5], updated_at=row[6])

    def update_operation(self, operation_id: str, status: str, result: dict):
        with self.db:
            self.db.execute("UPDATE operation SET status=?, result=?, updated=? WHERE id=?",
                            (status, json.dumps(result), time.time(), operation_id))

    def record_event(self, operation_id: str, account_id: str, payload: dict, rejected: bool = False):
        row = self.db.execute("SELECT account FROM operation WHERE id=?", (operation_id,)).fetchone()
        if row and row[0] == account_id:
            self.update_operation(operation_id, "broker_rejected" if rejected else "broker_event", payload)
