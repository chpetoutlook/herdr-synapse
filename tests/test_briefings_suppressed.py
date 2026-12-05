"""A member can opt out of team briefings (2026-11-06): the daemon never types one into it.

The briefing is the team's join context: the charter, the member's own brief and its
teammates. A front-door seat that only executes what it is handed does not need it, and an
unprompted briefing lands in its pane as a fresh prompt. The switch is per member and
opt-out: nudges and board posts are untouched, and the member keeps its charter and brief
in ``herdr-synapse brief <name> --format context`` and ``herdr-synapse orient``.
"""
from __future__ import annotations

import io
import json
import time
import unittest

from herdr_team import cli, store
from herdr_team import roster as _roster
from support import FakeApi, TempState
from test_daemon import make_daemon


def run_cli(argv, env, api=None):
    out, err = io.StringIO(), io.StringIO()
    fake = api if api is not None else FakeApi()
    code = cli.main(list(argv), env=env, stdout=out, stderr=err, api=fake)
    return code, out.getvalue(), err.getvalue()


class MemberSwitchTests(unittest.TestCase):
    def test_the_switch_is_opt_out_and_survives_a_round_trip(self):
        member = _roster.Member(name="git-build-b", role="builder", kind="claude", terminal_id="term_1")
        self.assertTrue(member.briefings_enabled)
        # On: the roster keeps its exact shape, so a roster that never uses the switch has no diff.
        self.assertNotIn("briefings_enabled", member.to_json())
        member.briefings_enabled = False
        self.assertIs(member.to_json()["briefings_enabled"], False)
        back = _roster.Member.from_json(member.to_json())
        self.assertFalse(back.briefings_enabled)
        # A member record without the key is on: only the seats that asked for silence carry it.
        self.assertTrue(_roster.Member.from_json({"name": "x", "role": "r", "kind": "claude"}).briefings_enabled)
        self.assertTrue(_roster.briefings_enabled({}))
        self.assertFalse(_roster.briefings_enabled({"briefings_enabled": False}))
        self.assertFalse(_roster.briefings_enabled(member))


class CliBriefingSwitchTests(unittest.TestCase):
    def test_the_switch_is_set_and_cleared_through_the_cli(self):
        with TempState() as ts:
            code, out, err = run_cli(["--json", "--team", "alpha", "briefings", "alpha-reviewer", "--off"], ts.env)
            self.assertEqual(code, 0, err)
            self.assertFalse(json.loads(out)["briefings_enabled"])
            doc = _roster.load_team(ts.team)
            self.assertFalse(doc.find("alpha-reviewer").briefings_enabled)
            # The rest of the roster is untouched.
            self.assertTrue(doc.find("alpha-worker").briefings_enabled)

            code, out, err = run_cli(["--json", "--team", "alpha", "briefings", "alpha-reviewer", "--on"], ts.env)
            self.assertEqual(code, 0, err)
            self.assertTrue(json.loads(out)["briefings_enabled"])
            self.assertTrue(_roster.load_team(ts.team).find("alpha-reviewer").briefings_enabled)

    def test_the_roster_state_is_readable_without_changing_it(self):
        with TempState() as ts:
            code, out, err = run_cli(["--json", "--team", "alpha", "briefings"], ts.env)
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertEqual({row["member"] for row in payload["members"]}, {"alpha-reviewer", "alpha-worker"})
            self.assertTrue(all(row["briefings_enabled"] for row in payload["members"]))

    def test_the_brief_command_refuses_when_briefings_are_off(self):
        with TempState() as ts:
            def mutate(team):
                team.find("alpha-reviewer").briefings_enabled = False
            _roster.update_team(ts.team, mutate)
            code, out, err = run_cli(["--json", "--team", "alpha", "brief", "alpha-reviewer"], ts.env)
            self.assertNotEqual(code, 0)
            self.assertIn("briefings_disabled", err)
            self.assertIn("briefings are off for alpha-reviewer", err)
            # No briefing job was queued for it.
            self.assertEqual(list(ts.team.jobs_dir.glob("*.json")), [])


class DaemonBriefingSuppressionTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.d, self.api, self.clock = make_daemon(self.ts)
        self.d.on_connected()

    def _switch(self, name, enabled):
        def mutate(team):
            team.find(name).briefings_enabled = enabled
        _roster.update_team(self.ts.team, mutate)

    def _queue_brief(self, member="alpha-reviewer"):
        path = self.ts.team.jobs_dir / "{}-brief.json".format(int(time.time() * 1000))
        store.write_json(path, {"v": 1, "kind": "brief", "member": member, "force": False,
                                "requested_by": {"name": "human"}, "requested_at": "now"})

    def _run(self, ticks=4):
        for _ in range(ticks):
            self.clock.advance(1)
            self.d.tick()

    def test_a_member_with_briefings_off_is_never_briefed(self):
        self._switch("alpha-reviewer", False)
        self._queue_brief()
        self.clock.advance(3)
        self.d.tick()  # the scan reloads the roster, then the job is consumed
        self._run()
        team = self.d.teams["alpha"]
        self.assertNotIn("alpha-reviewer", team.pending, self.d.logged)
        self.assertEqual(len([m for m, _ in self.api.calls if m == "agent.prompt"]), 0)
        self.assertTrue(any("briefings are off" in line for line in self.d.logged), self.d.logged)

    def test_a_member_with_briefings_on_is_briefed_exactly_as_before(self):
        self._queue_brief()
        self.clock.advance(1)
        self.d.consume_jobs(self.clock() * 1000)
        self._run()
        team = self.d.teams["alpha"]
        self.assertEqual(team.pending["alpha-reviewer"].kind, "brief")
        self.assertEqual(len([m for m, _ in self.api.calls if m == "agent.prompt"]), 1)

    def test_a_briefing_waiting_when_the_switch_is_flipped_is_dropped(self):
        self._queue_brief()
        self.clock.advance(1)
        self.d.consume_jobs(self.clock() * 1000)
        self._run(ticks=1)
        team = self.d.teams["alpha"]
        self.assertIn("alpha-reviewer", team.pending, self.d.logged)
        self._switch("alpha-reviewer", False)
        self.clock.advance(3)
        self.d.tick()  # the scan reloads the roster and the evaluator drops the waiting briefing
        self.assertNotIn("alpha-reviewer", team.pending, self.d.logged)
        self.assertTrue(any("pending briefing for alpha-reviewer dropped" in line for line in self.d.logged), self.d.logged)


if __name__ == "__main__":
    unittest.main()
