"""The role verb (2026-12-13): a member's role can change after the join.

The role routes work (``role:<r>``), resolves reviewers and managers, and keys
the party ``(team, role)`` that verification compares - so a change is a real
roster act: authorized, validated, and announced on the board.
"""
import unittest

from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli


class RoleTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.api = live_api()

    def test_the_operator_changes_a_role_and_it_is_recorded(self):
        from herdr_team import roster, store

        env = env_no_daemon(self.ts)
        code, payload, err = json_out(run_cli(
            ["--json", "--team", "alpha", "role", "alpha-worker", "organizer"], env, self.api))
        self.assertEqual(code, 0, err)
        self.assertEqual((payload["member"], payload["role"]), ("alpha-worker", "organizer"))
        self.assertEqual(payload["previous_roles"][-1]["role"], "worker")
        team = roster.load_team(self.ts.team)
        self.assertEqual(team.find("alpha-worker").role, "organizer")
        events = [r for r in store.BoardStore(self.ts.team).read() if r.get("event") == "role_changed"]
        self.assertEqual(len(events), 1)

    def test_a_member_cannot_change_a_peer_role(self):
        env = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1")
        code, _payload, err = json_out(run_cli(
            ["--json", "--team", "alpha", "role", "alpha-worker", "organizer"], env, self.api))
        self.assertEqual(code, 1)
        self.assertTrue(err.get("code"))


if __name__ == "__main__":
    unittest.main()
