"""WC-4: the cross-team work gates.

A manager of team alpha acts on team beta's work by default; a plain member
cannot; beta's denylist refuses a feature; nothing writes another team's
authority records.
"""
import json
import unittest

from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli

from herdr_team import roster, store


class CrossTeamWorkTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        roster.create_team(self.ts.layout, "beta")
        # alpha-reviewer is a manager of alpha (the flag is what makes a seat a manager)
        doc = store.read_json(self.ts.team.team_json)
        for m in doc["members"]:
            if m["name"] == "alpha-reviewer":
                m["manager"] = True
        store.write_json(self.ts.team.team_json, doc)
        self.api = live_api()

    def cli(self, *argv, pane="w2:p1"):
        return json_out(run_cli(["--json", "--team", "beta", *argv],
                                env_no_daemon(self.ts, HERDR_PANE_ID=pane), self.api))

    def beta_board(self):
        return store.BoardStore(self.ts.session.team("beta")).read()

    def test_a_manager_of_another_team_creates_work(self):
        code, payload, err = self.cli("work", "add", "Cross item", "--acceptance", "x")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["work"]["status"], "open")
        audit = [r for r in self.beta_board() if r.get("event") is None and (r.get("work") or {}).get("op") == "open"]
        self.assertTrue(audit, "the item is announced on beta's board")

    def test_a_plain_member_cannot(self):
        code, _payload, err = self.cli("work", "add", "Cross item", pane="w2:p2")  # alpha-worker: no manager flag
        self.assertEqual(code, 3)
        self.assertEqual(err["code"], "not_a_member")

    def test_a_denylisted_feature_is_refused(self):
        from herdr_team import cross_team as CT
        from herdr_team import identity
        CT.write_denylist(self.ts.session.team("beta"), features=["work-add"], by="tester")
        code, _payload, err = self.cli("work", "add", "Cross item")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "cross_team_denied")
        self.assertEqual(err["feature"], "work-add")
        # W-311: a refusal is auditable, in the ACTING team's audit.
        rows = [r for r in identity.read_audit(self.ts.layout, "alpha")
                if r.get("event") == "cross_team_denied"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["details"].get("feature"), "work-add")
        self.assertEqual(rows[0]["details"].get("basis"), "denylisted")

    def test_a_manager_posts_on_another_board_and_a_denylist_refuses(self):
        code, payload, err = self.cli("post", "--to", "all", "--kind", "note", "cross hello")
        self.assertEqual(code, 0, err)
        self.assertIsNotNone(payload.get("seq"))
        from herdr_team import cross_team as CT
        CT.write_denylist(self.ts.session.team("beta"), features=["board-post"], by="tester")
        code, _payload, err = self.cli("post", "--to", "all", "--kind", "note", "again")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "cross_team_denied")
        # W-311: the board refusal is auditable too.
        from herdr_team import identity
        rows = [r for r in identity.read_audit(self.ts.layout, "alpha")
                if r.get("event") == "cross_team_denied"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["details"].get("feature"), "board-post")
        self.assertEqual(rows[0]["details"].get("basis"), "denylisted")

    def test_the_denylist_of_another_team_is_not_a_visitors_to_write(self):
        code, _payload, err = self.cli("cross-team", "deny", "work-add")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "cross_team_hard_denied")

    def test_the_teams_own_manager_writes_its_denylist(self):
        code, payload, err = json_out(run_cli(
            ["--json", "--team", "alpha", "cross-team", "deny", "board-retract"],
            env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1"), self.api))
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["features"], ["board-retract"])


if __name__ == "__main__":
    unittest.main()
