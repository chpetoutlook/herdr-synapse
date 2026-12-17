"""Cross-team review verdict (T-13 / W-149).

Run:  python -m pytest tests/test_cross_team_review.py -q

A reviewer from team B is accepted on team A's item as ``team:<team>/<member>``
(read-only against B's roster), matched at verdict time by the pair the entry
records, and B's approval settles A's review.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from test_cmd_roster import env_no_daemon
from test_links import Rig as TwoTeamRig
from test_workspace_team import add_team

from herdr_team import cmd_work, links, store
from herdr_team import work as W
from herdr_team.errors import HerdrTeamError
from herdr_team.identity import Author


class ReviewerValidationTests(unittest.TestCase):
    def setUp(self):
        from support import TempState
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        add_team(self.ts, "beta", "w7")
        self.doc = store.read_json(self.ts.team.team_json)

    def test_a_reviewer_from_a_linked_roster_is_accepted(self):
        out = cmd_work._validate_reviewers(self.doc, self.ts.team_name, ["team:beta/beta-worker"], self.ts.session)
        self.assertEqual(out, ["team:beta/beta-worker"])

    def test_a_reviewer_nobody_holds_is_refused(self):
        with self.assertRaises(HerdrTeamError) as caught:
            cmd_work._validate_reviewers(self.doc, self.ts.team_name, ["team:beta:ghost"], self.ts.session)
        self.assertEqual(caught.exception.code, "recipient_unknown")

    def test_an_unknown_team_is_refused(self):
        with self.assertRaises(HerdrTeamError):
            cmd_work._validate_reviewers(self.doc, self.ts.team_name, ["team:nosuch/beta-worker"], self.ts.session)

    def test_the_verdict_matches_the_recorded_pair_not_the_bare_name(self):
        links.link(self.ts.session, self.ts.team_name, "beta", by="operator")
        entry = ["team:beta/beta-worker"]
        self.assertTrue(cmd_work._is_remote_reviewer(
            Author("beta-worker", "claude", "cli", True, team="beta"), entry, self.ts.session, self.ts.team_name))
        self.assertFalse(cmd_work._is_remote_reviewer(
            Author("beta-worker", "claude", "cli", True, team="gamma"), entry, self.ts.session, self.ts.team_name))
        self.assertFalse(cmd_work._is_remote_reviewer(
            Author("someone", "claude", "cli", True, team="beta"), entry, self.ts.session, self.ts.team_name))

    def test_an_unlinked_team_cannot_review(self):
        entry = ["team:beta/beta-worker"]
        self.assertFalse(cmd_work._is_remote_reviewer(
            Author("beta-worker", "claude", "cli", True, team="beta"), entry, self.ts.session, self.ts.team_name))

    def test_the_review_record_carries_the_reviewer_team(self):
        item = W.Item(id="W-1", title="t", requester="r", created_at="2026-12-13T00:00:00Z",
                      status=W.STATUS_IN_REVIEW)
        items = {"W-1": item}
        W._apply(items, {"v": 1, "op": W.OP_REVIEW, "id": "W-1", "at": "2026-12-13T00:00:00Z",
                         "by": "beta-worker", "from_team": "beta", "verdict": "approved", "note": "ok"})
        self.assertEqual(items["W-1"].reviews[-1]["team"], "beta")


class ReviewAcrossTeams(TwoTeamRig):
    def _item_with_foreign_reviewer(self, wid_env):
        code, payload, err = self.cli(
            ["--team", "alpha", "work", "add", "cross review", "--to", "alpha-worker",
             "--review-by", "team:beta/beta-worker", "--acceptance", "the verdict settles it"],
            env=wid_env)
        self.assertEqual(code, 0, err)
        wid = payload.get("id") or (payload.get("work") or {}).get("id")
        worker = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p2")
        self.assertEqual(self.cli(["--team", "alpha", "work", "claim", wid], env=worker)[0], 0)
        code, _p, err = self.cli(["--team", "alpha", "work", "done", wid, "--outcome", "succeeded",
                                 "--summary", "ready for the foreign reviewer"], env=worker)
        self.assertEqual(code, 0, err)
        return wid

    def test_a_linked_named_reviewer_settles_the_review(self):
        """T-13 E2E: B's verdict settles A's review, recorded with B as its team."""
        self.link()
        alpha_manager = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1")
        wid = self._item_with_foreign_reviewer(alpha_manager)

        beta_reviewer = env_no_daemon(self.ts, HERDR_PANE_ID="w7:p1")
        code, _p, err = self.cli(["--team", "alpha", "work", "review", wid, "--approve"], env=beta_reviewer)
        self.assertEqual(code, 0, err)

        code, shown, err = self.cli(["--team", "alpha", "work", "show", wid, "--json"], env=alpha_manager)
        self.assertEqual(code, 0, err)
        item = shown.get("work") or {}
        self.assertEqual(item.get("status"), "done")
        self.assertEqual(item.get("reviews", [{}])[-1].get("team"), "beta")

    def test_an_unlinked_named_reviewer_is_refused(self):
        """No active link: the same reviewer is not recognised (no membership widening).

        The refusal code depends on how far identity resolves the seat: with
        cross-team coordination resolved by default it is ``author_mismatch``
        (the review gate denies it); without that resolution it is
        ``not_a_member``. The pinned fact is the substantive one: refused, and
        the item is untouched.
        """
        alpha_manager = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1")
        wid = self._item_with_foreign_reviewer(alpha_manager)
        beta_reviewer = env_no_daemon(self.ts, HERDR_PANE_ID="w7:p1")
        code, _p, err = self.cli(["--team", "alpha", "work", "review", wid, "--approve"], env=beta_reviewer)
        self.assertNotEqual(code, 0, err)
        self.assertIn(err["code"], ("not_a_member", "author_mismatch"))
        code, shown, err = self.cli(["--team", "alpha", "work", "show", wid, "--json"], env=alpha_manager)
        self.assertEqual(code, 0, err)
        self.assertEqual((shown.get("work") or {}).get("status"), "in_review",
                         "the unlinked verdict changed nothing")


if __name__ == "__main__":
    unittest.main()
