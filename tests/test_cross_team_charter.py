"""Operator directive 2026-12-14: a member of synapse or directors may rewrite any team's charter."""
import unittest

from herdr_team import store
from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli
from test_workspace_team import add_team


class CrossTeamCharterTests(unittest.TestCase):
    def rig(self, own_team):
        ts = TempState(team=own_team)
        self.addCleanup(ts.cleanup)
        add_team(ts, "beta", "w7")
        return ts, live_api(), env_no_daemon(ts, HERDR_PANE_ID="w2:p1")

    def set_charter(self, env, api, text, team="beta"):
        return json_out(run_cli(["--json", "--team", team, "charter", "set", text], env, api))

    def test_a_synapse_member_may_rewrite_another_teams_charter(self):
        ts, api, env = self.rig("synapse")
        code, _payload, err = self.set_charter(env, api, "new beta charter")
        self.assertEqual(code, 0, err)
        self.assertEqual(store.read_json(ts.session.team("beta").team_json)["charter"]["text"], "new beta charter")

    def test_a_directors_member_may_too(self):
        ts, api, env = self.rig("directors")
        code, _payload, err = self.set_charter(env, api, "directors wrote this")
        self.assertEqual(code, 0, err)
        self.assertEqual(store.read_json(ts.session.team("beta").team_json)["charter"]["text"], "directors wrote this")

    def test_a_member_of_any_other_team_may_not(self):
        ts, api, env = self.rig("other")
        code, _payload, err = self.set_charter(env, api, "not allowed", team="synapse")
        self.assertEqual(code, 3)  # not_a_member is the unreachable exit
        self.assertEqual(err["code"], "not_a_member")


if __name__ == "__main__":
    unittest.main()
