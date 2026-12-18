"""Systemd entry point. Use a pre-paired data directory and LoadCredential=bot_token:..."""
import json
import logging
import os
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import sys

from telegram.error import Conflict, InvalidToken

from macos.connect import owner
from macos.secret import TOKEN
from macos.service import LocalBot, serve, status


class ServerBot(LocalBot):
    # RestartPreventExitStatus=78 stops retries for configuration failures.
    config_exit = 78


def valid_ledger():
    # A missing snapshot must not turn a migrated installation into a fresh bot.
    try:
        with closing(sqlite3.connect("file:data/ledger.sqlite3?mode=ro", uri=True)) as db:
            for table in ("members", "events", "shares", "reminders", "ocr_stats"):
                db.execute(f"SELECT 1 FROM {table} LIMIT 0")
            return (db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
                    and db.execute("PRAGMA foreign_key_check").fetchone() is None)
    except sqlite3.Error:
        return False


def run():
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    status("starting")
    try:
        directory = Path(os.environ["CREDENTIALS_DIRECTORY"])
        if not directory.is_absolute():
            raise ValueError
        token = (directory / "bot_token").read_text(encoding="ascii").strip()
        if not TOKEN.fullmatch(token):
            raise InvalidToken
        expected_id = int(token.partition(":")[0])
        expected = json.loads(Path("config.json").read_text(encoding="utf-8"))["username"]
        if not isinstance(expected, str) or not re.fullmatch(r"[a-zA-Z0-9_]{3,64}", expected):
            raise ValueError
        if not owner(expected_id):
            status("invalid_owner")
            return ServerBot.config_exit
        if not valid_ledger():
            status("invalid_ledger")
            return ServerBot.config_exit
    except InvalidToken:
        status("invalid_token")
        return ServerBot.config_exit
    except (OSError, KeyError, TypeError, ValueError):
        status("invalid_config")
        return ServerBot.config_exit

    try:
        code = serve(token, expected, client_type=ServerBot, expected_id=expected_id)
        if code == 0:
            status("stopped")
        return code
    except (Conflict, InvalidToken) as exc:
        status("conflict" if isinstance(exc, Conflict) else "invalid_token")
        return ServerBot.config_exit
    except Exception as exc:
        # Error messages and request URLs can contain the bot credential.
        status("error_" + type(exc).__name__)
        return 1


if __name__ == "__main__":
    sys.exit(run())
