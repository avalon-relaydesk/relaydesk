"""The owner key is available only on explicit request in a local console."""
from __future__ import annotations

import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from desk import admin, windows_login


class Console(io.StringIO):
    def isatty(self):
        return True


class WindowsSignInTests(unittest.TestCase):
    def test_no_redirects_no_default_consent(self):
        for stdin, stdout, expected in (
            (io.StringIO("y\n"), Console(), 1),
            (Console("y\n"), io.StringIO(), 1),
            (Console("\n"), Console(), 0),
            (Console("n\n"), Console(), 0),
        ):
            with patch.object(sys, "stdin", stdin), patch.object(sys, "stdout", stdout), \
                    patch.object(admin, "main") as login:
                self.assertEqual(windows_login.main(), expected)
                login.assert_not_called()

    def test_local_owner_prompt_preserves_cli_and_does_not_create_a_second_identity(self):
        for override in (True, False):
            with tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp).resolve()
                state = home / "Custom state" if override else home / "Avalon" / ".relay"
                env = {"LOCALAPPDATA": str(home), "AVALON_STATE_DIR": str(state) if override else ""}
                stdout = Console()
                before = sys.argv
                with patch.dict(os.environ, env), patch.object(sys, "stdout", stdout):
                    with patch.object(sys, "stdin", Console("y\n\n")):
                        self.assertEqual(windows_login.main(), 2)
                    self.assertFalse(state.exists())
                    admin.init(state)
                    owner = (state / "tokens" / "owner").read_text("utf-8").strip()
                    with patch.object(sys, "stdin", Console("Y\n\n")):
                        self.assertEqual(windows_login.main(), 0)
                    self.assertIs(sys.argv, before)
                    self.assertEqual(stdout.getvalue().count(owner), 1)
                    self.assertTrue((state / "tokens" / "owner").read_text("utf-8").strip() == owner)
