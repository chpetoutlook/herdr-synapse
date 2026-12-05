"""The Windows launchers resolve their plugin root from their OWN location and
verify it before they start Python (W-19).

The resolve half was measured: after a SHIFT, cmd.exe's drive-and-path
expansion of the zero argument is the CALLER's working directory, so a root
resolved after the argument guard came from the caller and every invocation
died with No module named herdr_team - three fleet-wide outages in one
afternoon. The root is therefore resolved before any argument handling.

The verify half is here: with the package or the vendor runtime missing, the
launcher refuses with a NAMED JSON error saying what it could not find, and
never starts Python. The checks are two existence tests - cheap enough for
every invocation - and they depend on nothing the caller controls.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
CMD_LAUNCHER = PLUGIN_ROOT / "bin" / "herdr-synapse.cmd"
PS1_LAUNCHER = PLUGIN_ROOT / "bin" / "herdr-synapse.ps1"


def _launchers():
    if os.name != "nt":
        return []
    return [p for p in (CMD_LAUNCHER, PS1_LAUNCHER) if p.is_file()]


def _run(launcher, args, cwd=None, env=None):
    if launcher.suffix == ".ps1":
        command = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(launcher)] + args
    else:
        command = ["cmd", "/c", str(launcher)] + args
    child_env = dict(os.environ)
    if env:
        child_env.update(env)
    return subprocess.run(command, capture_output=True, text=True, timeout=180, cwd=cwd, env=child_env)


class PluginRootTests(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(tempfile.mkdtemp(prefix="ht-root-"))
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)

    def _fake_root(self, with_package=True, with_vendor=True):
        """A directory that looks like a plugin root, or does not."""
        root = self.scratch / ("root{}".format(len(list(self.scratch.iterdir()))))
        (root / "bin").mkdir(parents=True)
        for launcher in _launchers():
            shutil.copy2(launcher, root / "bin" / launcher.name)
        if with_package:
            (root / "herdr_team").mkdir()
            (root / "herdr_team" / "cli.py").write_text("# stub\n", encoding="utf-8")
        if with_vendor:
            (root / "vendor" / "win_curses").mkdir(parents=True)
        return root

    def test_the_root_is_the_same_from_any_working_directory(self):
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        for launcher in launchers:
            with self.subTest(launcher=launcher.name):
                answers = set()
                for cwd in (str(self.scratch), os.path.expanduser("~"), tempfile.gettempdir()):
                    out = _run(launcher, ["--version"], cwd=cwd)
                    self.assertEqual(out.returncode, 0, out.stderr[:200])
                    answers.add(out.stdout.strip())
                self.assertEqual(len(answers), 1, "the answer must not depend on the working directory")

    def test_a_root_without_the_package_is_refused_by_name(self):
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        for launcher in launchers:
            with self.subTest(launcher=launcher.name):
                root = self._fake_root(with_package=False, with_vendor=True)
                out = _run(root / "bin" / launcher.name, ["--version"], cwd=str(self.scratch))
                self.assertNotEqual(out.returncode, 0)
                self.assertNotIn("Traceback", out.stderr)
                payload = json.loads(out.stderr.strip().splitlines()[-1])
                self.assertEqual(payload["code"], "plugin_root_incomplete")
                self.assertEqual(payload["missing"], "herdr_team")

    def test_a_root_without_the_vendor_runtime_is_refused_by_name(self):
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        for launcher in launchers:
            with self.subTest(launcher=launcher.name):
                root = self._fake_root(with_package=True, with_vendor=False)
                out = _run(root / "bin" / launcher.name, ["--version"], cwd=str(self.scratch))
                self.assertNotEqual(out.returncode, 0)
                self.assertNotIn("Traceback", out.stderr)
                payload = json.loads(out.stderr.strip().splitlines()[-1])
                self.assertEqual(payload["code"], "plugin_root_incomplete")
                self.assertEqual(payload["missing"], "vendor/win_curses")

    def test_the_refusal_does_not_start_python(self):
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        for launcher in launchers:
            with self.subTest(launcher=launcher.name):
                root = self._fake_root(with_package=False, with_vendor=False)
                out = _run(root / "bin" / launcher.name, ["--version"], cwd=str(self.scratch))
                # a python that started would have said so; the refusal is the
                # launcher's own, and it is JSON
                self.assertNotIn("No module named", out.stderr)
                self.assertNotIn("Traceback", out.stderr)
                self.assertEqual(json.loads(out.stderr.strip().splitlines()[-1])["code"],
                                 "plugin_root_incomplete")


class MissingInterpreterTests(unittest.TestCase):
    """A named interpreter that is not there is refused BY NAME (W-28).

    The launcher used to probe the version with a SECOND interpreter, and that
    probe was also what caught a missing one. The probe is gone - one
    interpreter now does both the gate and the work - so the refusal has to
    survive without it: a named interpreter that is a PATH is refused by a
    file test, and a named interpreter that is a COMMAND is refused from the
    exit code cmd.exe gives for a command it cannot find (9009).

    Both twins must answer the SAME refusal: one JSON object on stderr, the
    code ``python_missing``, exit 1 - and never a raw shell error instead.
    """

    def _refusal(self, launcher, named):
        out = _run(launcher, ["--version"], env={"HERDR_TEAM_PYTHON": named})
        self.assertEqual(out.returncode, 1, out.stderr[:300])
        self.assertNotIn("Traceback", out.stderr)
        lines = [ln for ln in (out.stderr or "").strip().splitlines() if ln.strip()]
        payload = json.loads(lines[-1])
        self.assertEqual(payload["code"], "python_missing")
        return payload

    def test_a_named_interpreter_that_is_not_there_is_refused_by_name(self):
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        missing = "C:\\nonexistent\\herdr-synapse-python.exe"
        for launcher in launchers:
            with self.subTest(launcher=launcher.name):
                payload = self._refusal(launcher, missing)
                self.assertIn("HERDR_TEAM_PYTHON", payload["message"])

    def test_both_twins_refuse_the_same_way(self):
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        missing = "C:\\nonexistent\\herdr-synapse-python.exe"
        payloads = [self._refusal(launcher, missing) for launcher in launchers]
        self.assertEqual(len(set(p["code"] for p in payloads)), 1, "the twins must refuse the same way")

    def test_the_refusal_does_not_start_the_cli(self):
        """The refusal is the launcher's own: the CLI never ran, so there is no
        usage error and no traceback in its place."""
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        missing = "C:\\nonexistent\\herdr-synapse-python.exe"
        for launcher in launchers:
            with self.subTest(launcher=launcher.name):
                out = _run(launcher, ["--version"], env={"HERDR_TEAM_PYTHON": missing})
                self.assertNotIn("usage", out.stderr.lower())
                self.assertNotIn("No module named", out.stderr)


if __name__ == "__main__":  # pragma: no cover - manual probe
    sys.exit(unittest.main())
