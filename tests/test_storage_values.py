import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from pydantic import ValidationError

from app.config import Settings
from app.errors import APIError
from app.main import MarketOrder
from app.storage import Store
from app.values import public_payload, scaled, volume_in_cents
from tests.helpers import settings


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = settings(self.tmp.name)
        self.store = Store(self.cfg.data_dir, self.cfg.encryption_key)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_tokens_encrypted_at_rest(self):
        data = {"accessToken": "secret-access-token", "refreshToken": "secret-refresh-token", "expires_at": 999}
        self.store.put_token(data)
        self.assertEqual(self.store.get_token(), data)
        raw = (self.cfg.data_dir / "connector.sqlite3").read_bytes()
        self.assertNotIn(b"secret-access-token", raw)
        self.assertNotIn(b"secret-refresh-token", raw)

    def test_nonce_one_time_and_bound_to_purpose(self):
        value = self.store.issue_nonce("state")
        with self.assertRaises(APIError):
            self.store.consume_nonce(value, "ticket")
        self.store.consume_nonce(value, "state")
        with self.assertRaises(APIError):
            self.store.consume_nonce(value, "state")

    def test_nonce_expired(self):
        value = self.store.issue_nonce("state", -1)
        with self.assertRaises(APIError):
            self.store.consume_nonce(value, "state")

    def test_persistent_idempotency_and_crash_recovery(self):
        first, fresh = self.store.claim_operation("idempotency-test-key", 7, "market_order", {"units": "1000"})
        self.assertTrue(fresh)
        self.store.close()
        self.store = Store(self.cfg.data_dir, self.cfg.encryption_key)
        replay, fresh = self.store.claim_operation("idempotency-test-key", 7, "market_order", {"units": "1000"})
        self.assertFalse(fresh)
        self.assertEqual(first["operation_id"], replay["operation_id"])
        self.assertEqual(replay["status"], "unknown")
        with self.assertRaises(APIError) as ctx:
            self.store.claim_operation("idempotency-test-key", 7, "market_order", {"units": "2000"})
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_CONFLICT")

    def test_second_process_rejected(self):
        with self.assertRaises(RuntimeError):
            Store(self.cfg.data_dir, self.cfg.encryption_key)

    def test_execution_cannot_cross_accounts(self):
        op, _ = self.store.claim_operation("idempotency-test-key", 7, "market_order", {})
        self.store.record_event(op["operation_id"], "8", {"executionType": 3})
        self.assertEqual(self.store.operation(op["operation_id"])["status"], "dispatching")

    def test_environment_identity_cannot_be_changed_in_place(self):
        with tempfile.TemporaryDirectory() as directory:
            demo = Store(Path(directory), self.cfg.encryption_key, identity="client:demo")
            demo.close()
            with self.assertRaises(RuntimeError):
                Store(Path(directory), self.cfg.encryption_key, identity="client:live")
            restored = Store(Path(directory), self.cfg.encryption_key, identity="client:demo")
            restored.close()

    def test_wrong_encryption_key_fails_without_changing_tokens(self):
        from cryptography.fernet import Fernet
        self.store.put_token({"accessToken": "test-only"})
        self.store.close()
        with self.assertRaises(RuntimeError):
            Store(self.cfg.data_dir, Fernet.generate_key().decode())
        self.store = Store(self.cfg.data_dir, self.cfg.encryption_key)
        self.assertEqual(self.store.get_token()["accessToken"], "test-only")


class ValueTests(unittest.TestCase):
    rules = {"minVolume": "100000", "maxVolume": "100000000", "stepVolume": "100000"}

    def test_scaling_without_float_rounding(self):
        self.assertEqual(scaled(10053099944, 8), "100.53099944")
        self.assertEqual(scaled(123456, 5), "1.23456")
        self.assertEqual(volume_in_cents(Decimal("1000"), self.rules, Decimal("1000")), 100000)

    def test_volume_rules_and_cap(self):
        for units in ("0", "-1", "1.001", "1001", "999", "NaN"):
            with self.subTest(units=units), self.assertRaises(APIError):
                volume_in_cents(Decimal(units), self.rules, Decimal("1000"))
        with self.assertRaises(APIError):
            volume_in_cents(Decimal("1000"), {}, Decimal("1000"))

    def test_requests_reject_lots_extra_fields_and_nonfinite_numbers(self):
        for body in ({"lots": 1}, {"units": "NaN"}, {"units": "1.001"}, {"units": "1000", "stopLoss": 1.2}):
            with self.subTest(body=body), self.assertRaises(ValidationError):
                MarketOrder(symbol_id=42, side="BUY", **body)

    def test_secrets_removed_and_large_ids_kept_exact(self):
        result = public_payload({"accessToken": "secret", "nested": {"clientSecret": "secret", "orderId": 9007199254740993}})
        self.assertEqual(result, {"nested": {"orderId": "9007199254740993"}})

    def test_bad_public_url_or_trading_configuration_rejected(self):
        for override in ({"public_url": "http://ctrader.example.com"}, {"enable_trading": True},
                         {"public_url": "https://user:pass@example.com"}, {"environment": "invalid"}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                settings(Path("unused"), **override)
