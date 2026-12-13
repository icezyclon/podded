"""Self-modification must not change podded.py beyond the saved values.

Clearing has to give back the shipped file byte for byte ('new', 'clear', 'update' and
'version diff' rely on it), and every saved value has to be read back unchanged.
Runs on copies of podded.py, never on the file itself: python3 test_selfmodify.py
"""

import ast
import contextlib
import importlib.util
import io
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PODDED = Path(__file__).resolve().parent / "podded.py"
TRICKY_STRINGS = [
    'echo "hi"',
    "echo 'hi'",
    "both ' and \"",
    "back\\slash",
    "ends with backslash \\",
    "tab\there",
    "umlauts äöü ß",
    "line separators \x0b \x0c \x1c \x85 \u2028",
    '"""',
    '""""',
]
PASTEABLE_BUILDS = [
    'FROM alpine\nCMD ["sh", "-c", "echo hi"]',
    "FROM alpine\nRUN apk add a \\\n    b",
    "FROM alpine\nRUN\tprintf 'a\\nb\\t\"' > f \\\n    && cat f \\",
]
ESCAPED_BUILDS = [
    'FROM alpine\nRUN echo """ \\n "',
    "FROM alpine\nRUN echo\t'tab' \x85 \u2028 \r end",
]
TRICKY_BUILDS = TRICKY_STRINGS + PASTEABLE_BUILDS + ESCAPED_BUILDS
LONG_COMMAND = ["-v", "x" * 60 + ":/data", 'echo "y"' * 8]
# the last finished version; older versions cannot save quotes or backslashes, hence simple values
PREVIOUS_VERSION_REF = "main"
SIMPLE_COMMAND = ["-p", "25565:25565", "-v", "./data:/data", "mc:latest", "python3", "start.py"]
SIMPLE_BUILD = "FROM eclipse-temurin:21-jre\nWORKDIR /app\nCOPY . /app"
TIMER = "[Timer]\nOnCalendar=*-*-* 03:00:00\n\n[Service]\nExecStart=/usr/bin/podman exec mc save \\\n  --all"
EDIT_COMMAND = ["-dit", "-p", "8080:80", "--name=x y", "-", "a \nb", "img", "sh", "-c", 'echo "hi"']


def saved_value(src: str, varname: str):
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == varname:
            value = ast.literal_eval(node.value)
            # multi-line (and long) strings are saved as """\n...\n"""
            if (ast.get_source_segment(src, node.value) or "").lstrip("r").startswith('"""'):
                assert value.startswith("\n") and value.endswith("\n"), repr(value)
                return value[1:-1]
            return value
    raise KeyError(varname)


class SelfModifyTest(unittest.TestCase):
    def setUp(self):
        self.original = PODDED.read_text()
        tmp = tempfile.TemporaryDirectory(prefix="podded_selfmodify_")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.file = self.dir / "podded.py"
        self.file.write_text(self.original)

    def load(self):
        spec = importlib.util.spec_from_file_location(f"podded_{id(self)}", self.file)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def cli(
        self, *args: str, env: dict[str, str] | None = None, stdin: str = "", ok: bool = True
    ) -> subprocess.CompletedProcess:
        result = subprocess.run(
            [sys.executable, self.file.name, *args],
            cwd=self.dir,
            capture_output=True,
            text=True,
            input=stdin,
            env=os.environ | (env or {}),
        )
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result

    def set_timer(self, timer: str):
        self.cli("edit", "TIMER", "-", stdin=timer)

    def test_edit_from_stdin(self):
        self.cli("edit", "TIMER", "-", stdin=TIMER + "\n")
        self.cli("edit", "command", "-", stdin="-p 8080:80\n--name='x y'\nimg:latest\n")
        self.cli("edit", "STOP_TIMEOUT", "-", stdin="30\n")
        edited = self.file.read_text()
        self.assertEqual(saved_value(edited, "TIMER"), TIMER)
        self.assertEqual(
            saved_value(edited, "COMMAND"), ["-p", "8080:80", "--name=x y", "img:latest"]
        )
        self.assertIn("\nSTOP_TIMEOUT = 30\n", edited)

        # without '-', piped stdin is ignored and the editor is used
        editor = shlex.join(
            [sys.executable, "-c", "open(__import__('sys').argv[1], 'w').write('7')"]
        )
        self.cli("edit", "STOP_TIMEOUT", stdin="99\n", env={"EDITOR": editor})
        self.assertIn("\nSTOP_TIMEOUT = 7\n", self.file.read_text())

        before = self.file.read_text()
        self.cli("edit", "TIMER", "x", stdin="[Timer]\n", ok=False)
        self.assertEqual(self.file.read_text(), before)

    def test_cleared_values_cover_the_self_modifying_config(self):
        section = self.original.split("# === START SELF-MODIFYING CONFIG ===")[1]
        section = section.split("# === END SELF-MODIFYING CONFIG ===")[0]
        names = {node.targets[0].id for node in ast.parse(section).body}  # type: ignore[attr-defined]
        self.assertEqual({key.upper() for key in self.load()._CLEARED}, names)

    def test_shipped_file_is_cleared(self):
        cleared, _ = self.load()._modify(self.original, plevel=0, **self.load()._CLEARED)
        self.assertEqual(cleared, self.original)

    def test_values_round_trip(self):
        podded = self.load()
        cases = [("build", "BUILD", b, b.strip()) for b in TRICKY_BUILDS]
        cases += [("timer", "TIMER", b, b.strip()) for b in TRICKY_BUILDS]
        cases += [("command", "COMMAND", c, c) for c in (TRICKY_STRINGS, LONG_COMMAND)]
        cases += [("lock", "LOCK", True, True)]
        for key, varname, value, expected in cases:
            with self.subTest(varname=varname, value=value):
                filled, _ = podded._modify(self.original, plevel=0, **{key: value})
                self.assertEqual(saved_value(filled, varname), expected)
                cleared, _ = podded._modify(filled, plevel=0, **podded._CLEARED)
                self.assertEqual(cleared, self.original)

    def test_containerfile_is_saved_verbatim(self):
        podded = self.load()
        for build in PASTEABLE_BUILDS:
            with self.subTest(build=build):
                filled, _ = podded._modify(self.original, plevel=0, build=build)
                self.assertIn(f'BUILD = r"""\n{build}\n"""\n', filled)
        for build in ESCAPED_BUILDS:
            with self.subTest(build=build):
                filled, _ = podded._modify(self.original, plevel=0, build=build)
                self.assertIn('BUILD = """\n', filled)

    def test_cli_save_clear_new_copy(self):
        containerfile = self.dir / "Containerfile"
        containerfile.write_text(PASTEABLE_BUILDS[-1] + "\n")
        self.cli("cmd", *TRICKY_STRINGS)
        self.cli("build-copy", containerfile.name)
        self.set_timer(TIMER)
        filled = self.file.read_text()
        self.assertEqual(saved_value(filled, "COMMAND"), TRICKY_STRINGS)
        self.assertEqual(saved_value(filled, "BUILD"), PASTEABLE_BUILDS[-1])
        self.assertEqual(saved_value(filled, "TIMER"), TIMER)
        self.assertIn(f'TIMER = r"""\n{TIMER}\n"""\n', filled)

        self.cli("clear", "timer")
        self.assertIn('\nTIMER = ""\n', self.file.read_text())
        self.set_timer(TIMER)

        self.cli("new", "new.py")
        self.assertEqual((self.dir / "new.py").read_text(), self.original)
        self.cli("clear")
        self.assertEqual(self.file.read_text(), self.original)
        self.cli("copy", "copy.py")
        self.assertEqual((self.dir / "copy.py").read_text(), self.original)

    def test_edit_command_shows_lines_and_keeps_file(self):
        self.cli("cmd", *EDIT_COMMAND)
        filled = self.file.read_text()
        shown = self.dir / "shown.txt"
        copy_editor = f"import shutil, sys; shutil.copy(sys.argv[1], {str(shown)!r})"
        self.cli("edit", "COMMAND", env={"EDITOR": shlex.join([sys.executable, "-c", copy_editor])})

        self.assertEqual(self.file.read_text(), filled)
        expected = "-dit\n-p 8080:80\n'--name=x y'\n- 'a \nb' img sh\n-c 'echo \"hi\"'"
        self.assertEqual(shown.read_text(), expected)
        self.assertEqual(shlex.split(expected), EDIT_COMMAND)

    def with_current_as_upstream(self, podded, *commands: list[str]) -> str:
        def upstream(*_args, **_kwargs):
            return io.BytesIO(self.original.encode())

        stdout = io.StringIO()
        with (
            mock.patch("urllib.request.urlopen", upstream),
            mock.patch("builtins.input", return_value="y"),
            contextlib.redirect_stdout(stdout),
        ):
            for command in commands:
                podded.main_(command)
        return stdout.getvalue()

    def test_update_and_version_diff_with_identical_upstream(self):
        self.cli("cmd", *TRICKY_STRINGS)
        self.set_timer(TIMER)
        filled = self.file.read_text()
        self.assertEqual(saved_value(filled, "TIMER"), TIMER)
        stdout = self.with_current_as_upstream(self.load(), ["version", "diff"], ["update"])
        self.assertIn("unchanged", stdout)
        self.assertEqual(self.file.read_text(), filled)

    def test_update_from_previous_version_keeps_values(self):
        # the previous version's own 'update' code runs, as it would on a user's machine
        previous = subprocess.run(
            ["git", "show", f"{PREVIOUS_VERSION_REF}:podded.py"],
            cwd=PODDED.parent,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.file.write_text(previous)
        (self.dir / "Containerfile").write_text(SIMPLE_BUILD + "\n")
        self.cli("cmd", *SIMPLE_COMMAND)
        self.cli("build-copy", "Containerfile")

        self.with_current_as_upstream(self.load(), ["update"])
        updated = self.file.read_text()
        self.assertEqual(saved_value(updated, "COMMAND"), SIMPLE_COMMAND)
        self.assertEqual(saved_value(updated, "BUILD"), SIMPLE_BUILD)
        self.cli("help")
        cleared, _ = self.load()._modify(updated, plevel=0, **self.load()._CLEARED)
        self.assertEqual(cleared, self.original)


if __name__ == "__main__":
    unittest.main()
