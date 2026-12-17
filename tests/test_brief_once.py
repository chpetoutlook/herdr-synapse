"""Briefings are set once per member per session generation.

A restart storm, a hook and a reconcile, or several queued ``brief`` jobs all
converge on ``_enqueue_briefing``. Before the guard, each trigger could put a
briefing in front of the same member again (live: four jobs in three seconds,
then another landing right after an acknowledged one). Only the first trigger
for a generation may set one; an explicit ``herdr-synapse brief`` forces a
resend.
"""
from __future__ import annotations

import unittest

from herdr_team import roster, store
from support import TempState
from test_daemon import make_daemon

MEMBER = "alpha-reviewer"


class BriefOnceTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.d, self.api, self.clock = make_daemon(self.ts)
        self.d.on_connected()
        self.team = self.d.teams["alpha"]
        self.counter = 0

    def job(self, force=False):
        self.counter += 1
        obj = {
            "v": 1, "kind": "brief", "member": MEMBER, "force": force,
            "requested_by": {"name": "system", "via": "system"},
            "requested_at": "now",
        }
        store.write_json(self.ts.team.jobs_dir / "brief-{}.json".format(self.counter), obj)

    def consume(self):
        self.clock.advance(1)
        self.d.consume_jobs(self.clock() * 1000)

    def run_ticks(self, count, step=5):
        for _ in range(count):
            self.clock.advance(step)
            self.d.tick()

    def prompts(self):
        return [p for m, p in self.api.calls if m == "agent.prompt"]

    def member(self):
        return self.team.member(MEMBER)

    def test_a_storm_of_brief_jobs_produces_one_briefing(self):
        for _ in range(4):
            self.job()
        self.consume()
        self.assertEqual(self.team.pending[MEMBER].kind, "brief")
        self.assertEqual(sum("duplicate trigger dropped" in line for line in self.d.logged), 3, self.d.logged)

        self.run_ticks(10)
        self.assertEqual(len(self.prompts()), 2, self.d.logged)  # the briefing and its ACK line
        self.assertIsNotNone(self.member().get("briefed_at"))
        self.assertEqual(self.member().get("briefing_generation"), 1)

    def test_a_landed_briefing_blocks_another_trigger_in_the_same_generation(self):
        self.d._apply_changes(self.team, [(MEMBER, {"briefed_at": roster.now_iso(), "briefing_generation": 1})])
        self.d._enqueue_briefing(self.team, self.member(), self.clock() * 1000)
        self.assertNotIn(MEMBER, self.team.pending)
        self.assertTrue(any("already briefed in generation 1" in line for line in self.d.logged), self.d.logged)

    def test_a_new_generation_gets_its_own_briefing(self):
        self.d._apply_changes(self.team, [(MEMBER, {"briefed_at": roster.now_iso(), "briefing_generation": 1})])
        self.d._apply_changes(self.team, [(MEMBER, {"generation": 2})])
        self.d._enqueue_briefing(self.team, self.member(), self.clock() * 1000)
        self.assertEqual(self.team.pending[MEMBER].kind, "brief")

    def test_an_explicit_brief_job_forces_the_resend(self):
        self.d._apply_changes(self.team, [(MEMBER, {"briefed_at": roster.now_iso(), "briefing_generation": 1})])
        self.job(force=True)
        self.consume()
        self.assertEqual(self.team.pending[MEMBER].kind, "brief")


class BriefGenerationMigrationTests(unittest.TestCase):
    def test_a_legacy_briefed_member_is_treated_as_briefed_for_its_generation(self):
        # Records written before the guard carry briefed_at but no generation. They
        # must not all be re-briefed once when the daemon upgrades.
        member = roster.Member.from_json({
            "name": "x", "role": "r", "kind": "claude", "generation": 7,
            "briefed_at": "2026-12-01T10:00:00.000Z",
        })
        self.assertEqual(member.briefing_generation, 7)

    def test_a_never_briefed_member_stays_unbriefed(self):
        member = roster.Member.from_json({"name": "x", "role": "r", "kind": "claude", "generation": 3})
        self.assertIsNone(member.briefing_generation)


if __name__ == "__main__":
    unittest.main()
