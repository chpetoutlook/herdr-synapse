"""The operator broadcast: a superuser, when directed by the operator, speaks to many seats once."""
import unittest

from herdr_team import store
from herdr_team import superuser_designations as des
from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli
from test_workspace_team import add_team


class OperatorBroadcastTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        add_team(self.ts, "beta", "w7")
        des.DesignationRegistry(self.ts.layout.session).designate(
            pane_id="w2:p1", session_id="w2:p1", source="test")
        self.api = live_api()
        from test_cmd_roster import AGENTS
        self.api.set_response("pane.list", {"type": "pane_list", "panes": [
            {"pane_id": a["pane_id"], "terminal_id": a["terminal_id"], "agent": a["agent"],
             "workspace_id": a["workspace_id"], "tab_id": a["tab_id"], "focused": False,
             "agent_session": {"source": "herdr:codex", "value": "sess-test"} if a["pane_id"] == "w2:p1" else None}
            for a in AGENTS]})

    def cli(self, *argv, pane="w2:p1", session="sess-test"):
        env = env_no_daemon(self.ts, HERDR_PANE_ID=pane, OPENCODE_SESSION_ID=session)
        return json_out(run_cli(["--json"] + list(argv), env, self.api))

    def records(self, team):
        return [r for r in store.BoardStore(self.ts.session.team(team)).read()
                if isinstance(r.get("operator_broadcast"), dict)]

    def test_a_superuser_broadcasts_to_every_team_as_an_operator_record(self):
        code, payload, err = self.cli("broadcast", "hello all", "--all-teams")
        self.assertEqual(code, 0, err)
        for team in ("alpha", "beta"):
            rows = self.records(team)
            self.assertEqual(len(rows), 1, team)
            self.assertEqual(rows[0]["to"], ["all"])
            self.assertTrue(rows[0]["urgent"], "an operator broadcast must not sit behind the broadcast hold")
            self.assertEqual(rows[0]["operator_broadcast"]["directed_by"], "operator")
            self.assertTrue(rows[0]["text"].startswith("[operator broadcast] hello all"))
        self.assertEqual(sorted(payload["teams"]), ["alpha", "beta"])

    def test_role_and_seat_targeting_narrow_the_record(self):
        code, _payload, err = self.cli("broadcast", "to reviewers", "--role", "reviewer")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.records("alpha")[0]["to"], ["alpha-reviewer"])
        self.assertEqual(self.records("beta"), [])
        code, _payload, err = self.cli("broadcast", "to the beta worker", "--agent", "beta-worker")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.records("beta")[0]["to"], ["beta-worker"])

    def test_a_non_superuser_is_refused(self):
        code, _payload, err = self.cli("broadcast", "nope", "--all-teams", pane="w2:p2", session="someone-else")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "author_mismatch")
        self.assertEqual(self.records("alpha"), [])


if __name__ == "__main__":
    unittest.main()
