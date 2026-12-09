"""Operator authority widening (2026-12-08): a team's manager or lead may run the
verbs that used to be the operator's.

Operator instruction: "all verbs are available to managers and leaders". This
lands the in-scope half -- the work gates and the team-operations surfaces --
and deliberately leaves the constitutional layer (appointing a manager, granting
operator authority, creating from a charter or template, binding seats) with the
operator.

Every test here asserts BOTH directions. A gate that admitted everyone would
pass the admission half only, so the refusals are what make these load-bearing:
if someone "fixes" a future break by deleting the refusal, a test below goes red.
"""
from __future__ import annotations

import unittest

from support import TempState

from herdr_team import cmd_roster, cmd_work
from herdr_team.errors import HerdrTeamError
from herdr_team.identity import VIA_CLI, Author

TEAM = "alpha"

MEMBERS = [
    {"name": "boss", "role": "boss", "kind": "codex", "status": "active", "manager": True},
    {"name": "chief", "role": "lead", "kind": "codex", "status": "active", "manager": False},
    {"name": "grunt", "role": "builder", "kind": "codex", "status": "active", "manager": False},
    {"name": "gone", "role": "lead", "kind": "codex", "status": "left", "manager": False},
    {"name": "human", "role": "operator", "kind": "human", "status": "active", "manager": False},
]


class _Rig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState(team=TEAM, members=MEMBERS)
        self.addCleanup(self.ts.cleanup)
        self.doc = {"name": TEAM, "members": MEMBERS}

    def author(self, name, verified=True, operator=False):
        return Author(name, "codex", VIA_CLI, verified, team=TEAM, operator=operator)

    def refuses(self, call, *args):
        """Assert ``call`` refuses with author_mismatch, and return the error."""
        with self.assertRaises(HerdrTeamError) as caught:
            call(*args)
        self.assertEqual(caught.exception.code, "author_mismatch")
        return caught.exception


class TeamLeadPredicateTests(_Rig):
    """The one roster fact both halves are built on."""

    def test_the_manager_flag_is_recognised(self):
        self.assertEqual(cmd_roster._is_team_lead(self.ts.layout, TEAM, self.author("boss")), "manager")

    def test_a_lead_role_is_recognised_even_without_the_manager_flag(self):
        """The synapse team is staffed this way: role lead, manager false."""
        self.assertEqual(cmd_roster._is_team_lead(self.ts.layout, TEAM, self.author("chief")), "lead")

    def test_an_ordinary_builder_is_not_a_lead(self):
        self.assertIsNone(cmd_roster._is_team_lead(self.ts.layout, TEAM, self.author("grunt")))

    def test_a_seat_that_left_is_not_a_lead(self):
        """The role string outlives the seat; the authority must not."""
        self.assertIsNone(cmd_roster._is_team_lead(self.ts.layout, TEAM, self.author("gone")))

    def test_an_unverified_pane_is_not_a_lead_even_when_the_roster_says_so(self):
        """A manager's NAME is not a grant; the pane must still be verified."""
        self.assertIsNone(cmd_roster._is_team_lead(self.ts.layout, TEAM, self.author("boss", verified=False)))

    def test_a_name_merely_Named_lead_is_not_a_lead(self):
        """``operator`` is an authority and a role string is not: likewise ``lead``."""
        outer = self.author("nobody")  # not in the roster at all
        self.assertIsNone(cmd_roster._is_team_lead(self.ts.layout, TEAM, outer))


class TeamOpsSurfacesTests(_Rig):
    """The team-operation verbs now admit the team's own leadership."""

    SURFACES = (
        "rename",
        "remove",
        "dissolve",
        "charter edit",
        "schedule add",
        "link",
        "instructions --adopt",
        "instructions --discard",
    )

    def test_the_manager_may_run_every_team_operation(self):
        for surface in self.SURFACES:
            with self.subTest(surface=surface):
                cmd_roster._team_ops(self.ts.layout, TEAM, self.author("boss"), surface)

    def test_the_lead_may_run_every_team_operation(self):
        for surface in self.SURFACES:
            with self.subTest(surface=surface):
                cmd_roster._team_ops(self.ts.layout, TEAM, self.author("chief"), surface)

    def test_a_plain_member_may_run_none_of_them(self):
        """The hole this must not open: a builder is still a builder."""
        for surface in self.SURFACES:
            with self.subTest(surface=surface):
                self.refuses(cmd_roster._team_ops, self.ts.layout, TEAM, self.author("grunt"), surface)

    def test_a_lead_who_left_may_run_none_of_them(self):
        for surface in self.SURFACES:
            with self.subTest(surface=surface):
                self.refuses(cmd_roster._team_ops, self.ts.layout, TEAM, self.author("gone"), surface)

    def test_the_constitutional_layer_is_untouched(self):
        """Appointing authority and conferring it stay with the operator.

        These are how authority is granted rather than how a team is run, so a
        manager must not reach them by the same door it now uses for its team.
        """
        for name in ("boss", "chief"):
            with self.subTest(name=name):
                self.refuses(cmd_roster._human_only, self.ts.layout, TEAM, self.author(name), "create --manager")


class WorkGateTests(_Rig):
    """The three work verbs that used to be the operator's alone."""

    ACTIONS = (
        "review in place of runner2",
        "close without the review",
        "update --review-by",
    )

    def gate(self, name, action, **kwargs):
        return cmd_work._require_lead(self.ts.layout, TEAM, self.author(name, **kwargs), None, self.doc, action)

    def test_the_manager_may_satisfy_every_work_gate(self):
        for action in self.ACTIONS:
            with self.subTest(action=action):
                self.assertEqual(self.gate("boss", action), "manager")

    def test_the_lead_may_satisfy_every_work_gate(self):
        for action in self.ACTIONS:
            with self.subTest(action=action):
                self.assertEqual(self.gate("chief", action), "lead")

    def test_a_delegate_still_may(self):
        """The widening must not drop the authority that already worked."""
        for action in self.ACTIONS:
            with self.subTest(action=action):
                self.assertEqual(self.gate("grunt", action, operator=True), "delegate")

    def test_a_plain_member_may_satisfy_none_of_them(self):
        for action in self.ACTIONS:
            with self.subTest(action=action):
                self.refuses(cmd_work._require_lead, self.ts.layout, TEAM, self.author("grunt"), None, self.doc, action)

    def test_an_unverified_lead_may_satisfy_none_of_them(self):
        for action in self.ACTIONS:
            with self.subTest(action=action):
                self.refuses(cmd_work._require_lead, self.ts.layout, TEAM,
                             self.author("chief", verified=False), None, self.doc, action)

    def test_the_refusal_names_the_authority_that_would_have_worked(self):
        """A refusal that does not say who CAN act sends the reader to the operator."""
        err = self.refuses(cmd_work._require_lead, self.ts.layout, TEAM,
                           self.author("grunt"), None, self.doc, "close without the review")
        self.assertIn("manager or lead", err.message)

    def test_the_lead_path_is_audited(self):
        """Widening authority without recording it would be a blind spot."""
        from herdr_team import identity

        self.gate("chief", "update --review-by")
        events = [e for e in identity.read_audit(self.ts.layout, TEAM) if e["event"] == "lead_action"]
        self.assertTrue(events, "the lead's act left no audit row")
        self.assertEqual(events[-1]["details"]["authority"], "lead")


class NoVacuousGateTests(unittest.TestCase):
    """The replaced gate must not linger as a wired-but-unreachable check."""

    def test_require_operator_has_no_call_site_in_cmd_work(self):
        """_require_operator is deprecated; a test against it would prove nothing."""
        import io

        src = io.open("herdr_team/cmd_work.py", encoding="utf-8").read()
        wired = [line for line in src.splitlines()
                 if "_require_operator(" in line and not line.lstrip().startswith("def ")]
        self.assertEqual(wired, [], "cmd_work still routes a verb through _require_operator")


if __name__ == "__main__":
    unittest.main()
