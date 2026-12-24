"""The Ubuntu package names every setting the code reads, and what only Windows has is refused elsewhere."""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from unittest import mock

from butler.files import build_scanner_from_settings

ROOT = Path(__file__).resolve().parent.parent


class DeployTest(unittest.TestCase):
    def test_every_setting_is_in_the_example(self) -> None:
        code = "".join(path.read_text(encoding="utf-8") for path in (ROOT / "butler").glob("*.py"))
        read = set(re.findall(r'"((?:BUTLER|OLLAMA|WAHA|HA|GMAIL|WHATSAPP)_[A-Z_]+)"', code))
        lines = (ROOT / "deploy" / "butler.env.example").read_text(encoding="utf-8").splitlines()
        named = {line.split("=")[0] for line in lines if re.match(r"[A-Z_]+=", line)}
        self.assertEqual(read - named, set())
        for index, line in enumerate(lines):
            if re.match(r"[A-Z_]+=", line):
                self.assertTrue(lines[index - 1].startswith("# "), line)
        self.assertIn("BUTLER_HA_RESTART_CMD=", lines)

    def test_scripts_have_unix_line_ends(self) -> None:
        for path in (ROOT / "deploy").iterdir():
            self.assertNotIn(b"\r\n", path.read_bytes(), path.name)

    def test_defender_only_on_windows(self) -> None:
        with mock.patch("butler.files.os.name", "posix"), self.assertRaisesRegex(ValueError, "clamd"):
            build_scanner_from_settings("defender")


if __name__ == "__main__":
    unittest.main()
