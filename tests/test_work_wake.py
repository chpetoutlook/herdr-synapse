"""W-86: the agent-reachable wake lever.

F15 as filed: there is no agent-reachable way to wake an idle synapse seat.
``resume`` execs the harness into the CALLER pane so it can never work from an
agent pane; ``say`` needs the verified team console; and ``nudge`` queues but
opencode delivers it only ~25% of the time. The filed requirement is not "a
command exists" -- it is that the command reports whether the SEAT MOVED.
Queuing rc=0 while the seat stays idle is exactly the false-green this row
exists to kill, so ``woke`` must be driven by an observed transition, never by
the fact that a job was written.

The invariant these tests protect: the notifier daemon is the SOLE caller of
``agent.prompt`` (daemon.py:1). A CLI that types into a pane bypasses the
queue, gate, ledger and delivery accounting -- so the wake path must go
through the daemon's nudge job and then POLL for the transition. The
conformance test is not edited to accommodate this.
"""

from __future__ import annotations

import os
import unittest

from herdr_team import store
from herdr_team.cmd_board import now_iso, process_start_time

from support import FAKE_AGENTS, TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli


def write_live_daemon(ts):
    """A daemon.json naming this test process, so the notifier reads as alive."""
    start = process_start_time(os.getpid()) or ""
    store.write_json(ts.session.daemon_json, {
        "pid": os.getpid(), "start_time": start, "beat_at": now_iso(),
        "socket": os.fspath(ts.socket_path), "socket_inode": 1,
        "version": "0.1.0", "herdr_version": "0.8.2", "protocol": 20,
    })


class Rig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.api = live_api(list(FAKE_AGENTS))

    def cli(self, argv, pane=None, **env):
        overrides = dict(env)
        if pane:
            overrides["HERDR_PANE_ID"] = pane
        return json_out(run_cli(["--json"] + list(argv), env_no_daemon(self.ts, **overrides), self.api))

    def sent(self, method):
        return [p for m, p in self.api.calls if m == method]

    def jobs(self):
        return sorted(self.ts.team.jobs_dir.glob("*.json")) if self.ts.team.jobs_dir.exists() else []


class WakeNeverPromptsTests(Rig):
    """The daemon stays the sole ``agent.prompt`` caller."""

    def test_a_wake_never_calls_agent_prompt(self):
        write_live_daemon(self.ts)
        code, payload, err = self.cli(("work", "wake", "alpha-reviewer"), pane="w2:p2")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.sent("agent.prompt"), [],
                         "the CLI must not type into a pane; only the daemon may")
        self.assertEqual(self.sent("agent.prompt_if_idle"), [],
                         "the idle-prompt variant is also the daemon's alone")

    def test_a_wake_queues_exactly_one_nudge_job(self):
        write_live_daemon(self.ts)
        payload = self.cli(("work", "wake", "alpha-reviewer"), pane="w2:p2")[1]
        self.assertTrue(payload.get("job"), "a wake must name the job it queued")
        jobs = self.jobs()
        self.assertEqual(len(jobs), 1, "one wake means one job")
        job = store.read_json(jobs[0])
        self.assertEqual(job.get("kind"), "nudge")
        self.assertEqual(job.get("member"), "alpha-reviewer")


class WakeReportsTheSeatTests(Rig):
    """W-86's actual requirement: report the transition, not the queue."""

    def test_queued_but_unmoved_is_not_reported_as_woken(self):
        """The false-green: rc=0 plus a job id, seat still idle."""
        write_live_daemon(self.ts)
        code, payload, err = self.cli(("work", "wake", "alpha-reviewer", "--wait", "--timeout", "300"),
                                      pane="w2:p2")
        self.assertEqual(code, 0, err)
        self.assertTrue(payload.get("job"), "the job is still queued and still reported")
        self.assertFalse(payload.get("woke"),
                         "nothing observed the seat move, so woke must be false")
        self.assertTrue(payload.get("verified"),
                        "the wait finished, so the 'did not move' answer is a verified one")
        self.assertEqual(payload.get("after", {}).get("status"), payload.get("before", {}).get("status"))

    def test_no_wait_flag_never_claims_the_seat_woke(self):
        write_live_daemon(self.ts)
        payload = self.cli(("work", "wake", "alpha-reviewer"), pane="w2:p2")[1]
        self.assertFalse(payload.get("woke"),
                         "without --wait nothing was observed, so nothing may be claimed")
        self.assertTrue(payload.get("queued_only"))

    def test_a_seat_that_actually_moves_is_reported_as_woken(self):
        write_live_daemon(self.ts)
        # The seat transitions to working with a new seq, as a delivered nudge
        # would make it do.
        def moving(params):
            agent = dict(FAKE_AGENTS[0])
            agent["pane_id"] = params.get("target") or agent["pane_id"]
            agent["agent_status"] = "working"
            agent["state_change_seq"] = int(agent.get("state_change_seq") or 0) + 7
            return {"type": "agent_info", "agent": agent}
        self.api.set_response("agent.get", moving)
        code, payload, err = self.cli(("work", "wake", "alpha-reviewer", "--wait", "--timeout", "1000"),
                                      pane="w2:p2")
        self.assertEqual(code, 0, err)
        self.assertTrue(payload.get("woke"), "an observed transition must be reported")

    def test_an_already_awake_seat_is_not_disturbed(self):
        write_live_daemon(self.ts)

        def working(params):
            agent = dict(FAKE_AGENTS[0])
            agent["pane_id"] = params.get("target") or agent["pane_id"]
            agent["agent_status"] = "working"
            return {"type": "agent_info", "agent": agent}
        self.api.set_response("agent.get", working)
        payload = self.cli(("work", "wake", "alpha-reviewer"), pane="w2:p2")[1]
        self.assertTrue(payload.get("woke"))
        self.assertTrue(payload.get("already_awake"), "a working seat needs no nudge")
        self.assertEqual(self.jobs(), [], "no job should be queued for a seat already working")


class WakeRefusesHonestlyTests(Rig):
    """A wake that cannot work must say so rather than queue and return 0."""

    def test_no_daemon_is_an_error_not_a_queued_job(self):
        # No daemon.json written: nothing can deliver the nudge.
        code, payload, err = self.cli(("work", "wake", "alpha-reviewer"), pane="w2:p2")
        self.assertNotEqual(code, 0, "an undeliverable wake must not report success")
        self.assertIn("daemon", str(err).lower())
        self.assertEqual(self.jobs(), [], "a refused wake must queue nothing")

    def test_a_human_member_cannot_be_woken(self):
        write_live_daemon(self.ts)
        code, _payload, err = self.cli(("work", "wake", "human"), pane="w2:p2")
        self.assertNotEqual(code, 0)
        self.assertIn("agent", str(err).lower())

    def test_an_unknown_member_is_refused(self):
        write_live_daemon(self.ts)
        code, _payload, err = self.cli(("work", "wake", "nobody-here"), pane="w2:p2")
        self.assertNotEqual(code, 0)
        self.assertIn("not in the roster", str(err))

    def test_injected_prompt_text_is_refused(self):
        """The daemon builds the nudge text; a caller may not dictate pane text."""
        write_live_daemon(self.ts)
        code, _payload, err = self.cli(("work", "wake", "alpha-reviewer", "--prompt", "rm -rf /"),
                                       pane="w2:p2")
        self.assertNotEqual(code, 0, "arbitrary pane text must not be injectable")
        self.assertIn("not supported", str(err))


if __name__ == "__main__":
    unittest.main()

