"""Cross-team thread roots (T-5 / W-146).

Run:  python -m pytest tests/test_cross_team_thread.py -q

Pins Q-2: each board owns its own row, and the rows of one conversation are
joined by ONE shared thread root (``link.id``). ``reply_to`` is stored
board-local on each side and translated at send by a bounded read; when the
root is outside that read the reply says ``thread_lost`` instead of silently
losing the thread.
"""
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from test_cmd_roster import env_no_daemon
from test_links import A_MANAGER, B_MANAGER, Rig as TwoTeamRig

from herdr_team import cmd_board, peer_asks, store


class ThreadRootTests(TwoTeamRig):
    def setUp(self):
        super().setUp()
        self.link()

    def as_alpha_manager(self):
        return env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1")   # alpha-reviewer

    def as_beta_manager(self):
        return env_no_daemon(self.ts, HERDR_PANE_ID="w7:p1")   # beta-worker

    def board(self, team):
        return store.BoardStore(self.ts.session.team(team)).read()

    def row(self, team, seq):
        return next(r for r in self.board(team) if r["seq"] == seq)

    def ask(self, text="can you take 115?"):
        code, payload, err = self.cli(["post", "--to", "team:beta", "--kind", "question", text],
                                      env=self.as_alpha_manager())
        self.assertEqual(code, 0, err)
        return payload

    # -- Q-2: one shared root, board-local reply seqs ------------------------

    def test_one_shared_root_and_board_local_reply_seqs(self):
        first = self.ask()
        root_id = first["link"]["id"]
        delivered = self.row("beta", first["link"]["delivered_seq"])
        mirror = self.row("alpha", first["link"]["mirror_seq"])
        # One thread root shared by both copies ...
        self.assertEqual(delivered["link"]["id"], root_id)
        self.assertEqual(mirror["link"]["id"], root_id)
        self.assertEqual((delivered["link"]["from_team"], delivered["link"]["to_team"]), ("alpha", "beta"))
        # ... while each board owns its own row: the mirror is marked, the
        # delivered copy is not (their seq numbers are per board and may coincide).
        self.assertTrue(mirror["link"].get("mirror"))
        self.assertNotIn("mirror", delivered["link"])

        code, reply, err = self.cli(
            ["--team", "beta", "post", "--to", "team:alpha", "--kind", "answer",
             "--reply-to", str(first["link"]["delivered_seq"]), "yes, on it"],
            env=self.as_beta_manager())
        self.assertEqual(code, 0, err)
        # The stored reply is board-local on each side ...
        beta_mirror = self.row("beta", reply["link"]["mirror_seq"])
        alpha_delivered = self.row("alpha", reply["link"]["delivered_seq"])
        self.assertEqual(beta_mirror["reply_to"], first["link"]["delivered_seq"])
        self.assertEqual(alpha_delivered["reply_to"], first["link"]["mirror_seq"])
        # ... and translated at send, so the root is found from both sides.
        self.assertEqual(reply["link"]["reply_to_id"], root_id)
        self.assertEqual(alpha_delivered["link"]["reply_to_id"], root_id)

    # -- the two boards' own rows have distinct owners -----------------------

    def test_the_sender_may_retract_and_the_target_may_not_edit(self):
        first = self.ask()
        # the target did not write the copy it received: it may not edit it
        code, _p, err = self.cli(["--team", "beta", "edit", str(first["link"]["delivered_seq"]), "rewritten"],
                                 env=self.as_beta_manager())
        self.assertEqual((code, err["code"]), (1, "author_mismatch"))
        # the sender may retract its own mirror row
        code, _p, err = self.cli(["--team", "alpha", "retract", str(first["link"]["mirror_seq"])],
                                 env=self.as_alpha_manager())
        self.assertEqual(code, 0, err)

    # -- one answer closes the ask once -------------------------------------

    def test_one_answer_closes_the_ask_once(self):
        first = self.ask()
        dseq = first["link"]["delivered_seq"]
        pending = lambda: [a for a in peer_asks.pending(self.ts.session.team("beta")) if a.get("seq") == dseq]
        self.assertTrue(pending(), "the delivered ask is pending on beta's board")
        for text in ("yes", "yes again"):
            code, _p, err = self.cli(
                ["--team", "beta", "post", "--to", "team:alpha", "--kind", "answer",
                 "--reply-to", str(dseq), text], env=self.as_beta_manager())
            self.assertEqual(code, 0, err)
        self.assertEqual(pending(), [], "one answer closes it, a second adds nothing")

    # -- out-of-window root -> thread_lost ----------------------------------

    def test_an_out_of_window_root_is_thread_lost(self):
        first = self.ask()
        with mock.patch.object(cmd_board, "_seq_of_link_message", lambda *a, **k: None):
            code, reply, err = self.cli(
                ["--team", "beta", "post", "--to", "team:alpha", "--kind", "answer",
                 "--reply-to", str(first["link"]["delivered_seq"]), "late answer"],
                env=self.as_beta_manager())
        self.assertEqual(code, 0, err)
        # Both copies say the root could not be reconstructed, not that none exists.
        self.assertTrue(self.row("beta", reply["link"]["mirror_seq"])["link"].get("thread_lost"))
        self.assertTrue(self.row("alpha", reply["link"]["delivered_seq"])["link"].get("thread_lost"))


if __name__ == "__main__":
    unittest.main()
