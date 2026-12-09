"""W-57 wire-level tests: pin the behaviour that actually changed.

Why this file exists
--------------------
`TestWireLevelExplicitTeam` in test_principal_membership_split.py contains the
test W-57's brief asked for, but it cannot fail for the reason it claims. It
builds `env = {HERDR_PANE_ID: ..., HERDR_TEAM: "beta"}` and asserts
`author.origin["role"] == "worker"`. Measured against the real pre-W-57
identity.py, that assertion is satisfied by adding two *reporting* lines
(`origin["role"]`, `origin["manager"]`) to the old code with the explicit-team
branch still absent. It pins the presence of a field, not the fix.

Two further facts, both measured (scripts in _output/, nothing on disk touched):

  * The explicit-team branch is behaviourally inert. Pre-W-57 already ran
    `find_member(layout, terminal_id, env_team)`, and `_teams_to_search` returns
    `[team]` when a team is given, so both spellings search exactly the target
    roster and reach the same member. Explicit --team beta returned
    ('beta-worker', 'beta') before W-57 and after it.
  * The change that IS load-bearing is the no-team-hint path: pre-W-57 silently
    picked the first roster (`alpha-manager`), W-57 raises `principal_ambiguous`.

So the behaviour worth pinning is the ambiguity refusal, and the only place it
was tested is `resolve_membership_auto` called directly - a predicate test, not
a wire test. These tests drive `identity.resolve_author`, the production entry
point, so a guard that is unreachable or indistinguishable cannot pass them.

The authority rule these encode: a principal with different roles in different
teams must not be silently granted one of them. That is a privilege decision,
not a reporting preference.
"""

import tempfile
import unittest
from pathlib import Path

from herdr_team import identity as _identity
from herdr_team.errors import HerdrTeamError

# Imported as a MODULE, never as `from ... import TestWireLevelExplicitTeam`:
# bringing the class itself into this namespace makes pytest collect its tests
# here as well, inflating the count with tests that belong to the other file.
from tests import test_principal_membership_split as _split

TestWireLevelExplicitTeam = _split.TestWireLevelExplicitTeam
_make_two_team_state = _split._make_two_team_state
_write_team = _split._write_team

# Hide the imported parent from pytest's collector in this module.
del TestWireLevelExplicitTeam, _make_two_team_state, _write_team


def _member(name, role, kind="claude", terminal_id="term-123", manager=False):
    """One roster row for the shared principal."""
    row = {
        "name": name,
        "role": role,
        "kind": kind,
        "terminal_id": terminal_id,
        "principal_id": "principal-123",
        "status": "active",
        "generation": 1,
        "delivery": "nudge",
        "joined_at": "2026-01-01T00:00:00Z",
    }
    if manager:
        row["manager"] = True
    return row


class _WireCase(_split.TestWireLevelExplicitTeam):
    """Reuse the real pane/API scaffolding, not a hand-rolled fake.

    Subclassing rather than copying keeps this honest: the same `pane.get`
    handler and FakeApi shape as the existing wire tests, so a change to the
    scaffolding cannot make these diverge silently.

    Inheritance here is for setUp/pane_info/_make_wire_state/_write_wire_team
    ONLY. The parent's test methods are cleared below, because inheriting them
    would silently re-run them once per subclass in this module - a test count
    that multiplies without testing anything new is exactly the kind of green
    that hides a real gap.
    """

    def _two_teams(self, tmp_path, members_a, members_b):
        ts, team_a, team_b = self._make_wire_state(tmp_path)
        self._write_wire_team(ts, team_a, members_a)
        self._write_wire_team(ts, team_b, members_b)
        self.panes = {
            "wX:p1": self.pane_info("wX:p1", "term-123", "claude", focused=True),
        }
        return ts, team_a, team_b


# Drop the parent's test methods: this base class supplies scaffolding only.
for _inherited in ("test_explicit_team_picks_target_team_role_not_first_match",
                   "test_explicit_team_guest_rejected"):
    setattr(_WireCase, _inherited, None)
del _inherited


class AmbiguityIsRefusedOnTheWire(_WireCase):
    """A principal holding different authority in two teams must not get either.

    This is the W-57 behaviour change. Pre-W-57 these returned a verified author
    carrying whichever roster came first, i.e. the process silently acquired
    authority in a team it had not been told to act in.
    """

    def test_divergent_roles_without_a_team_hint_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            ts, _a, _b = self._two_teams(
                Path(tmp),
                [_member("alpha-manager", "manager", manager=True)],
                [_member("beta-worker", "worker")],
            )
            env = {"HERDR_PANE_ID": "wX:p1"}  # no --team, no HERDR_TEAM

            with self.assertRaises(HerdrTeamError) as ctx:
                _identity.resolve_author(env, ts.layout, self.api)

            self.assertEqual(ctx.exception.code, "principal_ambiguous")
            ts.cleanup()

    def test_divergent_kinds_without_a_team_hint_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            ts, _a, _b = self._two_teams(
                Path(tmp),
                [_member("alpha-worker", "worker", kind="claude")],
                [_member("beta-worker", "worker", kind="codex")],
            )
            env = {"HERDR_PANE_ID": "wX:p1"}

            with self.assertRaises(HerdrTeamError) as ctx:
                _identity.resolve_author(env, ts.layout, self.api)

            self.assertEqual(ctx.exception.code, "principal_ambiguous")
            ts.cleanup()

    def test_the_refusal_names_the_memberships_it_could_not_choose_between(self):
        """An operator has to be able to fix this, so the error must say how.

        A bare `principal_ambiguous` tells nobody which teams to look at.
        """
        with tempfile.TemporaryDirectory() as tmp:
            ts, team_a, team_b = self._two_teams(
                Path(tmp),
                [_member("alpha-manager", "manager", manager=True)],
                [_member("beta-worker", "worker")],
            )
            env = {"HERDR_PANE_ID": "wX:p1"}

            with self.assertRaises(HerdrTeamError) as ctx:
                _identity.resolve_author(env, ts.layout, self.api)

            blob = "{} {}".format(ctx.exception.message, ctx.exception.details)
            self.assertIn(team_a, blob)
            self.assertIn(team_b, blob)
            ts.cleanup()


class SameAuthorityAcrossTeamsIsNotAmbiguity(_WireCase):
    """The other direction: the guard must not fire on a harmless overlap.

    A member with the same role and kind in two teams has no conflicting grant,
    so refusing would be a regression that locks out a legitimate agent. Without
    this test the ambiguity guard could be widened to "any two memberships" and
    every test above would still pass.
    """

    def test_identical_roles_and_kinds_resolve_normally(self):
        with tempfile.TemporaryDirectory() as tmp:
            ts, team_a, team_b = self._two_teams(
                Path(tmp),
                [_member("alpha-worker", "worker")],
                [_member("beta-worker", "worker")],
            )
            env = {"HERDR_PANE_ID": "wX:p1"}

            author = _identity.resolve_author(env, ts.layout, self.api)

            self.assertTrue(author.verified)
            self.assertIn(author.team, (team_a, team_b))
            self.assertEqual(author.origin.get("role"), "worker")
            ts.cleanup()


class ExplicitTeamSelectsTheTargetRoster(_WireCase):
    """Explicit --team resolves in the named team, and a guest is refused.

    NOTE for reviewers: the positive case below does not distinguish W-57 from
    pre-W-57 code, because `_teams_to_search` already narrowed the search to the
    named team. It is kept because it states the contract, and because it must
    not regress - but it is NOT the evidence that the branch works. The evidence
    for the branch's only real effect is `AmbiguityIsRefusedOnTheWire`.
    """

    def test_explicit_team_resolves_in_that_team(self):
        with tempfile.TemporaryDirectory() as tmp:
            ts, _a, team_b = self._two_teams(
                Path(tmp),
                [_member("alpha-manager", "manager", manager=True)],
                [_member("beta-worker", "worker")],
            )
            env = {"HERDR_PANE_ID": "wX:p1", "HERDR_TEAM": team_b}

            author = _identity.resolve_author(env, ts.layout, self.api)

            self.assertEqual(author.team, team_b)
            self.assertEqual(author.name, "beta-worker")
            self.assertEqual(author.origin.get("role"), "worker")
            ts.cleanup()

    def test_a_guest_of_the_named_team_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            ts, _a, team_b = self._two_teams(
                Path(tmp),
                [_member("alpha-worker", "worker")],
                [_member("beta-worker", "worker", terminal_id="term-456")],
            )
            env = {"HERDR_PANE_ID": "wX:p1", "HERDR_TEAM": team_b}

            with self.assertRaises(HerdrTeamError) as ctx:
                _identity.resolve_author(env, ts.layout, self.api)

            self.assertEqual(ctx.exception.code, "not_a_member")
            ts.cleanup()


if __name__ == "__main__":
    unittest.main()
