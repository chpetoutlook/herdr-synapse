"""W-57: principal/membership split + cross-team guests.

Tests for:
- principal_id: stable identity across teams
- membership-scoped authority: authority resolves per (principal, team) membership
- ambiguity errors: if a principal exists in two teams with different roles/kinds, error
- guests never settle: cross-team guests don't get authority in the host team
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from herdr_team import roster as _roster
from herdr_team import identity as _identity
from herdr_team import paths
from herdr_team import store
from herdr_team.errors import HerdrTeamError, EXIT_REFUSED
from tests.support import TempState


def _make_two_team_state(tmp: Path, team_a_name: str = "alpha", team_b_name: str = "beta") -> tuple:
    """Create a TempState with two teams sharing the same session."""
    # Create first team using TempState
    ts = TempState(team=team_a_name, slug="test", members=[], write_team=False)
    # Manually create second team in the same session
    team_b = ts.session.team(team_b_name)
    paths.ensure_team_dirs(team_b)
    return ts, team_a_name, team_b_name


def _write_team(ts: TempState, team_name: str, members: list) -> paths.TeamPaths:
    team = ts.session.team(team_name)
    paths.ensure_team_dirs(team)
    doc = {
        "schema": 1,
        "team": team_name,
        "created_at": "2026-01-01T00:00:00Z",
        "socket": os.fspath(ts.socket_path),
        "state_dir": os.fspath(ts.state_root),
        "naming": "prefixed",
        "revision": 1,
        "charter": {"seq": 1, "text": "test", "refs": [], "updated_at": "2026-01-01T00:00:00Z", "updated_by": "human"},
        "members": members,
    }
    store.write_json(team.team_json, doc)
    return team


class TestPrincipalIdField(unittest.TestCase):
    """Test that Member has a principal_id field."""

    def test_member_has_principal_id(self):
        """Member should have a principal_id field."""
        member = _roster.Member(
            name="alpha-worker",
            role="worker",
            kind="claude",
            terminal_id="term-123",
            principal_id="principal-123"
        )
        self.assertEqual(member.principal_id, "principal-123")

    def test_member_principal_id_defaults_to_terminal_id(self):
        """When not provided, principal_id should default to terminal_id."""
        member = _roster.Member(
            name="alpha-worker",
            role="worker",
            kind="claude",
            terminal_id="term-123"
        )
        self.assertEqual(member.principal_id, "term-123")

    def test_member_to_json_includes_principal_id(self):
        """to_json should include principal_id."""
        member = _roster.Member(
            name="alpha-worker",
            role="worker",
            kind="claude",
            terminal_id="term-123",
            principal_id="principal-123"
        )
        data = member.to_json()
        self.assertEqual(data.get("principal_id"), "principal-123")

    def test_member_from_json_reads_principal_id(self):
        """from_json should read principal_id."""
        data = {
            "name": "alpha-worker",
            "role": "worker",
            "kind": "claude",
            "terminal_id": "term-123",
            "principal_id": "principal-123",
            "status": "active",
            "delivery": "nudge",
            "generation": 1,
        }
        member = _roster.Member.from_json(data)
        self.assertEqual(member.principal_id, "principal-123")


class TestFindMemberships(unittest.TestCase):
    """Test finding all memberships for a principal across teams."""

    def test_find_memberships_returns_all_teams(self):
        """find_memberships should return all (team, member) pairs for a principal."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ts, team_a, team_b = _make_two_team_state(tmp_path)

            # Same terminal_id in two teams
            members_a = [{
                "name": "alpha-worker",
                "role": "worker",
                "kind": "claude",
                "terminal_id": "term-123",
                "principal_id": "principal-123",
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            members_b = [{
                "name": "beta-worker",
                "role": "worker",
                "kind": "claude",
                "terminal_id": "term-123",
                "principal_id": "principal-123",
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            _write_team(ts, team_a, members_a)
            _write_team(ts, team_b, members_b)

            layout = ts.layout
            memberships = _identity.find_memberships(layout, "term-123")

            self.assertEqual(len(memberships), 2)
            team_names = {m[0] for m in memberships}
            self.assertEqual(team_names, {team_a, team_b})

        ts.cleanup()


class TestAmbiguityDetection(unittest.TestCase):
    """Test that ambiguity across teams is detected and errors."""

    def test_ambiguous_roles_raises_error(self):
        """If a principal has different roles in different teams, raise ambiguity error."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ts, team_a, team_b = _make_two_team_state(tmp_path)

            # Same principal, different roles
            members_a = [{
                "name": "alpha-manager",
                "role": "manager",
                "kind": "claude",
                "terminal_id": "term-123",
                "principal_id": "principal-123",
                "manager": True,
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            members_b = [{
                "name": "beta-worker",
                "role": "worker",
                "kind": "claude",
                "terminal_id": "term-123",
                "principal_id": "principal-123",
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            _write_team(ts, team_a, members_a)
            _write_team(ts, team_b, members_b)

            layout = ts.layout
            # Ambiguity is detected when NO team is explicitly specified (resolve_membership_auto)
            with self.assertRaises(HerdrTeamError) as ctx:
                _identity.resolve_membership_auto(layout, "term-123")
            self.assertEqual(ctx.exception.code, "principal_ambiguous")

        ts.cleanup()

    def test_ambiguous_kinds_raises_error(self):
        """If a principal has different kinds in different teams, raise ambiguity error."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ts, team_a, team_b = _make_two_team_state(tmp_path)

            members_a = [{
                "name": "alpha-worker",
                "role": "worker",
                "kind": "claude",
                "terminal_id": "term-123",
                "principal_id": "principal-123",
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            members_b = [{
                "name": "beta-worker",
                "role": "worker",
                "kind": "codex",
                "terminal_id": "term-123",
                "principal_id": "principal-123",
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            _write_team(ts, team_a, members_a)
            _write_team(ts, team_b, members_b)

            layout = ts.layout
            with self.assertRaises(HerdrTeamError) as ctx:
                _identity.resolve_membership_auto(layout, "term-123")
            self.assertEqual(ctx.exception.code, "principal_ambiguous")

        ts.cleanup()


class TestMembershipScopedAuthority(unittest.TestCase):
    """Test that authority is scoped to (principal, team) membership."""

    def test_manager_in_team_a_not_manager_in_team_b(self):
        """A manager in team A should not have manager authority in team B."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ts, team_a, team_b = _make_two_team_state(tmp_path)

            members_a = [{
                "name": "alpha-manager",
                "role": "manager",
                "kind": "claude",
                "terminal_id": "term-123",
                "principal_id": "principal-123",
                "manager": True,
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            members_b = [{
                "name": "beta-worker",
                "role": "worker",
                "kind": "claude",
                "terminal_id": "term-123",
                "principal_id": "principal-123",
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            _write_team(ts, team_a, members_a)
            _write_team(ts, team_b, members_b)

            layout = ts.layout
            # Resolve membership for team B
            team_name, member = _identity.resolve_membership(layout, "term-123", team=team_b)
            self.assertEqual(team_name, team_b)
            self.assertEqual(member.name, "beta-worker")
            self.assertFalse(member.manager)

        ts.cleanup()

    def test_authority_check_uses_target_team_roster(self):
        """Authority checks should use the target team's roster, not cross-team name matching."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ts, team_a, team_b = _make_two_team_state(tmp_path)

            members_a = [{
                "name": "shared-name",
                "role": "manager",
                "kind": "claude",
                "terminal_id": "term-123",
                "principal_id": "principal-123",
                "manager": True,
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            members_b = [{
                "name": "shared-name",
                "role": "worker",
                "kind": "claude",
                "terminal_id": "term-123",
                "principal_id": "principal-123",
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            _write_team(ts, team_a, members_a)
            _write_team(ts, team_b, members_b)

            layout = ts.layout
            # When acting in team beta, should get beta's membership (worker, not manager)
            team_name, member = _identity.resolve_membership(layout, "term-123", team=team_b)
            self.assertEqual(team_name, team_b)
            self.assertEqual(member.role, "worker")
            self.assertFalse(member.manager)

        ts.cleanup()


class TestGuestsNeverSettle(unittest.TestCase):
    """Test that cross-team guests never get settle authority."""

    def test_guest_cannot_settle_work_in_host_team(self):
        """A guest (member of linked team) cannot settle work in the host team."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ts, team_a, team_b = _make_two_team_state(tmp_path)

            # Principal is member of team A only (guest in team B)
            members_a = [{
                "name": "alpha-worker",
                "role": "worker",
                "kind": "claude",
                "terminal_id": "term-123",
                "principal_id": "principal-123",
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            # Team B has no member with this terminal_id
            members_b = [{
                "name": "beta-worker",
                "role": "worker",
                "kind": "claude",
                "terminal_id": "term-456",
                "principal_id": "principal-456",
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            _write_team(ts, team_a, members_a)
            _write_team(ts, team_b, members_b)

            layout = ts.layout
            # Principal tries to act in team B (where they are not a member)
            with self.assertRaises(HerdrTeamError) as ctx:
                _identity.resolve_membership(layout, "term-123", team=team_b)
            self.assertEqual(ctx.exception.code, "not_a_member")

        ts.cleanup()

    def test_guest_cannot_manage_in_host_team(self):
        """A guest cannot manage work in the host team."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ts, team_a, team_b = _make_two_team_state(tmp_path)

            # Principal is manager in team A, but not a member of team B
            members_a = [{
                "name": "alpha-manager",
                "role": "manager",
                "kind": "claude",
                "terminal_id": "term-123",
                "principal_id": "principal-123",
                "manager": True,
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            members_b = [{
                "name": "beta-worker",
                "role": "worker",
                "kind": "claude",
                "terminal_id": "term-456",
                "principal_id": "principal-456",
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            _write_team(ts, team_a, members_a)
            _write_team(ts, team_b, members_b)

            layout = ts.layout
            # Principal tries to act in team B - should be rejected as guest
            with self.assertRaises(HerdrTeamError) as ctx:
                _identity.resolve_membership(layout, "term-123", team=team_b)
            self.assertEqual(ctx.exception.code, "not_a_member")

        ts.cleanup()


class TestWireLevelExplicitTeam(unittest.TestCase):
    """Wire-level tests that drive resolve_author with explicit --team flag.

    What these prove, precisely: that explicit --team delivers the NAMED
    team's role and refuses a guest of that team, through the real production
    entry point rather than a helper.

    What they do NOT prove: that the W-57 explicit-team branch is what
    achieves it. Measured -- collapsing that branch into the pre-W-57
    ``find_member(layout, terminal_id, env_team)`` call leaves these tests
    green, because ``_teams_to_search`` already narrowed the search to the
    named team. They are a regression guard on behaviour that predates W-57,
    not evidence for the split. The evidence for the split is the no-team-hint
    ambiguity refusal in ``test_principal_membership_wire.py``, which fails
    when its guard is removed.
    """

    def setUp(self):
        from tests.support import FakeApi, FakeError
        import os

        # Create pane info factory
        def pane_info(pane_id: str, terminal_id: str, agent: str, focused: bool = False, ws: str = "ws1", extra: dict = None):
            pane = {
                "type": "pane_info",
                "pane": {
                    "pane_id": pane_id, "terminal_id": terminal_id, "workspace_id": ws, "tab_id": ws + ":t1",
                    "focused": focused, "agent": agent, "agent_status": "idle" if agent else "unknown", "revision": 1,
                    "label": None, "cwd": "/tmp/work", "tokens": {}, "state_labels": {},
                }
            }
            if extra:
                pane["pane"].update(extra)
            return pane

        self.pane_info = pane_info

        # Build API with pane.get handler
        self.api = FakeApi()

        def pane_get(params: Dict[str, Any]) -> Dict[str, Any]:
            pane_id = params.get("pane_id")
            if pane_id in self.panes:
                return self.panes[pane_id]
            raise FakeError("pane_not_found", "pane {} not found".format(pane_id))

        self.api.set_response("pane.get", pane_get)

    def _make_wire_state(self, tmp: Path, team_a_name: str = "alpha", team_b_name: str = "beta"):
        """Create a TempState with two teams sharing the same session."""
        ts = TempState(team=team_a_name, slug="test", members=[], write_team=False)
        team_b = ts.session.team(team_b_name)
        paths.ensure_team_dirs(team_b)
        return ts, team_a_name, team_b_name

    def _write_wire_team(self, ts: TempState, team_name: str, members: list) -> paths.TeamPaths:
        team = ts.session.team(team_name)
        paths.ensure_team_dirs(team)
        doc = {
            "schema": 1,
            "team": team_name,
            "created_at": "2026-01-01T00:00:00Z",
            "socket": os.fspath(ts.socket_path),
            "state_dir": os.fspath(ts.state_root),
            "naming": "prefixed",
            "revision": 1,
            "charter": {"seq": 1, "text": "test", "refs": [], "updated_at": "2026-01-01T00:00:00Z", "updated_by": "human"},
            "members": members,
        }
        store.write_json(team.team_json, doc)
        return team

    def test_explicit_team_picks_target_team_role_not_first_match(self):
        """With explicit --team, authority comes from target team's roster.

        Principal is manager in team A, worker in team B. When acting in team B
        with explicit --team beta, author must carry beta's role (worker) and
        manager=False, NOT alpha's manager role.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ts, team_a, team_b = self._make_wire_state(tmp_path)

            # Same terminal_id in both teams, different roles
            members_a = [{
                "name": "alpha-manager",
                "role": "manager",
                "kind": "claude",
                "terminal_id": "term-123",
                "principal_id": "principal-123",
                "manager": True,
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            members_b = [{
                "name": "beta-worker",
                "role": "worker",
                "kind": "claude",
                "terminal_id": "term-123",
                "principal_id": "principal-123",
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            self._write_wire_team(ts, team_a, members_a)
            self._write_wire_team(ts, team_b, members_b)

            # Set up pane for the principal
            self.panes = {
                "wX:p1": self.pane_info("wX:p1", "term-123", "claude", focused=True),
            }

            env = {
                "HERDR_PANE_ID": "wX:p1",
                "HERDR_TEAM": team_b,  # Explicit --team beta
            }

            from herdr_team import identity
            author = identity.resolve_author(env, ts.layout, self.api)

            # Must resolve to team B's membership (worker, not manager)
            self.assertEqual(author.team, team_b)
            self.assertEqual(author.name, "beta-worker")
            self.assertEqual(author.kind, "claude")
            # Author carries the role from target team's roster (worker, not manager)
            # The manager flag is on the Member, not Author; verify via role
            self.assertEqual(author.origin.get("role"), "worker")
            self.assertTrue(author.verified)

        ts.cleanup()

    def test_explicit_team_guest_rejected(self):
        """A principal not in target team is rejected with not_a_member."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ts, team_a, team_b = self._make_wire_state(tmp_path)

            # Principal only in team A
            members_a = [{
                "name": "alpha-worker",
                "role": "worker",
                "kind": "claude",
                "terminal_id": "term-123",
                "principal_id": "principal-123",
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            # Team B has a different member
            members_b = [{
                "name": "beta-worker",
                "role": "worker",
                "kind": "claude",
                "terminal_id": "term-456",
                "principal_id": "principal-456",
                "status": "active",
                "generation": 1,
                "delivery": "nudge",
                "joined_at": "2026-01-01T00:00:00Z",
            }]
            self._write_wire_team(ts, team_a, members_a)
            self._write_wire_team(ts, team_b, members_b)

            self.panes = {
                "wX:p1": self.pane_info("wX:p1", "term-123", "claude", focused=True),
            }

            env = {
                "HERDR_PANE_ID": "wX:p1",
                "HERDR_TEAM": team_b,  # Explicit --team beta (principal not a member)
            }

            from herdr_team import identity
            from herdr_team.errors import HerdrTeamError, EXIT_UNREACHABLE

            with self.assertRaises(HerdrTeamError) as ctx:
                identity.resolve_author(env, ts.layout, self.api)
            self.assertEqual(ctx.exception.code, "not_a_member")
            self.assertEqual(ctx.exception.exit_code, EXIT_UNREACHABLE)

        ts.cleanup()


if __name__ == "__main__":
    import unittest
    unittest.main()
