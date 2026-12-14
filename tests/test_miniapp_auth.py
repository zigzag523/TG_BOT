from __future__ import annotations

import hashlib
import hmac
import json
import unittest
from urllib.parse import urlencode

from bot.miniapp.auth import MiniAppAuthError, validate_init_data


TOKEN = "123456789:unit-test-token-not-real"


def signed_init_data(*, user_id: int = 321, auth_date: int = 1_700_000_000) -> str:
    fields = {
        "auth_date": str(auth_date),
        "query_id": "AAE-unit-test",
        "user": json.dumps({"id": user_id, "first_name": "Test", "username": "safe_user"}, separators=(",", ":")),
    }
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class TestTelegramMiniAppAuth(unittest.TestCase):
    def test_valid_init_data_returns_signed_user_identity(self):
        identity = validate_init_data(signed_init_data(), TOKEN, now=1_700_000_100)
        self.assertEqual(identity.telegram_id, 321)
        self.assertEqual(identity.first_name, "Test")
        self.assertEqual(identity.username, "safe_user")

    def test_modified_user_is_rejected(self):
        raw = signed_init_data().replace("safe_user", "forged_user")
        with self.assertRaises(MiniAppAuthError):
            validate_init_data(raw, TOKEN, now=1_700_000_100)

    def test_expired_init_data_is_rejected(self):
        with self.assertRaises(MiniAppAuthError):
            validate_init_data(signed_init_data(), TOKEN, now=1_700_003_700, max_age_seconds=3600)

    def test_future_init_data_is_rejected(self):
        with self.assertRaises(MiniAppAuthError):
            validate_init_data(signed_init_data(auth_date=1_700_000_200), TOKEN, now=1_700_000_000)

    def test_boolean_or_non_object_user_id_is_rejected(self):
        for user_payload in ({"id": True}, [321]):
            fields = {
                "auth_date": "1700000000",
                "user": json.dumps(user_payload, separators=(",", ":")),
            }
            check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
            secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
            fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
            with self.subTest(user_payload=user_payload), self.assertRaises(MiniAppAuthError):
                validate_init_data(urlencode(fields), TOKEN, now=1_700_000_100)

    def test_duplicate_query_parameter_is_rejected(self):
        raw = signed_init_data() + "&user=%7B%7D"
        with self.assertRaises(MiniAppAuthError):
            validate_init_data(raw, TOKEN, now=1_700_000_100)

    def test_empty_or_oversized_data_is_rejected(self):
        for raw in ("", "x" * 9000):
            with self.subTest(raw_length=len(raw)), self.assertRaises(MiniAppAuthError):
                validate_init_data(raw, TOKEN, now=1_700_000_100)


if __name__ == "__main__":
    unittest.main()
