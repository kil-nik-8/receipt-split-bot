"""One-time owner pairing on the same Mac as the service. No secrets in command output."""
from pathlib import Path
import hashlib
import json
import os
import re
import secrets
import subprocess
import time

DATA = Path("data")


def write_file(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)


def pairing_key(bot_id):
    nonce = secrets.token_urlsafe(24)
    write_file(DATA / "pair.json", {
        "hash": hashlib.sha256(nonce.encode()).hexdigest(),
        "bot": bot_id, "expiry": int(time.time()) + 900,
    })
    return nonce


def owner(bot_id):
    path = DATA / "owner.json"
    if path.exists():
        record = json.loads(path.read_text())
        if (isinstance(record, dict) and type(record.get("bot")) is int
                and record["bot"] == bot_id and type(record.get("user")) is int
                and record["user"] > 0):
            return record["user"]
    return None


def claim(nonce, bot_id, user):
    path = DATA / "pair.json"
    if owner(bot_id) or not path.exists() or user <= 0:
        return False
    data = json.loads(path.read_text())
    if data["bot"] != bot_id or data["expiry"] <= time.time():
        return False
    if not secrets.compare_digest(hashlib.sha256(nonce.encode()).hexdigest(), data["hash"]):
        return False
    write_file(DATA / "owner.json", {"bot": bot_id, "user": user})
    path.unlink(missing_ok=True)
    return True


def connect():
    os.umask(0o077)
    status = json.loads((DATA / "status.json").read_text())
    if status["state"] not in ("ready", "polling") or time.time() - status["at"] > 45:
        raise SystemExit("Бот ещё не вышел на связь с Telegram. Проверьте статус.")
    name = status["username"]
    if not re.fullmatch(r"[a-zA-Z0-9_]+", name):
        raise SystemExit("Имя Telegram недоступно.")
    link = f"tg://resolve?domain={name}"
    if not owner(status["bot"]):
        link += "&start=" + pairing_key(status["bot"])
    # The opaque payload expires after 15 min and is consumed on first use.
    result = subprocess.run(["/usr/bin/open", link], capture_output=True)
    if result.returncode:
        raise SystemExit("Откройте Telegram для macOS и повторите подключение.")
    print("Открыл @" + name + " в Telegram. Нажмите «Запустить».")


if __name__ == "__main__":
    connect()
