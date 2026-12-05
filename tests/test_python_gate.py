"""The Windows interpreter gate (W-27 / W-28) is refused BY NAME, in the CLI.

The Windows launchers used to probe the version with a SECOND interpreter
(``py -3 --version``) before they started the CLI. That probe cost a second
process on the hot path of every CLI call, so it is gone: the gate now runs
INSIDE the interpreter the launcher starts, in ``cli._require_python``, and
the CLI refuses an interpreter older than 3.9 by name - the same JSON, the
same exit code, the same refusal the launcher used to make.

This gate is on the path EVERY Windows CLI call takes, and nothing referenced
it, so it is pinned here:

* an old interpreter on Windows is refused - the code, the exit code and the
  JSON on stderr, and nothing is created;
* a new enough interpreter is a no-op;
* on unix it is a no-op, because the POSIX launcher keeps its own gate: it
  pays one fork and ``exec``s, so the probe is cheap there, and a gate that
  fired on unix as well would change the unix branch - the refusal would come
  from the CLI instead of from the launcher the caller sees.
"""
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from herdr_team import cli
from herdr_team.errors import EXIT_REFUSED


class PythonGateTests(unittest.TestCase):
    """``cli._require_python`` - the gate the Windows launcher now leans on."""

    def _refuse(self, version, platform):
        """Run the gate as if the interpreter were ``version`` on ``platform``."""
        stderr = io.StringIO()
        with mock.patch.object(sys, "version_info", version), \
                mock.patch.object(os, "name", platform), \
                mock.patch.object(sys, "stderr", stderr):
            with self.assertRaises(SystemExit) as caught:
                cli._require_python()
        return caught.exception.code, stderr.getvalue()

    def test_an_old_interpreter_on_windows_is_refused_by_name(self):
        code, stderr = self._refuse((3, 8, 19), "nt")
        self.assertEqual(code, EXIT_REFUSED, "the refusal keeps the launcher's exit code")
        self.assertNotIn("Traceback", stderr)
        payload = json.loads(stderr.strip().splitlines()[-1])
        self.assertEqual(payload["code"], "python_too_old")
        self.assertIn("3.9", payload["message"], "the message must name the version it needs")
        self.assertIn("3.8.19", payload["message"], "the message must name the version it found")

    def test_the_refusal_creates_nothing(self):
        with tempfile.TemporaryDirectory() as scratch:
            env = dict(os.environ, HERDR_TEAM_STATE_DIR=scratch)
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.object(sys, "version_info", (3, 8, 19)), \
                    mock.patch.object(os, "name", "nt"), \
                    mock.patch.object(sys, "stderr", io.StringIO()):
                with self.assertRaises(SystemExit):
                    cli._require_python()
            self.assertEqual(os.listdir(scratch), [], "the refusal must not create anything")

    def test_a_new_enough_interpreter_is_a_no_op(self):
        for version in ((3, 9, 0), (3, 10, 0), (3, 12, 4)):
            with self.subTest(version=version):
                stderr = io.StringIO()
                with mock.patch.object(sys, "version_info", version), \
                        mock.patch.object(os, "name", "nt"), \
                        mock.patch.object(sys, "stderr", stderr):
                    self.assertIsNone(cli._require_python())
                self.assertEqual(stderr.getvalue(), "", "a good interpreter is not a refusal")

    def test_it_is_a_no_op_on_unix(self):
        """The POSIX launcher keeps its own gate; the CLI must not change that."""
        stderr = io.StringIO()
        with mock.patch.object(sys, "version_info", (3, 8, 19)), \
                mock.patch.object(os, "name", "posix"), \
                mock.patch.object(sys, "stderr", stderr):
            self.assertIsNone(cli._require_python())
        self.assertEqual(stderr.getvalue(), "")


if __name__ == "__main__":  # pragma: no cover - manual probe
    unittest.main()
