"""Telegram Mini App initData validation using the bot-token HMAC scheme."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl
from typing import Any


def validate_init_data(
    init_data: str,
    bot_token: str,
    *,
    now: int | None = None,
    max_age_seconds: int = 86_400,
    future_skew_seconds: int = 60,
) -> tuple[dict[str, Any] | None, str | None]:
    """Return (user, error_code). Keep every field except `hash` in HMAC data.

    Important: Telegram's bot-token HMAC check includes the `signature` field
    when it is present. Only `hash` is excluded. `signature` is excluded only
    for Telegram's separate third-party Ed25519 verification procedure.
    """
    if not init_data:
        return None, "missing_init_data"
    if len(init_data) > 16_384:
        return None, "init_data_too_long"
    if not bot_token:
        return None, "missing_bot_token"

    try:
        parsed = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
        keys = [key for key, _ in parsed]
        if len(keys) != len(set(keys)):
            return None, "duplicate_keys"
        pairs = dict(parsed)
        received_hash = pairs.pop("hash", None)
        if not received_hash:
            return None, "missing_hash"

        # Do NOT remove `signature` here. For bot-token validation, Telegram
        # hashes all initData fields except `hash` (including `signature`).
        data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(pairs.items()))
        secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        calculated_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated_hash, received_hash):
            return None, "hash_mismatch"

        auth_date = int(pairs.get("auth_date", "0"))
        current_time = int(time.time()) if now is None else int(now)
        age = current_time - auth_date
        if age < -future_skew_seconds or age > max_age_seconds:
            return None, "auth_date_out_of_range"

        user = json.loads(pairs.get("user", "{}"))
        if not isinstance(user, dict):
            return None, "invalid_user_object"
        user_id = user.get("id")
        if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
            return None, "invalid_user_id"
        return user, None
    except (ValueError, TypeError, json.JSONDecodeError):
        return None, "malformed_init_data"
