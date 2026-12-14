#!/usr/bin/env python3
"""The Rust read path must print what wiki.py prints: runs tests/parity.py (every 4th generated case)
against the live wiki and a temp copy with edge-case pages. Skipped when no Rust binary is built or
installed (rs/target/release/wiki or $WIKI_RS) or there is no live wiki."""

import subprocess
import sys
import unittest
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE / "tests"))
from parity import find_rust, wiki  # noqa: E402

LIVE = wiki.WIKI


class RustParity(unittest.TestCase):
    def test_rust_matches_python(self):
        rust = find_rust(None)
        if rust is None:
            self.skipTest("no Rust wiki binary; build rs/ (README, Rust read path) or set WIKI_RS")
        if not (LIVE / "pages").is_dir():
            self.skipTest(f"no live wiki at {LIVE}")
        r = subprocess.run([sys.executable, str(CODE / "tests/parity.py"), "--rust", str(rust), "--every", "4"],
                           capture_output=True, text=True, timeout=1800)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
