"""WC-3: the cross-team coordination identity path (manager/lead of its own team)."""
import unittest

from herdr_team import identity, roster
from support import TempState


class CrossTeamCoordinationTests(unittest.TestCase):
    def setUp(self):
        members = [{"name": "seat-lead", "role": "lead", "kind": "claude",
                    "terminal_id": "term_lead", "pane_id": "w1:p1", "status": "active"},
                   {"name": "seat-plain", "role": "builder", "kind": "opencode",
                    "terminal_id": "term_plain", "pane_id": "w1:p2", "status": "active"}]
        self.ts = TempState(members=members)
        self.addCleanup(self.ts.cleanup)
        roster.create_team(self.ts.layout, "beta")

    def test_a_lead_of_its_own_team_resolves_for_another(self):
        own, member = identity._cross_team_coordination_member(self.ts.layout, "term_lead", "beta")
        self.assertEqual((own, member.name), ("alpha", "seat-lead"))
        # within its own team it is the ordinary path, not a cross-team one
        self.assertIsNone(identity._cross_team_coordination_member(self.ts.layout, "term_lead", "alpha"))

    def test_a_plain_member_is_not_a_coordinator(self):
        self.assertIsNone(identity._cross_team_coordination_member(self.ts.layout, "term_plain", "beta"))

    def test_an_unknown_terminal_resolves_nothing(self):
        self.assertIsNone(identity._cross_team_coordination_member(self.ts.layout, "term_nobody", "beta"))

    def test_a_member_found_by_widening_is_not_marked_cross_team(self):
        """Regression 2026-12-15: a default-team hint widened to the caller's own team
        must NOT set cross_team_coordination (it made a team's own board read
        subject to its denylist)."""
        from support import FakeApi

        api = FakeApi()
        api.set_response("pane.list", {"type": "pane_list", "panes": [
            {"pane_id": "w1:p1", "terminal_id": "term_lead", "agent": "claude", "workspace_id": "w1", "tab_id": "w1:t1"}]})
        pane = {"pane_id": "w1:p1", "terminal_id": "term_lead", "agent": "claude"}
        origin = {}
        identity._agent_pane_author(self.ts.env_with(), self.ts.layout, api, pane, "w1:p1", origin,
                                    "beta", False, team_explicit=False, cross_team_coordination=True)
        self.assertNotIn("cross_team_coordination", origin)


if __name__ == "__main__":
    unittest.main()
