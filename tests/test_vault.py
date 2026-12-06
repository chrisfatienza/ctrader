import asyncio
import json
import tempfile
import unittest
from cryptography.exceptions import InvalidTag

from app.errors import APIError
from app.storage import Store
from app.vault import Vault
from tests.helpers import settings


class VaultTests(unittest.IsolatedAsyncioTestCase):
    password = "test-only master passphrase 123"
    new_password = "test-only different passphrase 456"
    value = {"label": "Private credential label", "username": "private-user-login", "password": "private-broker-password",
             "server": "ICMarketsSC-cTrader04", "notes": "private notes"}

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = settings(self.tmp.name)
        self.store = Store(self.cfg.data_dir, self.cfg.encryption_key)
        self.vault = Vault(self.cfg, self.store)
        self.now = 1000
        self.vault._clock = lambda: self.now

    async def asyncTearDown(self):
        await self.vault.close()
        self.store.close()
        self.tmp.cleanup()

    async def create(self):
        return (await self.vault.setup(self.password))["vault_session"]

    async def test_master_password_and_all_secret_fields_encrypted_at_rest(self):
        token = await self.create()
        self.vault.write(token, "demo", 7, self.value, 0)
        raw = (self.cfg.data_dir / "connector.sqlite3").read_bytes()
        for secret in [self.password, *self.value.values(), token]:
            self.assertNotIn(secret.encode(), raw)
        self.assertEqual(self.vault.reveal(token, "demo", 7)["secret"], self.value)

    async def test_locked_lists_have_only_mapping_metadata(self):
        token = await self.create()
        self.vault.write(token, "demo", 7, self.value, 0)
        self.vault.lock()
        self.assertTrue(self.vault.status()["locked"])
        self.assertEqual(self.vault.entries()[0]["account_id"], "7")
        combined = json.dumps([self.vault.entries(), self.vault.audit(), self.vault.status()])
        for secret in self.value.values():
            self.assertNotIn(secret, combined)
        for action in (lambda: self.vault.reveal(token, "demo", 7),
                       lambda: self.vault.write(token, "demo", 7, self.value, 1),
                       lambda: self.vault.delete(token, "demo", 7, 1)):
            with self.assertRaises(APIError) as ctx:
                action()
            self.assertEqual(ctx.exception.status, 423)

    async def test_weak_session_or_guessed_handle_does_not_unlock(self):
        await self.create()
        with self.assertRaises(APIError):
            self.vault.reveal("a" * 43, "demo", 7)
        with self.assertRaises(APIError):
            await self.vault.unlock("incorrect test passphrase")
        self.assertTrue(self.vault.status()["locked"])

    async def test_stale_save_and_delete_cannot_overwrite_newer_mapping(self):
        token = await self.create()
        first = self.vault.write(token, "demo", 7, self.value, 0)
        self.assertEqual(first["version"], 1)
        self.vault.write(token, "demo", 7, {**self.value, "password": "updated-secret"}, 1)
        with self.assertRaises(APIError) as ctx:
            self.vault.write(token, "demo", 7, self.value, 1)
        self.assertEqual(ctx.exception.code, "VAULT_VERSION_CONFLICT")
        with self.assertRaises(APIError):
            self.vault.delete(token, "demo", 7, 1)
        self.assertEqual(self.vault.reveal(token, "demo", 7)["secret"]["password"], "updated-secret")
        self.vault.delete(token, "demo", 7, 2)
        self.assertEqual(self.vault.entries(), [])

    async def test_ciphertext_cannot_be_moved_to_another_account_or_environment(self):
        token = await self.create()
        for environment, account in (("demo", 7), ("demo", 8), ("live", 7)):
            self.vault.write(token, environment, account, self.value, 0)
        ciphertext = self.store.db.execute("SELECT ciphertext FROM vault_secret WHERE environment='demo' AND account='7'").fetchone()[0]
        for environment, account in (("demo", 8), ("live", 7)):
            with self.store.db:
                self.store.db.execute("UPDATE vault_secret SET ciphertext=? WHERE environment=? AND account=?", (ciphertext, environment, str(account)))
            with self.assertRaises(APIError) as ctx:
                self.vault.reveal(token, environment, account)
            self.assertEqual(ctx.exception.code, "VAULT_INTEGRITY_FAILED")

    async def test_idle_expiry_and_status_polling_do_not_extend_unlock(self):
        token = await self.create()
        session = next(iter(self.vault.sessions.values()))
        self.now += 599
        self.assertFalse(self.vault.status(token)["locked"])
        self.now += 2
        self.assertTrue(self.vault.status(token)["locked"])
        self.assertEqual(session.key, bytearray(32))

    async def test_absolute_expiry_despite_secret_activity(self):
        token = await self.create()
        self.vault.write(token, "demo", 7, self.value, 0)
        for _ in range(7):
            self.now += 500
            self.vault.reveal(token, "demo", 7)
        self.now += 101
        with self.assertRaises(APIError):
            self.vault.reveal(token, "demo", 7)

    async def test_restart_keeps_records_and_requires_master_unlock_again(self):
        token = await self.create()
        self.vault.write(token, "demo", 7, self.value, 0)
        await self.vault.close()
        self.vault = Vault(self.cfg, self.store)
        with self.assertRaises(APIError):
            self.vault.reveal(token, "demo", 7)
        new_token = (await self.vault.unlock(self.password))["vault_session"]
        self.assertEqual(self.vault.reveal(new_token, "demo", 7)["secret"], self.value)
        with self.assertRaises(APIError):
            await self.vault.setup(self.new_password)

    async def test_wrong_password_throttle_is_durable(self):
        await self.create()
        self.vault.lock()
        for _ in range(5):
            with self.assertRaises(APIError):
                await self.vault.unlock("incorrect test master password")
        await self.vault.close()
        self.vault = Vault(self.cfg, self.store)
        with self.assertRaises(APIError) as ctx:
            await self.vault.unlock(self.password)
        self.assertEqual(ctx.exception.code, "VAULT_THROTTLED")
        with self.store.db:
            self.store.db.execute("UPDATE vault_header SET blocked_until=0")
        token = (await self.vault.unlock(self.password))["vault_session"]
        self.assertFalse(self.vault.status(token)["locked"])

    async def test_password_change_rotates_data_key_and_invalidates_previous_sessions(self):
        token = await self.create()
        other_token = (await self.vault.unlock(self.password))["vault_session"]
        self.vault.write(token, "demo", 7, self.value, 0)
        old_key = bytes(self.vault._session(token).key)
        before = self.store.db.execute("SELECT ciphertext FROM vault_secret").fetchone()[0]
        new_token = (await self.vault.change_password(token, self.password, self.new_password))["vault_session"]
        self.assertNotEqual(before, self.store.db.execute("SELECT ciphertext FROM vault_secret").fetchone()[0])
        for previous in (token, other_token):
            with self.assertRaises(APIError):
                self.vault.reveal(previous, "demo", 7)
        with self.assertRaises(APIError):
            await self.vault.unlock(self.password)
        self.assertEqual(self.vault.reveal(new_token, "demo", 7)["secret"], self.value)
        self.assertEqual(self.vault.entries()[0]["version"], 2)
        with self.assertRaises(InvalidTag):
            self.vault._decrypt(old_key, self.store.db.execute("SELECT ciphertext FROM vault_secret").fetchone()[0],
                                self.vault._entry_aad("demo", "7", 2))

    async def test_corruption_aborts_password_rotation_atomically(self):
        token = await self.create()
        self.vault.write(token, "demo", 7, self.value, 0)
        self.vault.write(token, "demo", 8, self.value, 0)
        header_before = self.store.db.execute("SELECT salt,wrapped_key FROM vault_header").fetchone()
        with self.store.db:
            self.store.db.execute("UPDATE vault_secret SET ciphertext=? WHERE account='8'", (b"corrupt-record" * 4,))
        with self.assertRaises(APIError) as ctx:
            await self.vault.change_password(token, self.password, self.new_password)
        self.assertEqual(ctx.exception.code, "VAULT_INTEGRITY_FAILED")
        self.assertEqual(header_before, self.store.db.execute("SELECT salt,wrapped_key FROM vault_header").fetchone())
        self.assertEqual(self.vault.reveal(token, "demo", 7)["version"], 1)

    async def test_explicit_lock_cancels_in_progress_unlock(self):
        await self.create()
        self.vault.lock()
        original = self.vault._kdf
        entered, release = asyncio.Event(), asyncio.Event()

        async def gated(password, salt):
            entered.set()
            await release.wait()
            return await original(password, salt)

        self.vault._kdf = gated
        task = asyncio.create_task(self.vault.unlock(self.password))
        await entered.wait()
        self.vault.lock()
        release.set()
        with self.assertRaises(APIError) as ctx:
            await task
        self.assertEqual(ctx.exception.code, "VAULT_LOCKED")
        self.assertFalse(self.vault.sessions)

    async def test_concurrent_password_work_is_rejected_and_sessions_bounded(self):
        await self.create()
        async with self.vault._kdf_lock:
            with self.assertRaises(APIError) as ctx:
                await self.vault.unlock(self.password)
            self.assertEqual(ctx.exception.code, "VAULT_BUSY")
        for _ in range(self.vault.MAX_SESSIONS + 1):
            await self.vault.unlock(self.password)
        self.assertEqual(len(self.vault.sessions), self.vault.MAX_SESSIONS)

    async def test_cancelled_http_caller_cannot_spawn_unbounded_password_workers(self):
        import threading
        entered, release = threading.Event(), threading.Event()
        original = self.vault._derive

        def blocked(password, salt):
            entered.set()
            release.wait(5)
            return original(password, salt)

        self.vault._derive = blocked
        task = asyncio.create_task(self.vault.setup(self.password))
        self.assertTrue(await asyncio.to_thread(entered.wait, 2))
        worker = self.vault._worker
        try:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            with self.assertRaises(APIError) as ctx:
                await self.vault.setup(self.password)
            self.assertEqual(ctx.exception.code, "VAULT_BUSY")
            self.assertIsNone(self.vault._header())
        finally:
            release.set()
            await worker
        self.vault._derive = original
        token = await self.create()
        self.assertFalse(self.vault.status(token)["locked"])
