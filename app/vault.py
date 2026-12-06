"""Single-owner password vault. OAuth tokens remain in the separate service token store."""
import asyncio
import contextlib
import hmac
import json
import math
import secrets
import time
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

from .errors import APIError
from .storage import digest


@dataclass
class VaultSession:
    key: bytearray
    created: float
    last_used: float


class Vault:
    IDLE_SECONDS = 600
    ABSOLUTE_SECONDS = 3600
    MAX_SESSIONS = 4
    MAX_ENTRIES = 1000

    def __init__(self, settings, store):
        self.store = store
        self.identity = json.dumps(["nexsights-vault", 1, settings.client_id, settings.environment], separators=(",", ":")).encode()
        self.sessions = {}
        self._kdf_lock = asyncio.Lock()
        self._clock = time.monotonic
        self._epoch = 0
        self._worker = None
        store.db.executescript("""
            CREATE TABLE IF NOT EXISTS vault_header (
                id INTEGER PRIMARY KEY CHECK (id=1), format INTEGER NOT NULL,
                salt BLOB NOT NULL, wrapped_key BLOB NOT NULL, created REAL NOT NULL,
                updated REAL NOT NULL, failures INTEGER NOT NULL DEFAULT 0, blocked_until REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS vault_secret (
                environment TEXT NOT NULL CHECK (environment IN ('demo','live')),
                account TEXT NOT NULL, version INTEGER NOT NULL, ciphertext BLOB NOT NULL,
                created REAL NOT NULL, updated REAL NOT NULL, PRIMARY KEY(environment, account)
            );
            CREATE TABLE IF NOT EXISTS vault_audit (
                id INTEGER PRIMARY KEY, timestamp REAL NOT NULL, action TEXT NOT NULL,
                environment TEXT, account TEXT, success INTEGER NOT NULL
            );
        """)
        self._sweeper = asyncio.create_task(self._sweep())

    @staticmethod
    def _derive(password: str, salt: bytes):
        return Argon2id(salt=salt, length=32, iterations=3, lanes=4, memory_cost=64 * 1024).derive(password.encode("utf-8"))

    async def _kdf(self, password: str, salt: bytes):
        if self._worker is not None and not self._worker.done():
            raise APIError(429, "VAULT_BUSY", "A previous password derivation is still finishing.")
        worker = asyncio.create_task(asyncio.to_thread(self._derive, password, salt))
        self._worker = worker

        def finished(task):
            if self._worker is task:
                self._worker = None
            if not task.cancelled():
                task.exception()  # Consume failures even if its HTTP caller was cancelled.

        worker.add_done_callback(finished)
        try:
            # Cancelling an HTTP request cannot stop OpenSSL's worker thread. Keep it
            # tracked and reject new KDF work until that thread has actually finished.
            return await asyncio.shield(worker)
        except (UnsupportedAlgorithm, MemoryError):
            raise APIError(503, "VAULT_KDF_UNAVAILABLE", "The host cannot run the vault's Argon2id parameters. Check crypto support and available memory.") from None

    def _check_epoch(self, epoch):
        if epoch != self._epoch:
            raise APIError(423, "VAULT_LOCKED", "The vault was locked during this request. Start again.")

    @staticmethod
    def _encrypt(key: bytes, plaintext: bytes, aad: bytes):
        nonce = secrets.token_bytes(12)
        return nonce + AESGCM(key).encrypt(nonce, plaintext, aad)

    @staticmethod
    def _decrypt(key: bytes, ciphertext: bytes, aad: bytes):
        return AESGCM(key).decrypt(ciphertext[:12], ciphertext[12:], aad)

    def _entry_aad(self, environment: str, account: str, version: int):
        return self.identity + json.dumps(["entry", environment, account, version], separators=(",", ":")).encode()

    def _header(self):
        row = self.store.db.execute("SELECT format,salt,wrapped_key,failures,blocked_until FROM vault_header WHERE id=1").fetchone()
        if row and (row[0] != 1 or len(row[1]) != 16 or len(row[2]) != 60):
            raise APIError(500, "VAULT_CORRUPT", "Vault header is invalid. Restore a verified backup.")
        return row

    def _audit(self, action: str, success=True, environment=None, account=None):
        self.store.db.execute("INSERT INTO vault_audit(timestamp,action,environment,account,success) VALUES (?,?,?,?,?)",
                              (time.time(), action, environment, account, int(success)))

    def _check_backoff(self, header):
        if header[4] > time.time():
            retry = max(1, math.ceil(header[4] - time.time()))
            raise APIError(429, "VAULT_THROTTLED", f"Too many incorrect master passwords. Retry after {retry} seconds.")

    def _failed_password(self):
        header = self._header()
        failures = header[3] + 1
        delay = min(900, 60 * 2 ** min(failures - 5, 4)) if failures >= 5 else 0
        with self.store.db:
            self.store.db.execute("UPDATE vault_header SET failures=?, blocked_until=? WHERE id=1",
                                  (failures, time.time() + delay if delay else 0))
            self._audit("unlock_denied", False)
        raise APIError(403, "VAULT_UNLOCK_FAILED", "The master password could not unlock this vault.")

    async def _verified_key(self, password: str):
        epoch = self._epoch
        header = self._header()
        if not header:
            raise APIError(409, "VAULT_NOT_CONFIGURED", "Create a vault master password first.")
        self._check_backoff(header)
        wrapping_key = await self._kdf(password, header[1])
        self._check_epoch(epoch)
        try:
            key = self._decrypt(wrapping_key, header[2], self.identity + b"/key")
        except InvalidTag:
            self._failed_password()
        return key

    @staticmethod
    def _wipe(session):
        session.key[:] = b"\0" * len(session.key)

    def _prune(self):
        now = self._clock()
        for token, session in list(self.sessions.items()):
            if now - session.last_used >= self.IDLE_SECONDS or now - session.created >= self.ABSOLUTE_SECONDS:
                self._wipe(self.sessions.pop(token))

    def _session(self, token: str | None, *, touch=True):
        self._prune()
        session = self.sessions.get(digest(token)) if token else None
        if session is None:
            raise APIError(423, "VAULT_LOCKED", "Unlock the vault with its master password first.")
        if touch:
            session.last_used = self._clock()
        return session

    def _new_session(self, key: bytes):
        self._prune()
        if len(self.sessions) >= self.MAX_SESSIONS:
            oldest = min(self.sessions, key=lambda token: self.sessions[token].created)
            self._wipe(self.sessions.pop(oldest))
        token = secrets.token_urlsafe(32)
        now = self._clock()
        self.sessions[digest(token)] = VaultSession(bytearray(key), now, now)
        return {"vault_session": token, "idle_timeout_seconds": self.IDLE_SECONDS,
                "absolute_timeout_seconds": self.ABSOLUTE_SECONDS}

    async def setup(self, password: str):
        if self._kdf_lock.locked():
            raise APIError(429, "VAULT_BUSY", "Another vault password operation is in progress.")
        async with self._kdf_lock:
            epoch = self._epoch
            if self._header():
                raise APIError(409, "VAULT_ALREADY_CONFIGURED", "The vault already has a master password.")
            salt, key = secrets.token_bytes(16), AESGCM.generate_key(bit_length=256)
            wrapping_key = await self._kdf(password, salt)
            self._check_epoch(epoch)
            wrapped = self._encrypt(wrapping_key, key, self.identity + b"/key")
            now = time.time()
            with self.store.db:
                self.store.db.execute("INSERT INTO vault_header VALUES (1,1,?,?,?,?,0,0)", (salt, wrapped, now, now))
                self._audit("setup")
            return self._new_session(key)

    async def unlock(self, password: str):
        if self._kdf_lock.locked():
            raise APIError(429, "VAULT_BUSY", "Another vault password operation is in progress.")
        async with self._kdf_lock:
            epoch = self._epoch
            key = await self._verified_key(password)
            self._check_epoch(epoch)
            with self.store.db:
                self.store.db.execute("UPDATE vault_header SET failures=0,blocked_until=0 WHERE id=1")
                self._audit("unlock")
            return self._new_session(key)

    def lock(self, *, audit=True):
        self._epoch += 1
        for session in self.sessions.values():
            self._wipe(session)
        self.sessions.clear()
        if audit:
            with self.store.db:
                self._audit("lock")
        return {"locked": True}

    def status(self, token: str | None = None):
        header = self._header()
        self._prune()
        session = self.sessions.get(digest(token)) if token else None
        remaining = min(self.IDLE_SECONDS - (self._clock() - session.last_used),
                        self.ABSOLUTE_SECONDS - (self._clock() - session.created)) if session else 0
        count = self.store.db.execute("SELECT COUNT(*) FROM vault_secret").fetchone()[0]
        return {"configured": header is not None, "locked": session is None, "entries": count,
                "expires_in_seconds": max(0, math.floor(remaining)),
                "retry_after_seconds": max(0, math.ceil(header[4] - time.time())) if header else 0}

    def entries(self):
        rows = self.store.db.execute("SELECT environment,account,version,created,updated FROM vault_secret ORDER BY environment,account").fetchall()
        return [{"environment": r[0], "account_id": r[1], "version": r[2], "created_at": r[3], "updated_at": r[4]} for r in rows]

    def audit(self, limit=50):
        rows = self.store.db.execute("SELECT id,timestamp,action,environment,account,success FROM vault_audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{"id": r[0], "timestamp": r[1], "action": r[2], "environment": r[3], "account_id": r[4], "success": bool(r[5])} for r in rows]

    def write(self, token: str | None, environment: str, account: int, value: dict, expected_version: int):
        session = self._session(token)
        account = str(account)
        row = self.store.db.execute("SELECT version,created FROM vault_secret WHERE environment=? AND account=?", (environment, account)).fetchone()
        version = row[0] if row else 0
        if version != expected_version:
            raise APIError(409, "VAULT_VERSION_CONFLICT", "This mapping changed. Refresh before saving it again.")
        if not row and self.store.db.execute("SELECT COUNT(*) FROM vault_secret").fetchone()[0] >= self.MAX_ENTRIES:
            raise APIError(409, "VAULT_FULL", "The vault entry limit has been reached.")
        new_version = version + 1
        data = self._encrypt(bytes(session.key), json.dumps(value, separators=(",", ":")).encode(),
                             self._entry_aad(environment, account, new_version))
        now = time.time()
        with self.store.db:
            self.store.db.execute("INSERT OR REPLACE INTO vault_secret VALUES (?,?,?,?,?,?)",
                                  (environment, account, new_version, data, row[1] if row else now, now))
            self._audit("secret_saved", environment=environment, account=account)
        return {"environment": environment, "account_id": account, "version": new_version, "saved": True}

    def reveal(self, token: str | None, environment: str, account: int):
        session = self._session(token)
        account = str(account)
        row = self.store.db.execute("SELECT version,ciphertext FROM vault_secret WHERE environment=? AND account=?", (environment, account)).fetchone()
        if not row:
            raise APIError(404, "VAULT_SECRET_NOT_FOUND", "There is no saved secret for this account and environment.")
        try:
            value = json.loads(self._decrypt(bytes(session.key), row[1], self._entry_aad(environment, account, row[0])))
        except (InvalidTag, ValueError):
            with self.store.db:
                self._audit("integrity_failed", False, environment, account)
            raise APIError(500, "VAULT_INTEGRITY_FAILED", "The saved secret failed integrity verification.") from None
        with self.store.db:
            self._audit("secret_revealed", environment=environment, account=account)
        return {"environment": environment, "account_id": account, "version": row[0], "secret": value}

    def delete(self, token: str | None, environment: str, account: int, expected_version: int):
        self._session(token)
        with self.store.db:
            cursor = self.store.db.execute("DELETE FROM vault_secret WHERE environment=? AND account=? AND version=?",
                                           (environment, str(account), expected_version))
            if cursor.rowcount != 1:
                raise APIError(409, "VAULT_VERSION_CONFLICT", "This mapping changed or is missing. Refresh before deleting it.")
            self._audit("secret_deleted", environment=environment, account=str(account))
        return {"deleted": True, "environment": environment, "account_id": str(account)}

    async def change_password(self, token: str | None, current: str, new: str):
        self._session(token, touch=False)
        if self._kdf_lock.locked():
            raise APIError(429, "VAULT_BUSY", "Another vault password operation is in progress.")
        async with self._kdf_lock:
            old_key = await self._verified_key(current)
            session = self._session(token, touch=False)
            if not hmac.compare_digest(old_key, session.key):
                raise APIError(423, "VAULT_LOCKED", "The vault session is no longer current.")
            salt, new_key = secrets.token_bytes(16), AESGCM.generate_key(bit_length=256)
            wrapping_key = await self._kdf(new, salt)
            self._session(token, touch=False)  # A lock/expiry during KDF work must remain effective.
            wrapped = self._encrypt(wrapping_key, new_key, self.identity + b"/key")
            rows = self.store.db.execute("SELECT environment,account,version,ciphertext FROM vault_secret").fetchall()
            replacements = []
            try:
                for environment, account, version, ciphertext in rows:
                    plaintext = self._decrypt(old_key, ciphertext, self._entry_aad(environment, account, version))
                    data = self._encrypt(new_key, plaintext, self._entry_aad(environment, account, version + 1))
                    replacements.append((data, version + 1, time.time(), environment, account))
            except InvalidTag:
                raise APIError(500, "VAULT_INTEGRITY_FAILED", "Password change aborted: a saved entry failed integrity verification.") from None
            with self.store.db:
                self.store.db.executemany("UPDATE vault_secret SET ciphertext=?,version=?,updated=? WHERE environment=? AND account=?", replacements)
                self.store.db.execute("UPDATE vault_header SET salt=?,wrapped_key=?,updated=?,failures=0,blocked_until=0 WHERE id=1",
                                      (salt, wrapped, time.time()))
                self._audit("master_password_changed")
            self.lock(audit=False)
            return self._new_session(new_key)

    async def _sweep(self):
        while True:
            await asyncio.sleep(15)
            self._prune()

    async def close(self):
        self.lock(audit=False)
        worker = self._worker
        if worker is not None:
            await asyncio.gather(worker, return_exceptions=True)
        self._sweeper.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._sweeper
