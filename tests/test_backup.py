"""The family's data can be put back from a backup, and a damaged backup is noticed before it is needed."""

from __future__ import annotations

import hashlib
import sqlite3
import tarfile
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from butler.backup import check_backup, make_backup, prune_backups, restore_backup

NOW = datetime(2026, 12, 23, 3, 0, tzinfo=timezone(timedelta(hours=8)))
_PAPER = b"%PDF-1.4 invented paper"


class BackupTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self._tmp.name)
        self.data, self.out, self.back = root / "data", root / "backups", root / "restored"
        (self.data / "vault").mkdir(parents=True)
        (self.data / "vault" / "paper.bin").write_bytes(_PAPER)
        for secret in ("gmail_token.json", "gmail_client.json", "hmac.key"):
            (self.data / secret).write_text("secret", encoding="utf-8")
        self.live = sqlite3.connect(self.data / "butler.db")
        self.live.execute("PRAGMA journal_mode=WAL")
        self.live.execute("CREATE TABLE vault_documents (doc_id TEXT PRIMARY KEY, stored_name TEXT NOT NULL, sha256 TEXT NOT NULL, deleted INTEGER NOT NULL)")
        self.live.execute("CREATE TABLE notes (text TEXT)")
        self.live.execute("INSERT INTO vault_documents VALUES ('doc_1', 'paper.bin', ?, 0)", (hashlib.sha256(_PAPER).hexdigest(),))
        self.live.execute("INSERT INTO notes VALUES ('钥匙在鞋柜')")
        self.live.commit()

    def tearDown(self) -> None:
        self.live.close()
        self._tmp.cleanup()

    def test_the_way_back(self) -> None:
        """The database is still open and its last lines are only in the write-ahead log, as with the running butler."""
        archive = make_backup(self.data, self.out, now=NOW)
        self.assertEqual(check_backup(archive), [])
        self.live.execute("INSERT INTO notes VALUES ('after the backup')")
        self.live.commit()
        restore_backup(archive, self.back)
        found = sqlite3.connect(self.back / "butler.db")
        try:
            self.assertEqual(found.execute("SELECT text FROM notes").fetchall(), [("钥匙在鞋柜",)])
        finally:
            found.close()
        self.assertEqual((self.back / "vault" / "paper.bin").read_bytes(), _PAPER)

    def test_no_keys_in_it(self) -> None:
        with tarfile.open(make_backup(self.data, self.out, now=NOW)) as tar:
            names = {Path(m.name).name for m in tar.getmembers() if m.isfile()}
        self.assertEqual(names, {"butler.db", "paper.bin"})

    def test_a_missing_or_changed_paper_is_named(self) -> None:
        (self.data / "vault" / "paper.bin").write_bytes(b"something else")
        self.assertIn("doc_1", " ".join(check_backup(make_backup(self.data, self.out, now=NOW))))
        (self.data / "vault" / "paper.bin").unlink()
        later = make_backup(self.data, self.out, now=NOW + timedelta(days=1))
        self.assertIn("doc_1", " ".join(check_backup(later)))

    def test_a_cut_off_backup_is_noticed(self) -> None:
        archive = make_backup(self.data, self.out, now=NOW)
        archive.write_bytes(archive.read_bytes()[: archive.stat().st_size // 2])
        self.assertTrue(check_backup(archive))

    def test_living_data_is_never_overwritten(self) -> None:
        archive = make_backup(self.data, self.out, now=NOW)
        with self.assertRaises(FileExistsError):
            restore_backup(archive, self.data)
        self.assertEqual(self.live.execute("SELECT count(*) FROM notes").fetchone(), (1,))

    def test_a_failed_backup_leaves_nothing_half_done(self) -> None:
        self.live.close()
        (self.data / "butler.db").write_bytes(b"this is no database at all, only some text " * 40)
        with self.assertRaises(sqlite3.DatabaseError):
            make_backup(self.data, self.out, now=NOW)
        self.assertEqual(list(self.out.glob("*")) if self.out.exists() else [], [])

    def test_old_ones_make_room(self) -> None:
        """One a day for the last days and one a week for the last weeks stay; other files in the folder are not touched."""
        made = [make_backup(self.data, self.out, now=NOW - timedelta(days=n)) for n in range(30)]
        other = self.out / "my own notes.txt"
        other.write_text("keep", encoding="utf-8")
        gone = prune_backups(self.out, keep_daily=7, keep_weekly=5)
        left = [a for a in made if a.exists()]
        self.assertEqual(left[:7], made[:7])
        weeks = {(NOW - timedelta(days=made.index(a))).isocalendar()[:2] for a in left}
        self.assertEqual(len(weeks), 5)
        self.assertEqual(set(gone), set(made) - set(left))
        self.assertLessEqual(len(left), 7 + 5)
        self.assertTrue(other.exists())


if __name__ == "__main__":
    unittest.main()
