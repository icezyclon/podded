"""Property-based tests (hypothesis) for podded's self-modification, not part of the commit hook.

uv run --no-project --with hypothesis python test_properties.py
"""

import importlib.util
import shlex
import unittest

from hypothesis import given
from hypothesis import strategies as st

from test_selfmodify import PODDED, saved_value

ORIGINAL = PODDED.read_text()
CLEARED = {"lock": False, "build": "", "command": []}

_spec = importlib.util.spec_from_file_location("podded_properties", PODDED)
assert _spec and _spec.loader
podded = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(podded)


class PropertyTest(unittest.TestCase):
    @given(st.text())
    def test_build_is_saved_and_cleared(self, build):
        filled, _ = podded._modify(ORIGINAL, plevel=0, build=build)
        self.assertEqual(saved_value(filled, "BUILD"), build.strip())
        cleared, _ = podded._modify(filled, plevel=0, **CLEARED)
        self.assertEqual(cleared, ORIGINAL)

    @given(st.lists(st.text()))
    def test_command_is_saved_and_cleared(self, command):
        filled, _ = podded._modify(ORIGINAL, plevel=0, command=command)
        self.assertEqual(saved_value(filled, "COMMAND"), command)
        cleared, _ = podded._modify(filled, plevel=0, **CLEARED)
        self.assertEqual(cleared, ORIGINAL)

    @given(st.integers())
    def test_int_is_saved(self, number):
        filled, _ = podded._modify(ORIGINAL, plevel=0, stop_timeout=number)
        self.assertEqual(saved_value(filled, "STOP_TIMEOUT"), number)

    @given(st.lists(st.text()))
    def test_edit_display_reads_back(self, command):
        podded.COMMAND = command
        shown = podded._var_to_user_str("COMMAND", multiline=True)
        self.assertEqual(podded._user_str_to_var("COMMAND", shown), command)
        self.assertEqual(shlex.split(shown), command)


if __name__ == "__main__":
    unittest.main()
