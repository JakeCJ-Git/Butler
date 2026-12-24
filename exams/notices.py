"""Deterministic exam suite for Butler proactive notices (no LLM required).

python -m exams.notices
"""

from __future__ import annotations

import sys
import unittest

from tests.test_notices import TestNotices


def main() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestNotices)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
