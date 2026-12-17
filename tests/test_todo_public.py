"""A todo pad is readable by the team, writable only by its owner.

Run:  python -m pytest tests/test_todo_public.py -q

Operator decision 2026-12-17: any member of a team may READ another member's
todo pad. Reading is audited and changes nothing; every write stays the
owner's (--member is refused for them).
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from herdr_team import identity
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli
from support import TempState


class TodoPadTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)

    def cli(self, *argv, pane=None):
        overrides = {"HERDR_PANE_ID": pane} if pane else {}
        return json_out(run_cli(["--json", "--team", "alpha"] + list(argv),
                                env_no_daemon(self.ts, **overrides), live_api()))

    def reviewer_adds(self, text="review the patch"):
        code, payload, err = self.cli("todo", "add", text, pane="w2:p1")
        self.assertEqual(code, 0, err)
        return payload["todo"]["id"]

    def pad_bytes(self, member):
        path = self.ts.team.root / "todos" / (member + ".json")
        return path.read_bytes() if path.exists() else b""

    def test_a_member_reads_another_members_pad(self):
        entry = self.reviewer_adds()
        code, payload, err = self.cli("todo", "list", "--member", "alpha-reviewer", pane="w2:p2")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["member"], "alpha-reviewer")
        self.assertEqual([t["id"] for t in payload["todos"]], [entry])

    def test_the_read_changes_nothing_and_is_audited(self):
        self.reviewer_adds()
        before = self.pad_bytes("alpha-reviewer")
        self.cli("todo", "list", "--member", "alpha-reviewer", pane="w2:p2")
        self.assertEqual(self.pad_bytes("alpha-reviewer"), before)
        events = [e.get("event") for e in identity.read_audit(self.ts.layout, "alpha")]
        self.assertIn("todo_read_other", events)

    def test_only_the_owner_writes_a_pad(self):
        code, _p, err = self.cli("todo", "add", "sneaky", "--member", "alpha-reviewer", pane="w2:p2")
        self.assertEqual((code, err["code"]), (2, "usage"))
        self.assertEqual(self.pad_bytes("alpha-reviewer"), b"")

    def test_an_unknown_member_is_refused(self):
        code, _p, err = self.cli("todo", "list", "--member", "ghost", pane="w2:p2")
        self.assertNotEqual(code, 0)
        self.assertIn(err["code"], ("recipient_unknown", "member_not_found"))


if __name__ == "__main__":
    unittest.main()
