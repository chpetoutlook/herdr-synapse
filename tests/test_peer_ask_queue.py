"""Tests for the peer-ask queue view (``asks --peer``, W-110).

Run:  python -m pytest tests/test_peer_ask_queue.py -q

What is pinned: a member-to-member asking post is listed with who asked whom
and how long it has waited, an addressed reply or a retract removes it, and
the operator ask view is untouched by the peer half.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli

from herdr_team import store

ASKER_PANE = "w2:p2"     # alpha-worker
TARGET = "alpha-reviewer"


class PeerAskQueue(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)

    def cli(self, *argv, pane=None):
        overrides = {"HERDR_PANE_ID": pane} if pane else {}
        return json_out(run_cli(["--json"] + list(argv),
                                env_no_daemon(self.ts, **overrides), live_api()))

    def ask(self, text="can you confirm the gate?", kind="question"):
        code, payload, err = self.cli("--team", "alpha", "post", "--to", TARGET,
                                     "--kind", kind, "--no-wait", text, pane=ASKER_PANE)
        self.assertEqual(code, 0, err)
        return payload["seq"]

    def peer_rows(self):
        code, payload, err = self.cli("--team", "alpha", "asks", "--peer")
        self.assertEqual(code, 0, err)
        return payload["peer_pending"]

    def test_a_pending_peer_ask_is_listed_with_targets_and_age(self):
        seq = self.ask()
        rows = self.peer_rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual((rows[0]["seq"], rows[0]["from"], rows[0]["to"], rows[0]["kind"]),
                         (seq, "alpha-worker", [TARGET], "question"))
        self.assertTrue(rows[0]["ts"])

    def test_an_addressed_reply_clears_the_ask(self):
        seq = self.ask()
        code, _p, err = self.cli("--team", "alpha", "post", "--to", "alpha-worker", "--kind",
                                "answer", "--reply-to", str(seq), "--no-wait", "yes, confirmed",
                                pane="w2:p1")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.peer_rows(), [])

    def test_an_unaddressed_note_does_not_clear_the_ask(self):
        seq = self.ask()
        code, _p, err = self.cli("--team", "alpha", "post", "--to", "all", "--kind", "note",
                                "--no-wait", "I read it", pane="w2:p1")
        self.assertEqual(code, 0, err)
        self.assertEqual([r["seq"] for r in self.peer_rows()], [seq], "reading is not answering")

    def test_a_retracted_ask_is_not_listed(self):
        seq = self.ask()
        code, _p, err = self.cli("--team", "alpha", "retract", str(seq), pane=ASKER_PANE)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.peer_rows(), [])

    def test_the_empty_case_says_so(self):
        self.assertEqual(self.peer_rows(), [])

    def test_the_operator_view_is_unchanged_by_the_peer_half(self):
        self.ask()
        code, payload, err = self.cli("--team", "alpha", "asks")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["pending"], [], "a peer ask is not an operator ask")


if __name__ == "__main__":
    unittest.main()
