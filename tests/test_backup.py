from contextlib import closing
import json
import sqlite3
from pathlib import Path
import sqlite3
import tempfile
import unittest
from zipfile import ZipFile

from deploy.backup import backup
from receiptbot.ledger import Ledger


class TestBackup(unittest.TestCase):
    def test_empty_ledger_cannot_replace_backup(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "owner.json").write_text(json.dumps({"bot": 11, "user": 10}))
            ledger = root / "ledger.sqlite3"
            Ledger(str(ledger)).db.close()
            backup(root, root / "backups")
            archive, = (root / "backups").glob("*.zip")
            good = archive.read_bytes()
            ledger.write_bytes(b"")
            with self.assertRaises(sqlite3.DatabaseError):
                backup(root, root / "backups")
            self.assertEqual(archive.read_bytes(), good)

    def test_backup_is_restorable_and_excludes_secrets(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data = root / "data"
            db = Ledger(str(data / "ledger.sqlite3"))
            with closing(db.db):
                db.db.execute("PRAGMA journal_mode=WAL")
                db.join(-3, 10, "A")
                db.join(-3, 20, "B")
                db.record(-3, "test", 10, {20: 575})
                (data / "owner.json").write_text(json.dumps({"bot": 11, "user": 10}))
                (data / "groups-11.json").write_text(json.dumps({"owner": 10, "groups": [-3]}))
                (data / "bot_token").write_text("exclude")
                backup(data, root / "backups")
                file, = (root / "backups").glob("*.zip")
                self.assertEqual(file.stat().st_mode & 0o777, 0o600)
                with ZipFile(file) as z:
                    self.assertSetEqual(set(z.namelist()), {"owner.json", "groups-11.json", "ledger.sqlite3"})
                    z.extract("ledger.sqlite3", root)
                restored = Ledger(str(root / "ledger.sqlite3"))
                with closing(restored.db):
                    self.assertEqual(restored.debts(-3), [(20, 10, 575)])
