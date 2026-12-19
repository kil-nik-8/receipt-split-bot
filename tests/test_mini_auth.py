import hashlib
import hmac
import json
import unittest
from urllib.parse import urlencode

from receiptbot.mini_auth import Denied, identity


TOKEN = "123456:local-test-token"
NOW = 1_800_000_000
UID = 5_123_456_789
USER = json.dumps({"id": UID, "first_name": "Алёна & Ко + 🍕"}, ensure_ascii=False)
VIEW = "receipt_42-X"


def signed(**changes):
    """Build Telegram-style fixtures using only a local test token."""
    fields = {"user": USER, "query_id": "q+/=", "auth_date": str(NOW), **changes}
    fields = {k: v for k, v in fields.items() if v is not None}
    payload = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()
    return urlencode({**fields, "hash": digest})


class MiniAuthTest(unittest.TestCase):
    def test_signed_unicode_payload_preserves_telegram_id_and_decoded_values(self):
        raw = signed(signature="zZ-_", chat_type="group", start_param=VIEW, extra="")
        self.assertTrue(raw.isascii())
        self.assertEqual(identity(raw, TOKEN, VIEW, now=NOW), (UID, VIEW))
        reordered = "&".join(reversed(raw.split("&"))).replace("+", "%20")
        self.assertEqual(identity(reordered, TOKEN, now=NOW), (UID, VIEW))

    def test_signature_binds_all_fields_and_bot_token(self):
        raw = signed(start_param=VIEW)
        with self.assertRaises(Denied):
            identity(raw, "123456:other-bot", now=NOW)
        for value in (raw.replace(str(UID), "100"), raw.replace(VIEW, "other"),
                      raw.replace(str(NOW), str(NOW - 1)), raw + "&extra=1",
                      raw.split("&hash=")[0], raw.split("&hash=")[0] + "&hash=" + "0" * 64,
                      raw.split("&hash=")[0] + "&hash=%D0%AF"):
            with self.subTest(value=value), self.assertRaises(Denied):
                identity(value, TOKEN, now=NOW)

    def test_duplicate_keys_even_with_matching_values_or_url_encoding(self):
        raw = signed(start_param=VIEW)
        for pair in (*raw.split("&"), "%75ser=bad", "start%5Fparam=other"):
            for value in (pair + "&" + raw, raw + "&" + pair):
                with self.subTest(pair=pair), self.assertRaises(Denied):
                    identity(value, TOKEN, now=NOW)

    def test_auth_date_boundaries(self):
        raw = signed()
        for age in (-30, 0, 3600):
            self.assertEqual(identity(raw, TOKEN, now=NOW + age), (UID, ""))
        for age in (-31, 3601):
            with self.subTest(age=age), self.assertRaises(Denied):
                identity(raw, TOKEN, now=NOW + age)
        for date in (None, "", "вчера", "123.5"):
            with self.subTest(date=date), self.assertRaises(Denied):
                identity(signed(auth_date=date), TOKEN, now=NOW)

    def test_launch_can_select_a_view_but_cannot_replace_signed_start_param(self):
        self.assertEqual(identity(signed(), TOKEN, VIEW, now=NOW), (UID, VIEW))
        self.assertEqual(identity(signed(start_param=VIEW), TOKEN, now=NOW), (UID, VIEW))
        with self.assertRaises(Denied):
            identity(signed(start_param=VIEW), TOKEN, "other", now=NOW)
        self.assertEqual(identity(signed(), TOKEN, "a" * 64, now=NOW), (UID, "a" * 64))
        for invalid in ("a" * 65, "a/b", "чек", "a b", "a?b"):
            with self.subTest(view=invalid), self.assertRaises(Denied):
                identity(signed(), TOKEN, invalid, now=NOW)
            with self.subTest(start_param=invalid), self.assertRaises(Denied):
                identity(signed(start_param=invalid), TOKEN, now=NOW)

    def test_only_positive_integer_human_ids(self):
        users = [None, "", "null", "[", "[]", "{}", '{"id":5,"is_bot":true}']
        users.extend(json.dumps({"id": uid}) for uid in (0, -1, "123", True, 1.5, None))
        for value in users:
            with self.subTest(user=value), self.assertRaises(Denied):
                identity(signed(user=value), TOKEN, now=NOW)

    def test_malformed_or_oversized_init_data(self):
        for raw in ("", "user", "ключ=значение", signed() + "&bad=%FF",
                    signed(query_id="a\nb"), signed(query_id="a\rb"),
                    signed(**{"bad-key": "x"}), signed(extra="x" * 8000),
                    signed(**{f"field_{i}": "x" for i in range(37)})):
            with self.subTest(prefix=raw[:35]), self.assertRaises(Denied):
                identity(raw, TOKEN, now=NOW)
