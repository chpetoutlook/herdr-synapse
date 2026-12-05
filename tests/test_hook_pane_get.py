"""A pane.get that does not land must not be silent.

The hook resolves its member through one pane.get. When that call does not
land - a slow daemon, a pane that is gone - the member is still resolved from
the pane index, so the reading survives; but the failure used to leave no
trace at all, and a thing that failed where nobody but the sender could tell
is the same defect as a lost post. The trail records it, with the code that
named the failure, and the pane and the member it was about.
"""

import json
import unittest

from herdr_team import cmd_hooks
from herdr_team.errors import EXIT_REFUSED, HerdrTeamError
from support import TempState, fake_agent


class _PanesThatDoNotAnswer:
    """An api whose pane.get never lands, the way a slow daemon behaves."""

    def __init__(self, code="timeout", message="the pane did not answer"):
        self.code = code
        self.message = message
        self.calls = []

    def request(self, method, params, timeout=None):
        self.calls.append((method, params, timeout))
        raise HerdrTeamError(self.code, self.message, EXIT_REFUSED, {"method": method})


class HookPaneGetFailureTest(unittest.TestCase):
    def test_the_member_is_still_resolved_and_the_failure_is_recorded(self):
        members = [fake_agent(pane_id="wT:p1", terminal_id="term-1", kind="codex", name="alice")]
        ts = TempState(members=members)
        self.addCleanup(ts.cleanup)
        env = ts.env_with(HERDR_PANE_ID="wT:p1", HERDR_TEAM=ts.team_name)
        api = _PanesThatDoNotAnswer()

        member = cmd_hooks.resolve_hook_member(ts.layout, api, env)

        # the member is resolved anyway: the pane index knows the pane
        self.assertIsNotNone(member)
        self.assertEqual(member["name"], "alice")
        self.assertEqual(member["pane_id"], "wT:p1")
        # and the pane.get was asked for, with the measured bound
        self.assertEqual([c[0] for c in api.calls], ["pane.get"])
        self.assertEqual(api.calls[0][2], cmd_hooks.PANE_GET_TIMEOUT_S)

        # the refusal is on the trail, naming the pane and the member
        trail = next((p for p in ts.tmp.rglob("audit.jsonl")), None)
        self.assertIsNotNone(trail, "the refusal left no trace")
        records = [json.loads(line) for line in trail.read_text(encoding="utf-8").splitlines() if line.strip()]
        failures = [r for r in records if r.get("event") == "hook_pane_get_failed"]
        self.assertEqual(len(failures), 1, records)
        details = failures[0].get("details") or {}
        self.assertEqual(details.get("code"), "timeout")
        self.assertEqual(details.get("pane_id"), "wT:p1")
        self.assertEqual(details.get("member"), "alice")
        self.assertTrue(details.get("resolved_without_pane_get"))
        # the entry carries the bound in force and the day it was measured: a
        # bound set from a measurement is dated by that measurement, and this
        # entry firing is the signal that the margin is gone
        self.assertEqual(details.get("bound_s"), cmd_hooks.PANE_GET_TIMEOUT_S)
        self.assertEqual(details.get("bound_measured_on"), cmd_hooks.PANE_GET_BOUND_MEASURED_ON)
        self.assertTrue(details.get("bound_measured_on"))
        # the bound is DERIVED from the measured slow end, not typed: a reader
        # can see the margin and the slow end it defends, and the trail entry
        # carries both so a future measurement replaces the measurement
        # rather than the number
        self.assertEqual(details.get("bound_slow_end_s"), cmd_hooks.PANE_GET_SLOW_END_S)
        self.assertEqual(details.get("bound_margin"), cmd_hooks.PANE_GET_BOUND_MARGIN)
        self.assertAlmostEqual(
            cmd_hooks.PANE_GET_TIMEOUT_S,
            cmd_hooks.PANE_GET_SLOW_END_S * cmd_hooks.PANE_GET_BOUND_MARGIN,
            places=6,
        )
        self.assertGreater(cmd_hooks.PANE_GET_TIMEOUT_S, cmd_hooks.PANE_GET_SLOW_END_S)

    def test_a_refusal_still_refuses(self):
        """No member, no pane: the hook still resolves nothing."""
        ts = TempState(members=[])
        self.addCleanup(ts.cleanup)
        env = ts.env_with(HERDR_PANE_ID="wT:p9")
        api = _PanesThatDoNotAnswer(code="pane_not_found", message="no such pane")

        self.assertIsNone(cmd_hooks.resolve_hook_member(ts.layout, api, env))


if __name__ == "__main__":
    unittest.main()
