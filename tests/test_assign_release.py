"""W-71: the two defects that made a dead seat unrecoverable.

Both are proven as real controls: remove the fix and the test goes red.

1. ``NativeWriteError`` was a RuntimeError, so ``cli.main`` did not catch it and
   a clean business refusal escaped as a Python traceback with no ``code``. The
   module's own contract (errors.py) is one JSON object on stderr.
2. The native ``OP_ASSIGN`` arm wrote only ``--assignee``. It never reset the
   bead's status and never retried ``--force`` on a claim held by the previous
   owner, so reassigning an in_progress item failed outright and a successful
   reassignment left the bead saying ``in_progress`` under the old holder.
"""
from __future__ import annotations

import io
import unittest
from types import SimpleNamespace

from herdr_team import cli
from herdr_team import work as W
from herdr_team import work_store as WS
from herdr_team.errors import HerdrTeamError, emit_error


def team(native=True, mode=WS.MODE_BEADS_TIER4_PARALLEL):
    return SimpleNamespace(
        name="synapse",
        config={"work_backend": mode, "beads_native": native, "beads_db": "C:/scratch/.beads"},
    )


class NativeWriteErrorContractTests(unittest.TestCase):
    """A refusal must be a JSON object on stderr, not a traceback."""

    def test_it_is_a_herdr_team_error_so_the_cli_catches_it(self):
        self.assertTrue(issubclass(WS.NativeWriteError, HerdrTeamError))
        # The old regression: RuntimeError is not caught by cli.main.
        self.assertFalse(issubclass(WS.NativeWriteError, RuntimeError) and
                         not issubclass(WS.NativeWriteError, HerdrTeamError))

    def test_a_refusal_renders_as_json_with_a_stable_code(self):
        err = WS.NativeWriteError(
            'bead mutation failed for W-55 (assign): cannot reassign cima-65i: '
            'held by "synapse-runner3" (in_progress)',
            code="claim_held_by_other",
            details={"id": "W-55", "op": "assign"},
        )
        buf = io.StringIO()
        code = emit_error(err, buf)
        self.assertEqual(code, 1)
        payload = buf.getvalue().strip()
        self.assertTrue(payload.startswith("{"), payload)
        self.assertIn('"code": "claim_held_by_other"', payload)
        self.assertIn('"id": "W-55"', payload)

    def test_the_cli_returns_json_instead_of_a_traceback(self):
        """Drive cli.main with a command that raises NativeWriteError.

        Runs against an ISOLATED team dir. An earlier version used the live
        `synapse` team, so a simulated refusal wrote a real native-fault record
        into team state and made W-61 read as stale. A test must never mutate the
        state it is meant to observe.
        """
        from tests.support import TempState

        state = TempState()
        self.addCleanup(state.cleanup)
        original = WS.mirror_assign

        def boom(*_a, **_k):
            raise WS.NativeWriteError(
                "cannot reassign X: held by Y (in_progress)",
                code="claim_held_by_other",
            )

        # The real `work assign` path calls WS.mirror_assign (cmd_work:982), which
        # is where a native write fault surfaces to the operator.
        WS.mirror_assign = boom
        out, err = io.StringIO(), io.StringIO()
        try:
            created = cli.main(
                ["--team", str(state.team.root), "work", "add", "probe row",
                 "--quick", "--json"],
                stdout=io.StringIO(), stderr=io.StringIO(), env=state.env)
            self.assertEqual(created, 0)
            rc = cli.main(["--team", str(state.team.root), "work", "assign",
                           "W-1", "alpha-worker"], stdout=out, stderr=err,
                          env=state.env)
        finally:
            WS.mirror_assign = original
        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err.getvalue())
        self.assertIn('"code": "claim_held_by_other"', err.getvalue())


class NativeAssignParityTests(unittest.TestCase):
    """The native assign arm must match the legacy mirror: status + force retry."""

    def _run_assign(self, bd_results):
        calls = []
        original_run_bd = WS._run_bd
        original_bead_id = WS._native_bead_id

        def fake_bd(args, **kwargs):
            calls.append(list(args))
            # A forced retry is the caller's recovery path: let it succeed, so
            # the test measures the retry rather than the refusal.
            if "--force" in args:
                return 0, "", ""
            for match, result in bd_results:
                if all(m in args for m in match):
                    return result
            return 0, "", ""

        WS._run_bd = fake_bd
        WS._native_bead_id = lambda _team, _wid: "bd-test"
        try:
            WS.native_write(team(), {"op": W.OP_ASSIGN, "id": "W-1",
                                     "by": "manager", "owner": "alice"}, "manager")
        finally:
            WS._run_bd = original_run_bd
            WS._native_bead_id = original_bead_id
        return calls

    def test_assign_writes_status_as_well_as_assignee(self):
        calls = self._run_assign([])
        updates = [c for c in calls if c[0] == "update"]
        self.assertTrue(updates, "assign must call bd update")
        # The defect: only --assignee was written, so a reassigned bead stayed
        # in_progress under the previous owner.
        self.assertIn("--status", updates[0],
                      "assign must reset status, not just the assignee")
        self.assertIn("--assignee", updates[0])
        self.assertIn("alice", updates[0])
        self.assertIn("open", updates[0],
                      "assigned maps to beads 'open' + assignee")

    def test_assign_retries_with_force_when_a_claim_is_held(self):
        held = (1, "", 'cannot reassign cima-65i: held by "runner3" (in_progress)')
        calls = self._run_assign([(("update", "--assignee"), held)])
        updates = [c for c in calls if c[0] == "update"]
        self.assertGreaterEqual(
            len(updates), 2,
            "a held claim must be retried with --force, not fail the reassignment")
        self.assertIn("--force", updates[-1],
                      "the retry is what makes a reassignment survive a live claim")

    def test_assign_does_not_force_when_there_is_no_held_claim(self):
        calls = self._run_assign([])
        updates = [c for c in calls if c[0] == "update"]
        self.assertEqual(len(updates), 1, "no needless retry")
        self.assertNotIn("--force", updates[0],
                         "--force is only the mirror of an explicit reassignment "
                         "over a live claim, never the default write")


if __name__ == "__main__":
    unittest.main()
