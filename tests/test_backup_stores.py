"""A restored backup of an invented household is read by the butler's own stores."""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from butler.backup import main, restore_backup
from butler.files import compute_sha256, detect_file_type
from butler.identity import PeopleStore
from butler.vault import VaultStore


class RestoreTest(unittest.TestCase):
    def test_people_and_papers_come_back(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            data, out, back = Path(tmp) / "data", Path(tmp) / "out", Path(tmp) / "back"
            data.mkdir()
            people = PeopleStore(data / "butler.db")
            people.add_person("ming", "阿明", "owner")
            vault = VaultStore(db_path=data / "butler.db", vault_dir=data / "vault", staging_dir=data / "staged")
            paper = b"%PDF-1.4 invented"
            staged = vault.create_staged_upload(
                owner_person_id="ming", owner_name="阿明", chat_id="c", chat_type="dm", original_filename="paper.pdf",
                file_type=detect_file_type(paper), data=paper, sha256=compute_sha256(paper),
            )
            vault.save_from_staged(
                staging_id=staged["staging_id"], owner_person_id="ming", title="水费单", safe_label="水费单",
                visibility="shared", sensitive=False, tags=[],
            )
            said = io.StringIO()
            with contextlib.redirect_stdout(said):  # while the stores are still open, as with the running butler
                self.assertEqual(main(["make", "--data", str(data), "--out", str(out)]), 0)
                self.assertEqual(main(["check", "--out", str(out)]), 0)
            self.assertIn("检查通过", said.getvalue())
            people.close()
            vault.close()
            restore_backup(next(out.glob("*.tar.gz")), back)
            people = PeopleStore(back / "butler.db")
            vault = VaultStore(db_path=back / "butler.db", vault_dir=back / "vault", staging_dir=back / "staged")
            try:
                self.assertEqual([p.canonical_name for p in people.list_people()], ["阿明"])
                found = vault.list_documents()
                self.assertEqual([d["title"] for d in found], ["水费单"])
                self.assertEqual(vault.read_document_bytes_verified(found[0]["doc_id"])[1], b"%PDF-1.4 invented")
            finally:
                people.close()
                vault.close()


if __name__ == "__main__":
    unittest.main()
