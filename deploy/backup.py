"""One local, private, consistent SQLite backup per weekday. No bot credentials."""
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED


def backup(source: Path, destination: Path):
    owner = json.loads((source / "owner.json").read_text())
    groups = source / f"groups-{int(owner['bot'])}.json"
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    slot = datetime.now(timezone.utc).weekday()
    with tempfile.TemporaryDirectory(dir=destination) as folder:
        root = Path(folder)
        db = root / "ledger.sqlite3"
        uri = (source / "ledger.sqlite3").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as live, closing(sqlite3.connect(db)) as snap:
            live.backup(snap, pages=128)
            # A zero-byte or unrelated SQLite file can pass quick_check.
            for table in ("members", "events", "shares", "reminders", "ocr_stats"):
                snap.execute(f"SELECT 1 FROM {table} LIMIT 0")
            if snap.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise ValueError("Database backup failed verification")
            if snap.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Inconsistent ledger backup")
        file = root / "backup.zip"
        with ZipFile(file, "w", compression=ZIP_DEFLATED) as out:
            for path in (db, source / "owner.json", groups):
                if path.exists():
                    out.write(path, path.name)
        with ZipFile(file) as check:
            if check.testzip() is not None:
                raise ValueError("Cannot verify archive")
        file.chmod(0o600)
        file.replace(destination / f"ledger-{slot}.zip")


if __name__ == "__main__":
    os.umask(0o077)
    backup(Path("data"), Path("backups"))
