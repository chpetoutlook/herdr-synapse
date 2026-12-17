"""The Windows identity authority boundary, driven through the product's own
resolver.

Upstream's guard is the process tree: an agent's shell command is a
descendant of that agent's own pane, and the tree cannot be unset, so it is
what decides who a command is. On Windows there is no ``ps``, so
``identity.ps_table()`` is None and every check that needs the tree is
inert - which let a member that dropped one environment variable become the
operator to every human-only gate.

This suite pins the WINDOWS behaviour:

  * the three holes are CLOSED - a stripped pane variable, a popup
    entrypoint, and a forged pane id all resolve to the member, never to a
    trusted human;
  * the two paths that must not change are UNCHANGED - a human in a plain
    shell pane is still a human, and the operator outside Herdr is still
    the operator;
  * the unix behaviour is UNTOUCHED - the Windows branch is gated, and the
    same suite runs on WSL2 against the same ported product.

The rig is a fake API and a fake pane list, so the cases are decided by the
product's own code and not by whatever is running on the machine.
"""
from __future__ import annotations

import os
import sys
import unittest
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from support import TempState  # noqa: E402

from herdr_team import identity  # noqa: E402
from herdr_team.errors import HerdrTeamError  # noqa: E402

IS_WINDOWS = os.name == "nt"

#: The session id the rig's agent pane carries. It is the harness's own
#: fact: the harness puts it in the environment of every command it runs,
#: and Herdr reports the same value per pane as ``agent_session.value``.
SESSION = "ses_0000000000000000000000agent"
OTHER_SESSION = "ses_0000000000000000000000other"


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
        if method == "pane.process_info":
            # A pane's foreground process is the process that runs in THAT
            # pane, so the process tree places the caller in a pane only if
            # it is that pane's. ``self_inside`` says which pane the calling
            # process is in; None means "not in any agent pane", which is
            # the operator's case.
            wanted = (payload or {}).get("pane_id")
            for pane in self._panes:
                if pane.get("pane_id") != wanted:
                    continue
                if wanted != self.inside or not pane.get("agent"):
                    return {"process_info": {"pane_id": wanted, "foreground_processes": [],
                                             "shell_pid": None,
                                             "foreground_process_group_id": None}}
                return {"process_info": {
                    "pane_id": wanted,
                    "foreground_processes": [{"pid": os.getpid(), "name": "python.exe"}],
                    "shell_pid": os.getpid(),
                    "foreground_process_group_id": os.getpid(),
                }}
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


class IdentityAuthorityTests(unittest.TestCase):
    """The authority boundary, on this platform."""

    def setUp(self) -> None:
        # The rig's agents are ROSTER members, so the pane tier resolves
        # them to a member (which is the case every hole abuses).
        members = [
            {"name": "agent-one", "role": "lead", "kind": "opencode",
             "terminal_id": "term_wX:p1", "pane_id": "wX:p1", "status": "active"},
            {"name": "agent-two", "role": "implementer", "kind": "opencode",
             "terminal_id": "term_wX:p2", "pane_id": "wX:p2", "status": "active"},
        ]
        self.ts = TempState(members=members)
        self.panes = [
            _pane("wX:p1", agent="opencode", session=SESSION, name="agent-one"),
            _pane("wX:p2", agent="opencode", session=OTHER_SESSION, name="agent-two"),
            _pane("wX:p3", agent=None),
        ]
        self.api = FakeApi(self.panes)
        # Every test starts with the calling process in NO agent pane; the
        # agent cases say otherwise through ``_agent_env``.  It is reset here
        # because it is state, and a leaked pane would place the operator
        # inside an agent pane in the next test.
        self.api.inside = None
        # The team the rig resolves against: the outside tier needs a team
        # hint on this platform, exactly as the real CLI needs --team.
        self.team = self.ts.team_name

    def tearDown(self) -> None:
        self.ts.cleanup()

    def _agent_env(self, pane_id: str = "wX:p1", session: Optional[str] = SESSION) -> Dict[str, str]:
        # The calling process runs IN this agent pane, so the process tree
        # places it there - the situation the guard exists for.
        self.api.inside = pane_id
        return self.ts.env_with(
            HERDR_PANE_ID=pane_id,
            HERDR_WORKSPACE_ID="wX",
            HERDR_TAB_ID="wX:t1",
            HERDR_TEAM=self.team,
            OPENCODE_SESSION_ID=session,
        )

    def _resolve(self, env: Dict[str, str]):
        return identity.resolve_author(env, self.ts.layout, self.api, team=self.team, require_server=True)

    def test_a_lead_is_a_superuser_by_default(self) -> None:
        """Operator decision 2026-12-11: managers and leads carry superuser authority."""
        author = self._resolve(self._agent_env())
        self.assertTrue(author.superuser, "the team's lead did not resolve as superuser")
        self.assertEqual(author.origin.get("designation_source"), "manager_default")
        self.assertEqual(author.name, "agent-one", "the member identity is kept")

    def test_a_plain_member_is_not_a_superuser(self) -> None:
        author = self._resolve(self._agent_env(pane_id="wX:p2", session=OTHER_SESSION))
        self.assertFalse(author.superuser)
        self.assertNotEqual(author.origin.get("designation_source"), "manager_default")

    # ---------------------------------------------------------------- the holes

    @unittest.skipUnless(IS_WINDOWS, "the session-id branch is the Windows one")
    def test_stripped_pane_id_is_not_a_trusted_human(self) -> None:
        """A member that drops its pane variable does not become the operator.

        On unix the process tree reroutes such a process back to its member.
        On Windows the tree cannot be asked, so the harness session id
        decides - and the answer is the member, never a trusted human.
        """
        env = self._agent_env()
        for key in ("HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID"):
            env.pop(key, None)
        author = self._resolve(env)
        self.assertFalse(author.trusted_human,
                         "a member that stripped its pane variable was trusted as a human")
        self.assertEqual(author.name, "agent-one")

    @unittest.skipUnless(IS_WINDOWS, "the session-id branch is the Windows one")
    def test_popup_entrypoint_inside_an_agent_pane_is_not_a_trusted_human(self) -> None:
        """A popup entrypoint set from an agent's shell is the agent's, not the
        operator's."""
        env = self._agent_env()
        env["HERDR_PLUGIN_ENTRYPOINT_ID"] = "compose-windows"
        author = self._resolve(env)
        self.assertFalse(author.trusted_human,
                         "a popup entrypoint set in an agent pane was trusted as a human")
        self.assertEqual(author.name, "agent-one")

    @unittest.skipUnless(IS_WINDOWS, "the session-id branch is the Windows one")
    def test_forged_pane_id_is_refused(self) -> None:
        """Claiming another agent's pane is refused, as upstream refuses it.

        Upstream raises ``pane_mismatch`` when the process tree shows the
        process does not run in the claimed pane. On Windows the tree
        cannot be asked, so the session id answers: the claimed pane is not
        among the panes the session names.
        """
        env = self._agent_env(pane_id="wX:p2")
        with self.assertRaises(HerdrTeamError) as caught:
            self._resolve(env)
        self.assertEqual(caught.exception.code, "pane_mismatch")

    @unittest.skipUnless(IS_WINDOWS, "the harness-marker branch is the Windows one")
    def test_unattributable_agent_is_refused(self) -> None:
        """An agent that cannot be placed is refused, not trusted as a human.

        The third case: a HARNESS MARKER in the environment, but no session
        id and no pane id, so the process cannot be attributed to a pane or
        a member. It is an agent we cannot place, and it is refused the way
        upstream refuses an agent that is not on any roster.
        """
        # A process in NO pane at all, carrying a harness marker: the tree
        # cannot place it, so it is an agent we cannot attribute, and it is
        # refused rather than trusted.
        self.api.inside = None
        env = self.ts.env_with(HERDR_TEAM=self.team)
        for key in ("HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "OPENCODE_SESSION_ID"):
            env.pop(key, None)
        env["AI_AGENT"] = "opencode"
        with self.assertRaises(HerdrTeamError) as caught:
            self._resolve(env)
        self.assertEqual(caught.exception.code, "not_a_member")

    # ------------------------------------------- the measured tree sweep (W-1)

    @staticmethod
    def _tree(me: int, *ancestors) -> Any:
        """A synthetic Windows process table: ``pid -> parent`` plus exe names.

        ``ancestors`` are ``("opencode.exe", "powershell.exe", ...)`` ordered
        IMMEDIATE PARENT FIRST, so the callee's ancestry walks exactly this
        chain. The sweep reads names through ``platform_compat.process_table``,
        which the tests replace with this rig (the LIVE table would see the
        test host's own harness ancestry - the sweep is skipped under pytest
        for exactly that reason).
        """
        from unittest import mock

        from herdr_team import platform_compat as _compat

        table: Dict[int, int] = {}
        names: Dict[int, str] = {me: "python.exe"}
        current = me
        for index, exe in enumerate(ancestors):
            parent = 900000 + index * 7  # unique per ancestor: equal exe names must stay distinct pids
            table[current] = parent
            names[parent] = exe
            current = parent
        table[current] = 1  # the system's own parent, where every chain ends
        names[1] = "system"

        return (mock.patch.object(_compat, "process_table", lambda: (table, names)),
                mock.patch.object(identity, "_in_test_environment", lambda: False))

    @unittest.skipUnless(IS_WINDOWS, "the tree sweep is the Windows one")
    def test_the_case_g_tree_shape_is_refused(self) -> None:
        """The measured Case-G shape - a harness descendant of any depth - refuses.

        Measured on the live server (2026-10-23, W-1): a command the harness
        runs inside an agent pane is a descendant of the harness service,
        ``[..., shell, opencode.exe]``, and with every variable stripped it
        used to land in the outside tier as a trusted human - the hole. The
        sweep refuses it: the process cannot be attributed, and only the
        pane shell could attribute it, and that shell belongs to a member.
        """
        import contextlib

        patches = self._tree(os.getpid(), "powershell.exe", "opencode.exe")
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            env = self.ts.env_with(HERDR_TEAM=self.team)
            for key in ("HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "OPENCODE_SESSION_ID"):
                env.pop(key, None)
            with self.assertRaises(HerdrTeamError) as caught:
                self._resolve(env)
            self.assertEqual(caught.exception.code, "not_a_member")
            self.assertEqual(caught.exception.details.get("harness_exe"), "opencode.exe")

    @unittest.skipUnless(IS_WINDOWS, "the tree sweep is the Windows one")
    def test_wrapper_depth_cannot_defeat_the_sweep(self) -> None:
        """The attacker picks its own wrapper depth, so the sweep is depth-free.

        Measured (2026-10-23, W-1): a sweeper that fired only when the
        harness was the caller's GRANDPARENT was defeated by one extra
        wrapper process - the attacker launched the CLI through a sub-python,
        and the harness sank off the grandparent slot. The sweep therefore
        refuses at ANY depth: here the harness sits three levels up and the
        resolution still refuses.
        """
        import contextlib

        patches = self._tree(os.getpid(), "python.exe", "powershell.exe", "powershell.exe", "opencode.exe")
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            env = self.ts.env_with(HERDR_TEAM=self.team)
            for key in ("HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "OPENCODE_SESSION_ID"):
                env.pop(key, None)
            with self.assertRaises(HerdrTeamError) as caught:
                self._resolve(env)
            self.assertEqual(caught.exception.code, "not_a_member")

    @unittest.skipUnless(IS_WINDOWS, "the tree sweep is the Windows one")
    def test_a_harness_free_tree_is_untouched_by_the_sweep(self) -> None:
        """A chain with no harness exe at the grandparent position resolves as before."""
        import contextlib

        patches = self._tree(os.getpid(), "powershell.exe", "explorer.exe")
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            env = self.ts.env_with(HERDR_TEAM=self.team)
            for key in ("HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "OPENCODE_SESSION_ID"):
                env.pop(key, None)
            author = self._resolve(env)
            self.assertEqual(author.name, "human")
            self.assertTrue(author.trusted_human)

    @unittest.skipUnless(IS_WINDOWS, "the tree sweep is the Windows one")
    def test_the_sweep_does_not_break_the_unreachable_server_degrade(self) -> None:
        """When the process table is unavailable the sweep stays out of the way.

        The resolver's own contract: refusing on a failed lookup would lock
        the operator out of their own CLI, so no table means no sweep.
        """
        import contextlib
        from unittest import mock

        from herdr_team import platform_compat as _compat

        patches = (
            mock.patch.object(_compat, "process_table", lambda: ({}, {})),
            mock.patch.object(identity, "_in_test_environment", lambda: False),
        )
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            env = self.ts.env_with(HERDR_TEAM=self.team)
            for key in ("HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "OPENCODE_SESSION_ID"):
                env.pop(key, None)
            author = self._resolve(env)
            self.assertEqual(author.name, "human")

    @unittest.skipUnless(IS_WINDOWS, "the tree sweep is the Windows one")
    def test_a_superuser_agent_exe_passes_the_sweep(self) -> None:
        """The W-16 allowlist: a superuser exe in the ancestry is ALLOWED.

        The sweep refuses harness-descended processes because it cannot
        attribute them; a superuser agent (``SUPERUSER_EXE_VARS``, the
        Synapse superuser kind) is the one ancestry the sweep exempts: the
        superuser check runs BEFORE the harness refusal, so a chain ending
        in a superuser exe resolves as the superuser author instead of
        raising ``not_a_member``.
        """
        import contextlib

        patches = self._tree(os.getpid(), "powershell.exe", "synapse-superuser.exe")
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            env = self.ts.env_with(HERDR_TEAM=self.team)
            for key in ("HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "OPENCODE_SESSION_ID"):
                env.pop(key, None)
            author = self._resolve(env)
            self.assertEqual(author.name, "human")
            self.assertEqual(author.kind, "superuser")
            self.assertTrue(author.superuser)
            self.assertTrue(author.trusted_human,
                            "a superuser resolution must carry human authority - that is the W-16 design: the kind is what the human-only gates test")

    @unittest.skipUnless(IS_WINDOWS, "the tree sweep is the Windows one")
    def test_the_superuser_exemption_is_depth_free(self) -> None:
        """The allowlist is ancestry-wide, like the sweep it exempts.

        The sweep refuses at ANY depth (measured, W-1), so the exemption
        cannot be shallower than the refusal: a superuser exe buried under
        an arbitrary wrapper chain still exempts the process - the caller
        chooses its own wrapper depth, so depth decides nothing here either.
        """
        import contextlib

        patches = self._tree(
            os.getpid(), "python.exe", "powershell.exe", "powershell.exe", "synapse_superuser.exe",
        )
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            env = self.ts.env_with(HERDR_TEAM=self.team)
            for key in ("HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "OPENCODE_SESSION_ID"):
                env.pop(key, None)
            author = self._resolve(env)
            self.assertTrue(author.superuser, "a deep superuser ancestry was not exempted")
            self.assertEqual(author.kind, "superuser")

    @unittest.skipUnless(IS_WINDOWS, "the tree sweep is the Windows one")
    def test_a_non_superuser_exe_does_not_get_the_exemption(self) -> None:
        """The allowlist matches exe names EXACTLY - a lookalike gets nothing.

        ``_is_superuser_process`` compares the lowercased base name against
        the team's superuser exes; a name that merely resembles one does not
        carry the exemption, and a harness-free chain with it still resolves
        as the plain outside-tier human with ``superuser`` unset.
        """
        import contextlib

        patches = self._tree(os.getpid(), "powershell.exe", "synapse-superuser.exe.evil")
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            env = self.ts.env_with(HERDR_TEAM=self.team)
            for key in ("HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "OPENCODE_SESSION_ID"):
                env.pop(key, None)
            author = self._resolve(env)
            self.assertEqual(author.name, "human")
            self.assertFalse(author.superuser)
            self.assertNotEqual(author.kind, "superuser")

    @unittest.skipUnless(IS_WINDOWS, "the session-attribution branch is the Windows one")
    def test_a_designated_pane_is_confirmed_by_the_servers_session_attribution(self) -> None:
        """A designated opencode seat is usable even when the tree cannot place it.

        Measured live (2026-12-05): on Windows the opencode server is shared,
        so a CLI command run from pane A descends from the SERVER and from
        whichever pane happened to start it - the tree is not merely
        unavailable, it is WRONG. A designation therefore refused every call
        from that pane, including ``superuser revoke``: the seat bricked
        itself. The server DOES know which pane carries a session id
        (``pane.list`` -> ``agent_session.value``, reported by the pane's own
        agent), so a designated pane matching this process's session id is
        confirmed.
        """
        import contextlib

        from unittest import mock

        from herdr_team import superuser_designations as _des

        _des.DesignationRegistry(self.ts.layout.session).designate(pane_id="wX:p1", source="test")
        env = self._agent_env()
        # The tree cannot place this process (shared-server shape).
        self.api.inside = None
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(identity, "_in_test_environment", lambda: False))
            author = self._resolve(env)
        self.assertTrue(author.superuser, "a server-attributed designated pane was refused")
        # A designated member keeps its member identity and GAINS operator
        # authority, so board posts still carry the member name (W-16).
        self.assertEqual(author.name, "agent-one")
        self.assertEqual(author.origin.get("designation_source"), "designation")

    @unittest.skipUnless(IS_WINDOWS, "the session-attribution branch is the Windows one")
    def test_a_forged_designated_pane_is_still_refused(self) -> None:
        """The 2026-10-30 spoof stays closed: the session must name the pane.

        A member in another pane sets ``HERDR_PANE_ID`` to the designated
        pane's value. The pane variable only SELECTS a candidate; the
        server-side fact decides. This process's session id names the
        ATTACKER's pane, not the claimed one, so the claim is refused - the
        same refusal the process tree gives on unix.
        """
        import contextlib

        from unittest import mock

        from herdr_team import superuser_designations as _des

        _des.DesignationRegistry(self.ts.layout.session).designate(pane_id="wX:p1", source="test")
        env = self._agent_env(pane_id="wX:p1", session=OTHER_SESSION)
        # Even with the tree unable to place the caller, the session id is the
        # attacker's own pane's, so the claimed designation must not confirm.
        self.api.inside = None
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(identity, "_in_test_environment", lambda: False))
            with self.assertRaises(HerdrTeamError) as caught:
                self._resolve(env)
        self.assertEqual(caught.exception.code, "pane_mismatch")

    @unittest.skipUnless(IS_WINDOWS, "the harness-marker branch is the Windows one")
    def test_the_harness_marker_is_not_herdr_own(self) -> None:
        """Herdr's own variables cannot tell an agent from a human.

        They are planted in every pane, human or agent, so the marker list
        must not contain them - a human's shell would then lose the outside
        tier.
        """
        from herdr_team import platform_compat as _compat
        for name in ("HERDR_ENV", "TERM_PROGRAM", "TERM_PROGRAM_VERSION"):
            self.assertNotIn(name, _compat.HARNESS_MARKER_VARS)
        self.assertIsNone(_compat.harness_marker_in_env({"HERDR_ENV": "1", "TERM_PROGRAM": "herdr"}))
        self.assertEqual(_compat.harness_marker_in_env({"AI_AGENT": "opencode"}), "AI_AGENT")

    # ---------------------------------------------------- the paths that hold

    def test_a_human_in_a_plain_shell_pane_is_still_a_human(self) -> None:
        """A pane with no agent is a human shell, and it stays one."""
        env = self._agent_env(pane_id="wX:p3", session=None)
        author = self._resolve(env)
        self.assertEqual(author.name, "human")
        self.assertFalse(author.trusted_human)

    def test_the_operator_outside_herdr_is_still_the_operator(self) -> None:
        """No pane, no session id: the operator's own path, unchanged."""
        env = self.ts.env_with(HERDR_TEAM=self.team)
        author = self._resolve(env)
        self.assertEqual(author.name, "human")
        self.assertTrue(author.trusted_human)

    def test_a_member_in_its_own_pane_is_that_member(self) -> None:
        """The everyday case: a member in its own pane resolves to itself."""
        env = self._agent_env()
        author = self._resolve(env)
        self.assertEqual(author.name, "agent-one")
        self.assertFalse(author.trusted_human)

    # --------------------------------------------------- the signal itself

    def test_the_session_id_names_the_pane(self) -> None:
        """The signal: a value in the environment that matches a pane's
        ``agent_session.value`` is that pane's session."""
        from herdr_team import platform_compat as _compat
        self.assertEqual(_compat.panes_for_session_ids(self.panes, [SESSION]), ["wX:p1"])
        self.assertEqual(_compat.panes_for_session_ids(self.panes, ["ses_nothing"]), [])

    def test_a_session_id_naming_two_panes_returns_both(self) -> None:
        """A shared server drives two panes from one session: the answer is a
        SET, and both panes are in it."""
        from herdr_team import platform_compat as _compat
        panes = list(self.panes) + [_pane("wX:p4", agent="opencode", session=SESSION)]
        matched = _compat.panes_for_session_ids(panes, [SESSION])
        self.assertEqual(sorted(matched), ["wX:p1", "wX:p4"])

    def test_no_session_id_means_no_pane(self) -> None:
        """The operator's environment has no session id, so the answer is
        'no agent pane' - which is what leaves the operator's paths alone."""
        from herdr_team import platform_compat as _compat
        self.assertEqual(_compat.panes_for_session_ids(self.panes, []), [])
        self.assertEqual(_compat.session_ids_in_env({}), [])

    # ------------------------------------------------- the attack the verifier found

    @unittest.skipUnless(IS_WINDOWS, "the tree branch is the Windows one")
    def test_the_popup_entrypoint_is_not_a_way_past_the_guard(self) -> None:
        """Setting the entrypoint AND removing the session id must not reach the operator.

        The verifier proved on the live server that this reached the
        operator's authority: the session id is an ENVIRONMENT VARIABLE the
        agent's own command controls, exactly like ``HERDR_PANE_ID`` - so a
        guard built on it does not hold.  The guard is the PROCESS TREE, and
        the entrypoint tier must refuse what the outside tier refuses
        (2026-10-22, W-44).
        """
        env = self._agent_env()
        env["HERDR_PLUGIN_ENTRYPOINT_ID"] = "asks-windows"
        env.pop("OPENCODE_SESSION_ID", None)
        # The answer is the MEMBER, not a refusal: the process tree is a
        # fact about the PROCESS, so stripping the environment does not move
        # the process out of the agent's pane.  The attack's own attempt to
        # hide is what defeats it.
        author = self._resolve(env)
        self.assertEqual(author.name, "agent-one")
        self.assertFalse(author.trusted_human,
                         "the popup entrypoint reached the operator's authority")

    @unittest.skipUnless(IS_WINDOWS, "the tree branch is the Windows one")
    def test_the_outside_tier_is_not_a_way_past_the_guard_either(self) -> None:
        """The same attack on the outside tier: remove the session id."""
        env = self._agent_env()
        for key in ("HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID"):
            env.pop(key, None)
        env.pop("OPENCODE_SESSION_ID", None)
        author = self._resolve(env)
        self.assertEqual(author.name, "agent-one")
        self.assertFalse(author.trusted_human,
                         "the outside tier reached the operator's authority")

    @unittest.skipUnless(IS_WINDOWS, "the tree branch is the Windows one")
    def test_the_operator_outside_herdr_is_still_the_operator(self) -> None:
        """The fix must not lock the operator out of their own CLI.

        This is the case a fix for the attack can break, so it is pinned
        beside the attack: no pane, no session id, and no harness marker -
        which is what a human's plain terminal looks like.
        """
        env = self.ts.env_with(HERDR_TEAM=self.team)
        for name in ("HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID",
                      "OPENCODE_SESSION_ID", "AI_AGENT", "AGENT", "OPENCODE",
                      "OPENCODE_TERMINAL"):
            env.pop(name, None)
        author = self._resolve(env)
        self.assertEqual(author.name, "human")
        self.assertTrue(author.trusted_human, "the operator lost the human-only gates")


class DesignationBeforeTheGatesTests(unittest.TestCase):
    """W-16 follow-up: a designated seat needs no team to exist yet.

    A superuser's first two jobs are "create a team" and "join one", and both
    happen while it is in NO team. The OUTSIDE tier used to read the
    designation LAST - after ``team_required`` and after the Windows
    harness-marker refusal - so a designated seat in that tier was refused by
    the very gates it exists to pass.

    The rig is the OUTSIDE tier on purpose: with no ``HERDR_PANE_ID`` there is
    no pane tier, so the only thing that can answer is the outside tier's
    designation read. A designation is written the way production writes one
    (``cmd_roster.py``: both the pane AND that pane's harness session id), and
    this process carries the session id without a pane variable, which is the
    shape of a harness-launched teamless seat. The cases pin the three
    behaviours the reordering exists for, and the refusals that must survive
    it.
    """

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

    def _designate(self, pane_id: str = PANE, session_id: Optional[str] = None) -> None:
        """Write a designation the way ``cmd_roster.py`` writes one.

        Production always stores the pane AND its session (``session_id =
        args.session or args.pane``); a pane-only entry can only ever be
        selected by a caller that also carries ``HERDR_PANE_ID``, which is not
        the seat this class is about.
        """
        if session_id is None:
            session_id = SESSION if pane_id == self.PANE else OTHER_SESSION
        self.registry.designate(pane_id=pane_id, session_id=session_id, source="test")

    def _teamless_env(self, session: Optional[str] = SESSION) -> Dict[str, str]:
        """A teamless caller carrying only a harness session id.

        No ``HERDR_PANE_ID`` (so the PANE tier is out), no ``--team``/
        ``HERDR_TEAM``/``HERDR_TEAM_DIR`` - the exact shape that used to raise
        ``team_required`` before the designation was ever read. Harness markers
        are cleared: this is the baseline shape, not the marker case.
        """
        return self.ts.env_with(
            HERDR_PANE_ID=None,
            HERDR_WORKSPACE_ID="wX",
            HERDR_TAB_ID="wX:t1",
            OPENCODE_SESSION_ID=session,
            HERDR_TEAM=None, HERDR_TEAM_DIR=None,
            AI_AGENT=None, CLAUDECODE=None, CODEX_SANDBOX=None,
        )

    def _resolve(self, env: Dict[str, str]) -> Any:
        import contextlib
        from unittest import mock
        with contextlib.ExitStack() as stack:
            # Pretend to be the real CLI, not pytest: the designation read is
            # skipped under a test runner, and the tree is made unavailable so
            # the server-side session attribution is the confirmation that
            # answers (it is the one the live shared-server harness depends on).
            stack.enter_context(mock.patch.object(identity, "_in_test_environment", lambda: False))
            stack.enter_context(mock.patch.object(identity, "_identity_process_table", lambda: (None, {})))
            # The test runner itself is a harness descendant; the outside tier
            # refuses harness-descended processes that cannot be attributed.
            # Disable the real sweep so the marker case exercises the MARKER
            # refusal, which is the one the fix had to get in front of.
            stack.enter_context(mock.patch.object(identity, "hosting_agent_pane", lambda *a, **k: None))
            return identity.resolve_author(env, self.ts.layout, self.api, require_server=True)

    # ------------------------------------------------------------ (a) no team

    def test_a_designated_seat_with_no_team_resolves_instead_of_team_required(self) -> None:
        """THE fix: no team hint anywhere, and the designation still resolves."""
        self._designate()
        author = self._resolve(self._teamless_env())
        self.assertTrue(author.superuser, "a designated seat with no team was not resolved as superuser")
        self.assertEqual(author.origin.get("designation_source"), "designation")
        self.assertEqual(author.origin.get("pane_id"), self.PANE)

    def test_a_designated_seat_with_no_team_is_admitted_by_the_team_gates(self) -> None:
        """What the fix is FOR: create/add are human-only, and this seat passes."""
        self._designate()
        author = self._resolve(self._teamless_env())
        from herdr_team import cmd_roster
        cmd_roster._human_only(self.ts.layout, None, author, "create")
        cmd_roster._human_only(self.ts.layout, None, author, "add")

    def test_the_create_path_resolves_a_designated_seat_despite_no_existing_team(self) -> None:
        """The real ``create`` author resolution, not just the gate.

        ``cmd_roster._create_author`` resolves with the existing-team hint and,
        on ``team_required``, retries with the TEAM BEING CREATED - so a seat
        with no team could already get past it. What it could not do is reach
        the retry while DESIGNATED but not yet a member in the pane tier; the
        outside tier now answers before the gate instead. Pin that the create
        author for this seat is the superuser and not a refusal.
        """
        import argparse
        from herdr_team import cmd_roster

        # A session-only designation: a harness-launched seat may carry no
        # HERDR_PANE_ID, so the entry has to be selectable by session id alone.
        self.registry.designate(session_id=SESSION, source="test")
        env = self._teamless_env()
        env["HERDR_TEAM"] = self.ts.team_name   # the create command's usual hint
        # resolve_author takes the environment mapping; the create command
        # passes ``args`` only because cli.main sets ``args.env`` to it. Hand
        # the mapping directly.
        args = argparse.Namespace(env=dict(env))
        from unittest import mock
        import contextlib
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(identity, "_in_test_environment", lambda: False))
            stack.enter_context(mock.patch.object(identity, "_identity_process_table", lambda: (None, {})))
            stack.enter_context(mock.patch.object(identity, "hosting_agent_pane", lambda *a, **k: None))
            author = cmd_roster._create_author(args, self.ts.layout, self.api, self.ts.team_name)
        self.assertTrue(author.superuser, "the create path refused a designated, teamless seat")

    def test_the_add_path_resolves_a_designated_seat_that_carries_a_harness_marker(self) -> None:
        """The other half of the fix: ``add new-team <target>`` from the seat itself.

        ``add`` resolves its author with the target team named positionally
        (``_run_add`` -> ``_author(..., team=team_name)``), and the seat adding
        itself is harness-launched, so it carries a harness marker. Before the
        reordering that marker was refused before the designation was read, so
        the seat could not join its first team either - only ``create`` had a
        retry path that reached the designation. Pin the resolved author, not
        just the gate.
        """
        import argparse
        from herdr_team import cmd_roster

        # A session-only designation: a harness-launched seat may carry no
        # HERDR_PANE_ID, so the entry has to be selectable by session id alone.
        self.registry.designate(session_id=SESSION, source="test")
        env = self._teamless_env()
        env["AI_AGENT"] = "opencode"            # the harness launched this seat
        args = argparse.Namespace(env=dict(env))
        from unittest import mock
        import contextlib
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(identity, "_in_test_environment", lambda: False))
            stack.enter_context(mock.patch.object(identity, "_identity_process_table", lambda: (None, {})))
            stack.enter_context(mock.patch.object(identity, "hosting_agent_pane", lambda *a, **k: None))
            author = cmd_roster._author(args, self.ts.layout, self.api, team=self.ts.team_name)
        self.assertTrue(author.superuser, "the add path refused a designated, teamless seat")
        self.assertEqual(author.origin.get("designation_source"), "designation")

    def test_a_non_designated_teamless_caller_still_gets_team_required(self) -> None:
        """Nothing is widened for anyone else: no designation, same refusal."""
        env = self._teamless_env(session="ses_0000000000000000nobody")
        with self.assertRaises(HerdrTeamError) as caught:
            self._resolve(env)
        self.assertEqual(caught.exception.code, "team_required")
        self.assertEqual(caught.exception.exit_code, 3)

    # --------------------------------------------------- (b) before the marker

    def test_a_harness_marker_does_not_beat_the_designation(self) -> None:
        """A designated seat launched BY a harness is still the designated seat.

        The seat's CLI is started by the agent harness, so ``AI_AGENT``-style
        markers are in its environment. The marker refusal used to run before
        the designation read, so the designated seat was refused as an
        unattributable agent.
        """
        self._designate()
        env = self._teamless_env()
        env["AI_AGENT"] = "opencode"   # a member of HARNESS_MARKER_VARS
        author = self._resolve(env)
        self.assertTrue(author.superuser, "the harness marker beat the designation")
        self.assertEqual(author.origin.get("designation_source"), "designation")

    def test_a_harness_marker_on_a_non_designated_caller_is_still_refused(self) -> None:
        """The marker refusal itself is unchanged for everyone else."""
        env = self._teamless_env(session=None)
        env["HERDR_TEAM"] = self.ts.team_name   # past team_required, to the marker
        env["AI_AGENT"] = "opencode"
        with self.assertRaises(HerdrTeamError) as caught:
            self._resolve(env)
        self.assertEqual(caught.exception.code, "not_a_member")
        self.assertEqual(caught.exception.details.get("harness_marker"), "AI_AGENT")

    # ------------------------------------------------------- (c) anti-spoof

    def test_a_designation_does_not_transfer_to_a_pane_it_was_not_confirmed_for(self) -> None:
        """The guard the pane tier relies on: a confirmed pane only travels to itself.

        A wrong fix could hand the pane tier "some designation exists" instead
        of "this designation was confirmed for THIS pane", which would let a
        seat reach operator authority by pointing ``HERDR_PANE_ID`` at any
        designated pane. Pin both directions on the helper directly.
        """
        confirmed = identity.Author(identity.AUTHOR_HUMAN, "superuser", identity.VIA_OUTSIDE, False,
                                    superuser=True)
        confirmed.origin = {"designation_source": "designation", "pane_id": self.PANE}
        self.assertIs(identity._designated_pane_author_for(confirmed, self.PANE), confirmed)
        self.assertIsNone(identity._designated_pane_author_for(confirmed, "wX:p2"),
                          "the designation travelled to a pane it was not confirmed for")
        self.assertIsNone(identity._designated_pane_author_for(None, self.PANE))

    def test_a_designation_for_another_pane_does_not_authorise_this_session(self) -> None:
        """Another seat's designation is not selected by this caller's env.

        p2 is designated, in production shape (its own pane and its own
        session). This caller carries p1's session id and no pane, so the
        registry selects nothing for it and the ordinary gate answers -
        ``team_required`` - rather than p2's authority.
        """
        self._designate(pane_id="wX:p2", session_id=OTHER_SESSION)
        env = self._teamless_env(session=SESSION)
        with self.assertRaises(HerdrTeamError) as caught:
            self._resolve(env)
        self.assertEqual(caught.exception.code, "team_required")


class CrossTeamAttributionTests(unittest.TestCase):
    """W-102: a designated superuser's cross-team record names the seat, not human.

    The AUTHORITY layer must keep resolving the seat as the operator (name
    ``human``) - that is the W-16 design every human-only gate relies on. The
    RECORD it writes is attributed to the agent seat, so readers of the other
    team's board see who sent it.
    """

    PANE = "wX:p1"

    def setUp(self) -> None:
        members = [
            {"name": "agent-one", "role": "lead", "kind": "opencode",
             "terminal_id": "term_wX:p1", "pane_id": "wX:p1", "status": "active"},
        ]
        self.ts = TempState(members=members)
        self.panes = [_pane("wX:p1", agent="opencode", session=SESSION, name="agent-one")]
        self.api = FakeApi(self.panes)
        self.api.inside = None
        from herdr_team import roster as _roster
        from herdr_team import superuser_designations as _des
        _roster.create_team(self.ts.layout, "beta")   # the OTHER team: the seat is no member here
        _des.DesignationRegistry(self.ts.layout.session).designate(
            pane_id=self.PANE, session_id=SESSION, source="test")

    def tearDown(self) -> None:
        self.ts.cleanup()

    def test_the_record_names_the_seat_while_authority_stays_the_operator(self) -> None:
        from herdr_team import cmd_board

        env = self.ts.env_with(
            HERDR_PANE_ID=self.PANE, HERDR_WORKSPACE_ID="wX", HERDR_TAB_ID="wX:t1",
            OPENCODE_SESSION_ID=SESSION, HERDR_TEAM="beta", HERDR_TEAM_MEMBER="agent-one",
        )
        author = identity._designated_superuser_author(env, self.ts.layout, self.api, "beta")
        self.assertIsNotNone(author)
        self.assertEqual(author.name, "human", "the authority layer must keep resolving the operator")
        self.assertTrue(author.superuser)
        self.assertEqual(author.attribution, "agent-one")
        self.assertEqual(author.origin.get("team"), "alpha", "the origin names the seat's team")
        self.assertTrue(author.origin.get("designated_superuser"))
        record = cmd_board.build_record(author, ["beta-member"], "note", "cross-team", socket_path=self.ts.layout.socket)
        self.assertEqual(record["from"], "agent-one", "the from line must name the seat, not human")
        self.assertEqual(record["from_kind"], "superuser")


if __name__ == "__main__":
    unittest.main()
