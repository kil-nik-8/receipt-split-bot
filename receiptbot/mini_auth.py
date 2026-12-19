"""Verify the signed Telegram WebApp payload. Never trust initDataUnsafe."""
import hmac
import json
import re
from time import time
from urllib.parse import parse_qsl


class Denied(Exception):
    pass


def identity(raw: str, token: str, launch: str = "", *, now: int | None = None) -> tuple[int, str]:
    """A launch hint can select a view. Only the signed user ID identifies the caller."""
    if not raw or len(raw) > 8000 or not raw.isascii():
        raise Denied
    try:
        pairs = parse_qsl(raw, strict_parsing=True, errors="strict", keep_blank_values=True, max_num_fields=40)
        fields = dict(pairs)
        if (len(pairs) != len(fields)
                or any(not re.fullmatch(r"[a-zA-Z0-9_]+", k) or "\n" in v or "\r" in v for k, v in pairs)):
            raise Denied
        signature = fields.pop("hash")
        check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
        key = hmac.digest(b"WebAppData", token.encode(), "sha256")
        expected = hmac.digest(key, check.encode(), "sha256").hex()
        if not hmac.compare_digest(signature, expected):
            raise Denied
        age = (int(time()) if now is None else now) - int(fields["auth_date"])
        if not -30 <= age <= 3600:
            raise Denied
        user = json.loads(fields["user"])
        uid = user["id"]
        if type(uid) is not int or uid <= 0 or user.get("is_bot"):
            raise Denied
        signed = fields.get("start_param", "")
        if signed and launch and signed != launch:
            raise Denied
        view = signed or launch
        if view and not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", view):
            raise Denied
        return uid, view
    except (ValueError, KeyError, TypeError, RecursionError, UnicodeError):
        raise Denied from None
