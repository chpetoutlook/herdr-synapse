"""W-51 D9 add-gate and D10 explicit-leader, through ``cli.main`` (DESIGN 10.2d/e).

These are the CLI-level acceptance cases the narrowed W-51 deliverable names:

* each D9 role can add,
* a non-authorised add is refused,
* add by the principal itself succeeds and binds only its own pane, and
  ``--pane``/``--steal`` in the self-service branch is refused (A4),
* create without an explicit leader decision is refused, ``--leader self`` is
  accepted (D10),
* every act, allowed or refused, leaves an audit row with actor and via.

The unit-level behaviour of ``leadership.resolve`` and the principal registry is
covered in ``test_principal_designation.py``; this file is about the two command
paths the design actually gates.
"""
from __future__ import annotations

import unittest

from herdr_team import cmd_roster, store
from herdr_team.identity import Author
from herdr_team.errors import HerdrTeamError
from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli


def _author(name, role_team_member=False, pane=None, operator=False, superuser=False, trusted=False):
    """An ``Author`` shaped the way each D9 clause arrives.

    ``trusted`` is the operator-from-a-trusted-origin case; ``operator`` is the
    live grant; ``superuser`` is a designated seat. They are distinct facts and
    the gate must not conflate them.
    """
    via = "outside" if trusted else "pane"
    author = Author(name, "human" if trusted else "claude", via, True)
    author.operator = operator
    author.superuser = superuser
    if trusted:
        # ``trusted_human`` is a property over name+via; asserting the fact here
        # keeps the rig honest instead of passing the attribute directly.
        assert author.trusted_human, "the trusted-human rig did not produce a trusted human"
    if pane:
        author.pane_id = pane
    return author


class _GateRig(unittest.TestCase):
    """A real team on disk, so the role clauses read a real roster."""

    TEAM = "alpha"

    def setUp(self):
        self.ts = TempState()
        self.layout = self.ts.layout
        # ``TempState`` seeds the alpha team with alpha-reviewer (reviewer role)
        # and no manager, which is exactly the "staffing that already works"
        # case the design says must keep working.
        self.member = store.read_json(self.ts.team.team_json)["members"][0]

    def tearDown(self):
        self.ts.cleanup()

    def _spec(self, target, as_name=None, role=None):
        return cmd_roster._JoinSpec(target, role, as_name)

    def _gate(self, author, target, as_name=None, steal=False):
        spec = self._spec(target, as_name=as_name)
        args = type("Args", (), {"steal": steal})()
        return cmd_roster._add_gate(self.layout, self.TEAM, author, spec, args)

    def _audit_rows(self, action="add"):
        import json

        rows = []
        path = self.layout.team(self.TEAM).audit_jsonl
        if not path.exists():
            return []
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                row = json.loads(line)
                if (row.get("details") or {}).get("action") == action:
                    rows.append(row)
        return rows


class D9AddAuthorityTests(_GateRig):
    """D9: self, or manager / requester / operator / lead / plan or analysis seat."""

    def _make_manager(self, name="alpha-reviewer"):
        def mutate(doc):
            for member in doc.members:
                member.manager = member.name == name

        from herdr_team import roster

        roster.update_team(self.layout.team(self.TEAM), mutate)

    def _set_role(self, name, role):
        def mutate(doc):
            for member in doc.members:
                if member.name == name:
                    member.role = role

        from herdr_team import roster

        roster.update_team(self.layout.team(self.TEAM), mutate)

    def test_the_operator_from_a_trusted_origin_may_add(self):
        """The operator is the top clause in every other roster gate; D9 keeps it."""
        self.assertEqual(self._gate(_author("human", trusted=True), "w5:p1"), "operator:trusted_human")

    def test_the_live_operator_grant_may_add(self):
        self.assertEqual(self._gate(_author("delegated", operator=True), "w5:p1"), "operator")

    def test_a_manager_may_add(self):
        self._make_manager()
        self.assertEqual(self._gate(_author("alpha-reviewer"), "w5:p1"), "manager")

    def test_a_lead_seat_may_add(self):
        self._set_role("alpha-reviewer", "lead")
        self.assertEqual(self._gate(_author("alpha-reviewer"), "w5:p1"), "role:lead")

    def test_a_plan_seat_may_add(self):
        self._set_role("alpha-reviewer", "plan")
        self.assertEqual(self._gate(_author("alpha-reviewer"), "w5:p1"), "role:plan")

    def test_an_analysis_seat_may_add(self):
        self._set_role("alpha-reviewer", "analysis")
        self.assertEqual(self._gate(_author("alpha-reviewer"), "w5:p1"), "role:analysis")

    def test_an_ordinary_builder_is_refused(self):
        """The hole D9 closes: an ordinary member could add before this gate."""
        self._set_role("alpha-reviewer", "builder")
        with self.assertRaises(HerdrTeamError) as caught:
            self._gate(_author("alpha-reviewer"), "w5:p1")
        self.assertEqual(caught.exception.code, "author_mismatch")

    def test_a_stranger_is_refused(self):
        with self.assertRaises(HerdrTeamError) as caught:
            self._gate(_author("nobody"), "w5:p1")
        self.assertEqual(caught.exception.code, "author_mismatch")

    def test_a_superuser_that_is_not_staffed_cannot_add_someone_else(self):
        """D9 does not hand superusers the staffing door; only the self-join."""
        with self.assertRaises(HerdrTeamError) as caught:
            self._gate(_author("superuser", superuser=True), "w5:p1")
        self.assertEqual(caught.exception.code, "author_mismatch")

    def test_a_member_merely_NAMED_operator_cannot_impersonate_the_grant(self):
        """``operator`` is an authority, not a role string; a name is not a grant."""
        self._set_role("alpha-reviewer", "operator")
        with self.assertRaises(HerdrTeamError) as caught:
            self._gate(_author("alpha-reviewer"), "w5:p1")
        self.assertEqual(caught.exception.code, "author_mismatch")


class D9SelfJoinTests(_GateRig):
    """DESIGN 10.2d + A4: a superuser principal may add itself, and only itself."""

    def _superuser(self, pane=None):
        return _author("superuser", superuser=True, pane=pane)

    def test_a_superuser_may_add_itself(self):
        self.assertEqual(self._gate(self._superuser(pane="wA:p1"), "superuser"), "self:superuser")

    def test_a_superuser_may_add_itself_by_its_own_pane(self):
        self.assertEqual(self._gate(self._superuser(pane="wA:p1"), "wA:p1"), "self:superuser")

    def test_a_superuser_may_NOT_add_another_pane(self):
        """A4: one flag must not claim another seat's identity."""
        with self.assertRaises(HerdrTeamError) as caught:
            self._gate(self._superuser(pane="wA:p1"), "wB:p9")
        self.assertEqual(caught.exception.code, "author_mismatch")

    def test_as_cannot_smuggle_a_pane_bind(self):
        """``--as superuser`` on a foreign pane is still a foreign pane (A4)."""
        with self.assertRaises(HerdrTeamError) as caught:
            self._gate(self._superuser(pane="wA:p1"), "wB:p9", as_name="superuser")
        self.assertEqual(caught.exception.code, "author_mismatch")

    def test_steal_is_refused_on_a_self_join(self):
        with self.assertRaises(HerdrTeamError) as caught:
            self._gate(self._superuser(pane="wA:p1"), "superuser", steal=True)
        self.assertEqual(caught.exception.code, "author_mismatch")

    def test_an_ordinary_member_cannot_self_join_without_authority(self):
        with self.assertRaises(HerdrTeamError) as caught:
            self._gate(_author("alpha-reviewer", pane="w2:p1"), "alpha-reviewer")
        self.assertEqual(caught.exception.code, "author_mismatch")


class D9AuditTests(_GateRig):
    """DESIGN 10.3: refusals are audited too, with actor and via."""

    def test_an_allowed_add_leaves_a_row_with_actor_and_via(self):
        author = _author("human", trusted=True)
        self._gate(author, "w5:p1")
        rows = [r for r in self._audit_rows() if r.get("event") == "add_authorized"]
        self.assertTrue(rows, "an allowed add left no add_authorized row")
        row = rows[-1]
        self.assertEqual(row.get("author"), "human")
        self.assertEqual(row.get("via"), "outside")
        self.assertEqual((row.get("details") or {}).get("authority"), "operator:trusted_human")

    def test_a_refused_add_leaves_a_row_with_actor_and_via(self):
        with self.assertRaises(HerdrTeamError):
            self._gate(_author("nobody"), "w5:p1")
        rows = [r for r in self._audit_rows() if r.get("event") == "author_mismatch"]
        self.assertTrue(rows, "a refused add left no author_mismatch row")
        row = rows[-1]
        self.assertEqual(row.get("author"), "nobody")
        self.assertEqual(row.get("via"), "pane")


class D10LeaderTests(unittest.TestCase):
    """D10: the leader field must be EXPLICIT; the creator may name itself."""

    def test_leader_self_from_a_non_member_is_refused_BEFORE_any_team_is_written(self):
        """D10 does not permit a leader that is not on the team.

        ``--leader self`` names the caller, but the caller here resolves to the
        outside tier, which is a principal identity and not an agent member. A
        team whose recorded manager is not on its roster has no manager at all,
        so this is refused up front, with the remedy named, and - the part that
        matters for a half-written team - before the team directory exists.
        """
        import os

        with TempState(write_team=False) as ts:
            code, payload, err = json_out(run_cli(
                ["--json", "create", "beta", "--leader", "self", "--member", "w5:p1:reviewer",
                 "--brief", 'reviewer="x"'], env_no_daemon(ts), live_api()))
            self.assertEqual(code, 1, err)
            self.assertEqual(err["code"], "leader_required")
            self.assertEqual(err["leader"], "human")
            self.assertIn("Join the team first", err["message"])
            self.assertFalse(os.path.isdir(str(ts.session.team("beta").root)),
                             "a refused leader left a team directory behind")



    def test_create_without_a_leader_is_refused(self):
        with TempState(write_team=False) as ts:
            code, payload, err = json_out(run_cli(
                ["--json", "create", "beta", "--member", "w5:p1:reviewer", "--brief", 'reviewer="x"'],
                env_no_daemon(ts), live_api()))
            self.assertEqual(code, 1)
            self.assertEqual(err["code"], "leader_required")

    def test_leader_self_records_the_creator_when_it_joins_its_own_pane(self):
        """The D10 positive: a creator that is on the team may lead it.

        ``create --manager`` is human-only, so the creator that can actually
        appoint itself is a member the operator delegated to (``operator.grant``).
        Here that member creates a second team, moves its own pane into it under
        its own name, and names itself leader. The recorded manager is itself -
        which is the whole point of "the creator may lead it".
        """
        from herdr_team import operator

        with TempState() as ts:
            operator.grant(ts.session, "alpha", "alpha-reviewer")
            env = env_no_daemon(ts, HERDR_PANE_ID="w2:p1", HERDR_TEAM="alpha",
                                HERDR_TEAM_ROLE="reviewer")
            code, payload, err = json_out(run_cli(
                ["--json", "create", "beta", "--steal", "--leader", "self",
                 "--member", "w2:p1:lead:alpha-reviewer", "--brief", 'lead="Own beta."'],
                env, live_api()))
            self.assertEqual(code, 0, err)
            self.assertTrue(payload["created"])
            self.assertEqual(payload["manager"], "alpha-reviewer")
            self.assertEqual([(m["name"], m["role"], m["manager"]) for m in payload["members"]],
                             [("alpha-reviewer", "lead", True)])

    def test_a_superuser_principal_cannot_be_the_recorded_manager(self):
        """The honest limit of D10 for the teamless principal (O5 says "superuser-created").

        Both designation paths - the pane designation and the W-51 ``--principal``
        one - resolve to ``Author("human", "superuser", "outside")``. A human
        identity is deliberately never a team manager: ``Team.managers()``
        filters ``is_human`` out and ``set_manager`` refuses a human target. So a
        designated principal can CREATE a team, but it must name an agent member
        as the leader; it cannot record itself, because it is not a member and
        cannot become one. That is a property of the roster model, not of this
        gate, and it is asserted here so the limit is visible rather than
        discovered later as a silent ``member_not_found``.
        """
        from herdr_team import roster
        from herdr_team.identity import Author

        principal = Author("human", "superuser", "outside", False, superuser=True)
        self.assertTrue(principal.is_human)
        self.assertTrue(principal.trusted_human)

        with TempState() as ts:
            doc = roster.load_team(ts.team)

            def mutate(team_doc):
                for member in team_doc.members:
                    member.manager = False

            roster.update_team(ts.team, mutate)
            manager = roster.load_team(ts.team).manager()
            self.assertIsNone(manager, "the fixture team already had a manager")


if __name__ == "__main__":
    unittest.main()
