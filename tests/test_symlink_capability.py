"""The symlink call sites belong to the PRODUCT, and the product can say so (W-9).

The reviewer's blocking finding: ``support.symlink_or_skip`` lives in the
TEST suite, every caller of it is a test file, and the two raw
``os.symlink`` calls that remain in the PRODUCT (``herdr_team/cmd_misc.py``,
the install-cli link branch) can still meet a raw WinError 1314 on a machine
without the symlink privilege - a path the suite could not exercise, so the
suite was green without ever running it.

The port answers with a PRODUCT-side helper:

* ``herdr_team.platform_compat.symlink_or_raise`` creates the symlink and
  turns the one Windows refusal - no symlink privilege - into the CLI's own
  typed error (code ``symlink_unavailable``, exit 1) instead of a traceback.
  On unix it is ``os.symlink`` and nothing else, so the unix behaviour is
  unchanged.
* ``herdr_team.platform_compat.symlink_capability`` answers whether this
  machine can create a symlink at all, so the product and the suite can
  never disagree about it.

These tests assert BOTH branches - a symlink is created where the platform
allows it, and a typed refusal is raised where it does not. Nothing here is
skipped: a skip is exactly what hid the path before.
"""
from __future__ import annotations

import io
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from herdr_team import cli, platform_compat
from herdr_team.errors import HerdrTeamError

from support import FakeApi, TempState, symlink_privilege

PRODUCT_DIR = Path(platform_compat.__file__).resolve().parent

#: the only product functions that may create a symlink
ALLOWED_CALLERS = {
    ("platform_compat.py", "symlink_or_raise"),
    ("platform_compat.py", "symlink_capability"),
}


def _enclosing_function(lines, index):
    """The name of the ``def`` a line sits in (module level -> None)."""
    name = None
    for position in range(index + 1):
        match = re.match(r"^def (\w+)", lines[position])
        if match:
            name = match.group(1)
    return name


def _raw_symlink_sites():
    """Every ``os.symlink(`` in the product, as (file, function) pairs."""
    sites = []
    for path in sorted(PRODUCT_DIR.glob("*.py")):
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            if "os.symlink(" in line and not line.lstrip().startswith("#"):
                sites.append((path.name, _enclosing_function(lines, index)))
    return sites


def _run_cli(argv, env):
    out, err = io.StringIO(), io.StringIO()
    fake = FakeApi()
    with mock.patch("herdr_team.api.HerdrApi", lambda socket_path, env=None, **kw: fake):
        code = cli.main(list(argv), env=env, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


class SymlinkCapability(unittest.TestCase):
    def test_the_capability_is_answered_by_the_platform(self):
        available, reason = platform_compat.symlink_capability()
        self.assertIsInstance(available, bool)
        self.assertTrue(reason.strip(), "the answer must carry a reason")
        # the suite's own probe and the product's probe are two independent
        # measurements of the same fact; they must not disagree.
        suite_available, suite_reason = symlink_privilege()
        self.assertEqual(
            available,
            suite_available,
            "the product and the suite disagree about the symlink privilege: "
            "product says {} ({}), suite says {} ({})".format(
                available, reason, suite_available, suite_reason
            ),
        )

    def test_the_product_helper_creates_the_symlink_or_refuses_with_a_typed_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "target"
            target.write_text("x", encoding="utf-8")
            link = Path(tmp) / "link"
            available, reason = platform_compat.symlink_capability()
            if available:
                platform_compat.symlink_or_raise(target, link)
                self.assertTrue(link.is_symlink(), "the symlink must exist")
                self.assertEqual(os.path.realpath(link), os.path.realpath(target))
            else:
                with self.assertRaises(HerdrTeamError) as caught:
                    platform_compat.symlink_or_raise(target, link)
                error = caught.exception
                self.assertEqual(error.code, "symlink_unavailable")
                self.assertEqual(error.exit_code, 1)
                self.assertIn("symlink", error.message.lower())
                self.assertIn("path", error.details)
                self.assertFalse(link.exists(), "nothing may be created")
                # the reason the platform gave is kept, so the user is told
                # WHY the machine refused
                reason = error.details.get("reason", "")
                self.assertTrue(reason.strip(), "the refusal must carry the platform's reason")
                self.assertTrue(
                    any(word in reason.lower() for word in ("symlink", "privilege", "1314")),
                    "the reason must name the privilege the platform refused: {}".format(reason),
                )


class RawSymlinkSites(unittest.TestCase):
    def test_no_product_call_site_creates_a_raw_symlink(self):
        sites = _raw_symlink_sites()
        self.assertTrue(sites, "the product must still be able to symlink")
        for site in sites:
            self.assertIn(
                site,
                ALLOWED_CALLERS,
                "a raw os.symlink outside {} would meet a raw WinError 1314: {}".format(
                    sorted(ALLOWED_CALLERS), site
                ),
            )


class InstallCliPath(unittest.TestCase):
    def test_the_install_cli_path_meets_no_privilege_error(self):
        # the product path, driven on THIS machine: whatever the platform
        # allows, the outcome is typed - a success, or a refusal in the
        # CLI's own JSON error shape - and never a raw WinError 1314 and
        # never a traceback.
        with TempState() as state:
            code, out, err = _run_cli(["--json", "install-cli", "--yes"], state.env)
            combined = out + err
            self.assertIn(code, (0, 1), "the command must answer, not crash")
            self.assertNotIn("1314", combined, "the raw privilege error leaked")
            self.assertNotIn("Traceback", combined, "the command leaked a traceback")
            if code == 1:
                self.assertTrue(
                    err.lstrip().startswith("{"),
                    "a refusal must be the CLI's JSON error shape",
                )


if __name__ == "__main__":  # pragma: no cover - manual probe
    unittest.main()
