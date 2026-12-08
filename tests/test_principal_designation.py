"""W-51: the re-pane-surviving principal designation, and D10 ``--leader self``.

Two behaviours, both from DESIGN_collaborative_work_items section 10 (R4/P1):

* ``--principal <slug>`` -- a designation that follows an agent to a NEW pane.
  The W-16 pane designation dies with its pane, and certification exists to
  survive exactly that (sessions get restarted into new panes constantly).
* ``--leader self`` -- D10 permits a creator to lead the team it forms. What D10
  forbids is the EMPTY leader field, not the self-appointment, so
  ``leader_required`` must still fire when nobody names a leader at all.

The security posture is inherited from W-44 and is pinned here rather than
described: a designation is a lookup key, never an authority token. The caller
must ALSO carry a session id the server attributes to a pane, AND match the
designated principal. A caller that carries the principal variable but fails a
confirmation is refused ``pane_mismatch`` -- loudly, and with an audit row -- not
quietly demoted to "not a member".

Scope note (stated, not claimed away): this port has no OS-user identity
primitive beyond ``getpass.getuser()``, so there is NO "a different OS user is
refused" test here. That negative case could only inject the fact it claims to
verify. The testable negatives are: no principal row, wrong principal name,
missing session attribution.
"""
from __future__ import annotations

import contextlib
import os
import sys
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from support import TempState  # noqa: E402

from herdr_team import identity  # noqa: E402
from herdr_team import leadership  # noqa: E402
from herdr_team.errors import HerdrTeamError  # noqa: E402

SESSION = "ses_0000000000000000000000agent"
OTHER_SESSION = "ses_0000000000000000000000other"

#: The principal this test rig runs as. ``identity._state_root_owner`` is
#: patched to return it, because the real answer is the account running the
#: test runner -- which is the point of the fact, and not something a test
#: should assert about the machine it happens to run on.
PRINCIPAL = "test-principal"
WRONG_PRINCIPAL = "someone-else"


class FakeApi:
    """The two calls the identity layer makes: ``pane.list`` and ``pane.get``."""

    def __init__(self, panes: List[Dict[str, Any]]) -> None:
        self._panes = panes

    def request(self, method: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if method == "pane.list":
            return {"panes": [dict(p) for p in self._panes]}
        if method == "pane.get":
            wanted = (payload or {}).get("pane_id")
            for pane in self._panes:
                if pane.get("pane_id") == wanted:
                    return {"pane": dict(pane)}
            raise HerdrTeamError("pane_not_found", "pane {} not found".format(wanted), 3, {})
        if method == "agent.get":
            wanted = (payload or {}).get("target")
            for pane in self._panes:
                if pane.get("pane_id") == wanted:
                    return {"agent": {"name": pane.get("name"), "pane_id": wanted}}
            return {"agent": None}
        return {}


def _pane(pane_id: str, agent: Optional[str] = None, session: Optional[str] = None,
          name: Optional[str] = None) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "pane_id": pane_id, "agent": agent, "terminal_id": "term_" + pane_id,
        "workspace_id": "wX", "tab_id": "wX:t1",
    }
    if session:
        row["agent_session"] = {"agent": agent, "kind": "id", "source": "herdr:" + str(agent),
                                "value": session}
    if name:
        row["name"] = name
    return row


class PrincipalDesignationTests(unittest.TestCase):
    """``--principal`` resolves without a designated pane, and refuses impostors."""

    PANE = "wX:p1"

    def setUp(self) -> None:
        members = [
            {"name": "agent-one", "role": "lead", "kind": "opencode",
             "terminal_id": "term_wX:p1", "pane_id": "wX:p1", "status": "active"},
        ]
        self.ts = TempState(members=members)
        self.panes = [
            _pane("wX:p1", agent="opencode", session=SESSION, name="agent-one"),
            _pane("wX:p2", agent="opencode", session=OTHER_SESSION, name="agent-two"),
        ]
        self.api = FakeApi(self.panes)
        self.api.inside = None
        from herdr_team import superuser_designations as _des
        self.registry = _des.DesignationRegistry(self.ts.layout.session)

    def tearDown(self) -> None:
        self.ts.cleanup()

    def _designate_principal(self, principal: str = PRINCIPAL, team: str = "") -> None:
        self.registry.designate(principal=principal, team=team, source="test")

    def _env(self, session: Optional[str] = SESSION, principal: Optional[str] = PRINCIPAL) -> Dict[str, str]:
        """An outside-tier caller carrying a harness session id and a principal.

        No ``HERDR_PANE_ID``: the PANE tier is out, so the principal branch of
        the OUTSIDE tier is the only thing that can answer. This is the shape of
        a harness-launched principal whose pane has been replaced.
        """
        return self.ts.env_with(
            HERDR_PANE_ID=None,
            HERDR_WORKSPACE_ID="wX",
            HERDR_TAB_ID="wX:t1",
            OPENCODE_SESSION_ID=session,
            HERDR_TEAM=None, HERDR_TEAM_DIR=None,
            HERDR_TEAM_PRINCIPAL=principal,
            AI_AGENT=None, CLAUDECODE=None, CODEX_SANDBOX=None,
        )

    def _resolve(self, env: Dict[str, str], owner: Optional[str] = PRINCIPAL) -> Any:
        with contextlib.ExitStack() as stack:
            # The designation read must not be skipped under pytest (I9); the
            # process tree is made unavailable so the server-side session
            # attribution is the confirmation that answers.
            stack.enter_context(mock.patch.object(identity, "_in_test_environment", lambda: False))
            stack.enter_context(mock.patch.object(identity, "_identity_process_table", lambda: (None, {})))
            stack.enter_context(mock.patch.object(identity, "hosting_agent_pane", lambda *a, **k: None))
            stack.enter_context(mock.patch.object(identity, "_state_root_owner", lambda: owner))
            return identity.resolve_author(env, self.ts.layout, self.api, require_server=True)

    # ---------------------------------------------------------- the resolution

    def test_a_principal_resolves_with_no_designated_pane(self) -> None:
        """THE feature: authority that does not point at a pane still resolves."""
        self._designate_principal()
        author = self._resolve(self._env())
        self.assertTrue(author.superuser, "a designated principal was not resolved as superuser")
        self.assertEqual(author.origin.get("designation_source"), "principal")
        self.assertEqual(author.origin.get("principal"), PRINCIPAL)

    def test_a_principal_resolves_after_the_pane_is_replaced(self) -> None:
        """Re-paning: the pane that used to carry the seat is gone, authority is not.

        The registry row names no pane at all, and the caller names none. This
        is the case a pane-bound designation cannot express.
        """
        self._designate_principal()
        env = self._env()
        self.assertNotIn("HERDR_PANE_ID", env)
        author = self._resolve(env)
        self.assertTrue(author.superuser)
        # The torn-down pane is not what confirmed it: the server attributed the
        # caller's SESSION to a pane, and that is what the row recorded.
        self.assertEqual(author.origin.get("pane_id"), self.PANE)

    def test_a_principal_is_admitted_by_the_team_gates(self) -> None:
        """What it is FOR: create/add are human-only, and a principal passes."""
        self._designate_principal()
        author = self._resolve(self._env())
        from herdr_team import cmd_roster
        cmd_roster._human_only(self.ts.layout, None, author, "create")
        cmd_roster._human_only(self.ts.layout, None, author, "add")

    def test_a_team_scoped_principal_resolves_for_that_team(self) -> None:
        self._designate_principal(team=self.ts.team_name)
        env = self._env()
        env["HERDR_TEAM"] = self.ts.team_name
        author = self._resolve(env)
        self.assertTrue(author.superuser)

    # ------------------------------------------------------------- the refusals

    def test_no_principal_row_falls_through_to_the_ordinary_gate(self) -> None:
        """An undesignated caller gains nothing: the old gate still answers."""
        env = self._env()
        with self.assertRaises(HerdrTeamError) as caught:
            self._resolve(env)
        self.assertEqual(caught.exception.code, "team_required")

    def test_a_principal_row_for_someone_else_grants_nothing(self) -> None:
        self._designate_principal(principal=WRONG_PRINCIPAL)
        with self.assertRaises(HerdrTeamError) as caught:
            self._resolve(self._env())
        self.assertEqual(caught.exception.code, "team_required")

    def test_a_matching_principal_without_session_attribution_is_refused_loudly(self) -> None:
        """The W-44 lesson: a designation is a lookup key, not a token.

        The caller carries the right principal slug but nothing the server
        attributes to a pane. It must be refused ``pane_mismatch`` -- claiming
        an authority it cannot evidence -- and NOT quietly become "not a
        member", which would hide the attempt.
        """
        self._designate_principal()
        with self.assertRaises(HerdrTeamError) as caught:
            self._resolve(self._env(session=None))
        self.assertEqual(caught.exception.code, "pane_mismatch")

    def test_a_matching_principal_under_a_different_account_is_refused(self) -> None:
        """Same-OS-user confinement, as far as this port can express it."""
        self._designate_principal()
        with self.assertRaises(HerdrTeamError) as caught:
            self._resolve(self._env(), owner=WRONG_PRINCIPAL)
        self.assertEqual(caught.exception.code, "pane_mismatch")

    def test_a_refused_principal_act_leaves_an_audit_row(self) -> None:
        """DESIGN 10.3: once same-OS-user cannot discriminate, attribution survives.

        A refusal that leaves no row is a blind spot in that control. The caller
        here is in NO team, which is when ``identity.audit`` writes nothing to a
        team trail - so this pins the session-level fallback too.
        """
        self._designate_principal()
        with self.assertRaises(HerdrTeamError):
            self._resolve(self._env(session=None))
        import json
        candidates = [
            self.ts.layout.session.root / "superuser_audit.jsonl",
            self.ts.layout.team(self.ts.team_name).audit_jsonl,
        ]
        rows: List[Dict[str, Any]] = []
        for path in candidates:
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as handle:
                    rows.extend(json.loads(line) for line in handle if line.strip())
        self.assertTrue(
            any("principal" in str(r.get("event", "")) + str((r.get("details") or {}).get("action", ""))
                for r in rows),
            "a refused principal act left no audit row anywhere: {}".format([str(p) for p in candidates]),
        )

    def test_a_pane_row_is_not_read_as_a_principal_grant(self) -> None:
        """The two bindings are distinct axes, so a pane row cannot be borrowed.

        A pane row for the caller's OWN session still resolves - that is the W-16
        pane designation working, and it is correct. What must not happen is a
        pane row being read as a PRINCIPAL grant: the resolved author must not
        claim a principal origin it was never given.
        """
        self.registry.designate(pane_id=self.PANE, session_id=SESSION, source="test")
        author = self._resolve(self._env())
        self.assertEqual(author.origin.get("designation_source"), "designation",
                         "a pane row was reported as a principal designation")
        self.assertNotIn("principal", author.origin,
                         "a pane row leaked a principal binding it never had")

    def test_a_pane_row_for_a_different_session_grants_nothing_to_a_principal(self) -> None:
        """The negative case, isolated: the row is not this caller's on either axis."""
        self.registry.designate(pane_id="wX:p2", session_id=OTHER_SESSION, source="test")
        with self.assertRaises(HerdrTeamError) as caught:
            self._resolve(self._env())
        self.assertEqual(caught.exception.code, "team_required")


class LeaderSelfTests(unittest.TestCase):
    """D10: ``--leader self`` names the creator; the EMPTY field is what is refused."""

    CANDIDATES = [("alice", "builder"), ("bob", "lead")]
    ROWS = [{"name": "alice", "role": "builder"}, {"name": "bob", "role": "lead"}]

    def test_an_empty_leader_is_still_refused(self) -> None:
        """D10 forbids the empty field, not the self-appointment."""
        with self.assertRaises(HerdrTeamError) as caught:
            leadership.resolve(None, self.CANDIDATES, required=True)
        self.assertEqual(caught.exception.code, "leader_required")

    def test_leader_self_resolves_the_creator(self) -> None:
        self.assertEqual(
            leadership.resolve("self", self.CANDIDATES, required=True, self_name="alice",
                               candidate_rows=self.ROWS),
            "alice",
        )

    def test_leader_self_for_a_creator_outside_the_roster_is_recorded_by_name(self) -> None:
        """A designated outside principal is not yet a member; D10 still permits it."""
        self.assertEqual(
            leadership.resolve("self", self.CANDIDATES, required=True, self_name="outsider",
                               candidate_rows=self.ROWS),
            "outsider",
        )

    def test_leader_self_without_a_creator_identity_is_refused(self) -> None:
        with self.assertRaises(HerdrTeamError) as caught:
            leadership.resolve("self", self.CANDIDATES, required=True, self_name=None)
        self.assertEqual(caught.exception.code, "leader_required")

    def test_an_exact_name_still_wins_over_self(self) -> None:
        self.assertEqual(
            leadership.resolve("alice", self.CANDIDATES, required=True, self_name="bob"),
            "alice",
        )


if __name__ == "__main__":
    unittest.main()
