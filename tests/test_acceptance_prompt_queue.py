"""Acceptance suite: seed.md §Acceptance Criteria, rows 1-23 (bead .17).

Every row is encoded at the layer that enforces it: rows 1-8 and 21-22 through
the real CLI over ``cli.main`` (the P0 surface an operator drives), rows 9-19
through ``Daemon.tick`` over ``TempState`` (the P1 push path), row 23 as a
count of this suite, and row 20 where its behaviour actually lives - the
supervisor package's ``queue_gate`` (see
``components/system/supervisor/tests/test_queue_gate.py``,
``TestPlanActions::test_high_water_escalates_and_warns`` and
``test_dlq_growth_escalates``); the checkout-side test asserts the metric the
gate reads so the two cannot drift silently.

Three rows are encoded against what the code does, not the row's wording, and
each deviation is named in the test's docstring:

* row 7 - a non-member agent pane is refused ``not_a_member`` (exit 3), and an
  unknown ``--member`` name is refused ``member_not_found`` (exit 1);
* row 8 - amendment A-1: one store (JSONL). ``config.beads_native`` is a work-item
  setting and changes nothing about the queue, which is what "same behaviour"
  now means;
* row 16 - there is no separate "notifier fallback" in the queue path: the
  adapter's failure is recorded as ``last_error`` and retried through the queue's
  own budget, exactly as A-2 maps the adapter's result codes.

Row 14's ``attempts=1`` holds only when the requeued item is not re-claimed in
the same pass (a claim increments ``attempts``); the test arranges that by
having the member working at the sweep tick, which is the real-world case the
row describes (the member took the prompt and never acked).
"""
from __future__ import annotations

import os
import unittest

from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli
from test_prompt_queue_e2e import Rig as DaemonRig

from herdr_team import prompt_queue_jsonl as S
from herdr_team import store
from herdr_team.errors import HerdrTeamError

REVIEWER = "alpha-reviewer"   # codex, w2:p1, idle in FAKE_AGENTS
WORKER = "alpha-worker"       # claude, w2:p2, working in FAKE_AGENTS


# ---------------------------------------------------------------------------
# P0 - storage and CLI (rows 1-8)


class CliRig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)

    def cli(self, *argv, pane=None):
        overrides = {"HERDR_PANE_ID": pane} if pane else {}
        return json_out(run_cli(["--json"] + list(argv), env_no_daemon(self.ts, **overrides), live_api()))

    def as_worker(self, *argv):
        return self.cli(*argv, pane="w2:p2")

    def as_manager(self, *argv):
        return self.cli(*argv)   # no pane: the operator

    def ok(self, result):
        code, payload, err = result
        self.assertEqual(code, 0, err)
        return payload

    def items(self):
        return S.load(self.ts.team).items

    # -- a second team on disk (from test_queue_safety.CrossTeam) -----------

    def make_team(self, name, manager=False):
        from herdr_team import paths
        team = self.ts.session.team(name)
        paths.ensure_team_dirs(team)
        rows = [
            {"name": name + "-worker", "role": "worker", "kind": "claude", "terminal_id": "term_" + name,
             "pane_id": "w9:p1", "workspace_id": "w9", "tab_id": "w9:t1",
             "status": "active", "generation": 1, "joined_at": "2026-09-04T10:00:00Z",
             "manager": manager},
            {"name": "human", "role": "operator", "kind": "human", "terminal_id": None, "status": "active"},
        ]
        store.write_json(team.team_json, {
            "schema": 1, "team": name, "created_at": "2026-09-04T10:00:00Z",
            "socket": os.fspath(self.ts.socket_path), "state_dir": os.fspath(self.ts.state_root),
            "naming": "prefixed", "revision": 1,
            "charter": {"seq": 1, "text": "the other job", "refs": [], "updated_at": "2026-09-04T10:00:00Z", "updated_by": "human"},
            "members": rows,
        })
        return team


class Row01Submit(CliRig):
    def test_submit_creates_the_item_at_priority_five(self):
        payload = self.ok(self.as_worker("queue", "submit", "test", "--priority", "5"))
        self.assertEqual(payload["prompt"], "test")
        self.assertEqual(payload["priority"], 5)
        self.assertEqual(payload["original_priority"], 5)
        self.assertEqual(payload["status"], S.STATUS_PENDING)
        self.assertEqual(payload["team"], "alpha")
        self.assertEqual(payload["member"], WORKER)      # defaults to the caller's own seat
        self.assertEqual(payload["origin"], WORKER)


class Row02Status(CliRig):
    def test_status_counts_one_pending(self):
        self.ok(self.as_worker("queue", "submit", "test"))
        payload = self.ok(self.as_worker("queue", "status"))
        self.assertEqual(payload["pending"], 1)
        self.assertEqual(payload["counts"]["pending"], 1)
        self.assertEqual(payload["depth"], 1)


class Row03List(CliRig):
    def test_list_pending_json_has_one_item(self):
        item = self.ok(self.as_worker("queue", "submit", "test"))
        payload = self.ok(self.as_worker("queue", "list", "--status", "pending"))
        self.assertEqual([i["id"] for i in payload["items"]], [item["id"]])


class Row04Idempotency(CliRig):
    def test_duplicate_correlation_returns_the_existing_item(self):
        first = self.ok(self.as_worker("queue", "submit", "run", "--correlation", "k1"))
        again = self.ok(self.as_worker("queue", "submit", "run", "--correlation", "k1"))
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(len(self.items()), 1)
        ops = [e["op"] for e in S.read_events(self.ts.team)]
        self.assertEqual(ops.count(S.OP_ENQUEUE), 1)   # no second record

    def test_correlation_dedupe_does_not_cross_queue_sessions(self):
        # PRF sentinel LP-11: the key is scoped to (team, session).
        a = self.ok(self.as_worker("queue", "submit", "run", "--correlation", "k"))
        b = self.ok(self.as_worker("queue", "submit", "run", "--correlation", "k", "--queue-session", "night"))
        self.assertNotEqual(a["id"], b["id"])


class Row05Cancel(CliRig):
    def test_cancel_dead_letters_with_the_reason(self):
        item = self.ok(self.as_worker("queue", "submit", "test"))
        out = self.ok(self.as_worker("queue", "cancel", str(item["id"]), "--reason", "operator withdrew it"))
        self.assertEqual(out["status"], S.STATUS_DEAD_LETTER)
        self.assertEqual(out["last_error"], "operator withdrew it")


class Row06Echo(CliRig):
    def test_echo_marker_is_refused(self):
        code, _payload, err = self.as_worker("queue", "submit", "[herdr-team alpha-worker] go")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "echo_rejected")
        self.assertEqual(self.items(), {})


class Row07NonMember(CliRig):
    """Seed wording is ``not_a_member``; the code's two refusal paths are pinned."""

    def test_an_agent_pane_outside_the_team_is_refused(self):
        # w5:p1 hosts a codex agent that belongs to no team in this session.
        code, _payload, err = self.cli("queue", "submit", "x", pane="w5:p1")
        self.assertEqual(code, 3)
        self.assertEqual(err["code"], "not_a_member")
        self.assertEqual(self.items(), {})

    def test_an_unknown_member_target_is_refused(self):
        # The second half of the row: a submitter naming a seat that is not on
        # the roster. The code is ``member_not_found`` (exit 1), not
        # ``not_a_member`` - asserted as implemented.
        code, _payload, err = self.as_worker("queue", "submit", "x", "--member", "nobody")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "member_not_found")
        self.assertEqual(self.items(), {})


class Row08OneBackend(CliRig):
    """Amendment A-1: JSONL is the one store; ``beads_native`` does not touch the queue."""

    def test_the_queue_lands_in_jsonl_whatever_beads_native_says(self):
        doc = store.read_json(self.ts.team.team_json)
        doc.setdefault("config", {})["beads_native"] = True
        store.write_json(self.ts.team.team_json, doc)

        item = self.ok(self.as_worker("queue", "submit", "test"))
        self.assertEqual(S.load(self.ts.team).items[item["id"]]["prompt"], "test")
        self.assertTrue(S.wal_path(self.ts.team).exists())
        status = self.ok(self.as_worker("queue", "status"))
        self.assertEqual(status["pending"], 1)

        doc = store.read_json(self.ts.team.team_json)
        doc["config"]["beads_native"] = False
        store.write_json(self.ts.team.team_json, doc)
        again = self.ok(self.as_worker("queue", "list", "--status", "pending"))
        self.assertEqual([i["id"] for i in again["items"]], [item["id"]])


# ---------------------------------------------------------------------------
# P1 - daemon push (rows 9-16), driven through Daemon.tick


class DaemonRows(DaemonRig):
    def prompts(self):
        return [m for m, _p in self.api.calls if m == "agent.prompt"]


class Row09DeliverIdle(DaemonRows):
    def test_an_idle_member_receives_the_item_with_evidence(self):
        item = self.submit("review the patch", target_member=REVIEWER)
        self.tick()
        stored = self.item(item["id"])
        self.assertEqual(stored["status"], S.STATUS_DELIVERED)
        self.assertEqual(stored["delivery_evidence"]["adapter"], "daemon.deliver_line")
        self.assertEqual(stored["delivery_evidence"]["pane"], "w2:p1")
        self.assertEqual(stored["assigned_pane"], "w2:p1")
        self.assertEqual(len(self.prompts_to("w2:p1")), 1)


class Row10WorkingWaits(DaemonRows):
    def test_a_working_member_without_interrupt_gets_nothing(self):
        item = self.submit("rewrite the parser", target_member=WORKER)
        self.tick()
        self.tick()
        self.assertEqual(self.prompts_to("w2:p2"), [])
        self.assertEqual(self.status(item["id"]), S.STATUS_PENDING)


class Row11Interrupt(DaemonRows):
    def test_an_interrupt_is_typed_into_the_running_turn(self):
        item = self.submit("stop: the schema changed", target_member=WORKER, interrupt=True)
        self.tick()
        self.assertEqual(self.status(item["id"]), S.STATUS_DELIVERED)
        calls = self.prompts_to("w2:p2")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("wait", calls[0])               # in-turn text carries no wait
        evidence = self.item(item["id"])["delivery_evidence"]
        self.assertEqual(evidence["result"], "landed_working")
        self.assertEqual(evidence["note"], "typed into the running turn")

    def test_the_interrupt_cooldown_holds_like_post_interrupt(self):
        item = self.submit("stop: the schema changed", target_member=WORKER, interrupt=True)
        # The same cooldown table ``post --interrupt`` writes; the queue's sender
        # is ``origin`` (unset here, so "queue").
        self.team.interrupts_sent[("queue", WORKER)] = self.d.now_ms()
        self.tick()
        self.assertEqual(self.status(item["id"]), S.STATUS_PENDING)
        self.assertEqual(self.prompts_to("w2:p2"), [])

    def test_an_interrupt_still_obeys_echo_rejection(self):
        with self.assertRaises(HerdrTeamError) as ctx:
            self.queue().enqueue("[herdr-team alpha] nudge", target_member=WORKER, interrupt=True)
        self.assertEqual(ctx.exception.code, "echo_rejected")


class Row12OnePerMember(DaemonRows):
    def test_two_pending_items_yield_one_outstanding(self):
        first = self.submit("one", target_member=REVIEWER)
        second = self.submit("two", target_member=REVIEWER)
        self.tick()
        self.tick()
        self.assertEqual(len(self.prompts_to("w2:p1")), 1)
        statuses = [self.status(first["id"]), self.status(second["id"])]
        self.assertEqual(sorted(statuses), [S.STATUS_DELIVERED, S.STATUS_PENDING])
        self.assertEqual(self.queue().status(member=REVIEWER)["in_flight"], 0)


class Row13Priority(DaemonRows):
    def test_priority_nine_submitted_after_five_goes_first(self):
        routine = self.submit("routine", target_member=REVIEWER, priority=5)
        self.now = 1_800_000_060.0
        urgent = self.submit("urgent", target_member=REVIEWER, priority=9)
        self.tick()
        self.assertEqual(self.status(urgent["id"]), S.STATUS_DELIVERED)
        self.assertEqual(self.status(routine["id"]), S.STATUS_PENDING)


class Row14NoAckRequeued(DaemonRows):
    """PRF F-01 sentinel: a DELIVERED-but-unacked item requeues when its lease lapses."""

    def test_an_unacked_delivery_expires_and_requeues_at_attempts_one(self):
        item = self.submit("review", target_member=REVIEWER)
        self.tick()                                      # delivered, attempts = 1
        self.assertEqual(self.item(item["id"])["attempts"], 1)

        # The member took the prompt and went back to work without the turn
        # registering; at the sweep it is working, so the pass cannot re-claim.
        self.set_reviewer(status="working", seq=2)
        self.now = 1_800_000_301.0                       # past the 300 s lease
        self.tick()

        stored = self.item(item["id"])
        self.assertEqual(stored["status"], S.STATUS_PENDING)   # requeued, not lost
        self.assertEqual(stored["attempts"], 1)                # the claim is what counts
        self.assertEqual(stored["last_error"], "lease expired")
        self.assertEqual(len(self.prompts_to("w2:p1")), 1)


class Row15Exhausted(DaemonRows):
    def test_exhausted_retries_dead_letter_with_error_and_evidence(self):
        item = self.submit("review", target_member=REVIEWER, max_retries=0)
        self.tick()
        evidence = self.item(item["id"])["delivery_evidence"]
        self.assertIsNotNone(evidence)

        self.now = 1_800_000_301.0
        self.tick()
        stored = self.item(item["id"])
        self.assertEqual(stored["status"], S.STATUS_DEAD_LETTER)
        self.assertEqual(stored["last_error"], "lease expired")
        self.assertEqual(stored["delivery_evidence"], evidence)   # evidence survives
        self.assertEqual(len(self.prompts_to("w2:p1")), 1)


class Row16AdapterFails(DaemonRows):
    """No separate notifier fallback exists in the queue path (A-2): the adapter's
    failure is recorded and retried through the queue's budget."""

    def test_an_unreachable_pane_records_the_failure_and_retries(self):
        self.api.set_error("agent.prompt", "agent_not_found", "the pane is gone")
        item = self.submit("review", target_member=REVIEWER)
        self.tick()
        stored = self.item(item["id"])
        self.assertEqual(stored["status"], S.STATUS_PENDING)           # not lost
        self.assertIn("delivery failed: transient", stored["last_error"])
        self.assertIsNone(stored["delivered_at"])                      # no landing recorded
        self.assertEqual(stored["delivery_evidence"], None)


# ---------------------------------------------------------------------------
# P2/P3 - safety and supervisor (rows 17-23)


class Row17Ttl(DaemonRows):
    def test_a_pending_item_past_ttl_is_dead_lettered(self):
        item = self.submit("starve me", target_member=WORKER, ttl_s=30)
        self.now = 1_800_000_031.0
        self.tick()
        stored = self.item(item["id"])
        self.assertEqual(stored["status"], S.STATUS_DEAD_LETTER)
        self.assertEqual(stored["last_error"], "ttl expired")


class Row18Restart(DaemonRows):
    def test_a_restart_requeues_the_stale_lease_without_duplicating(self):
        item = self.submit("review", target_member=REVIEWER)
        self.tick()
        self.assertEqual(self.status(item["id"]), S.STATUS_DELIVERED)
        self.assertEqual(len(self.prompts_to("w2:p1")), 1)

        # The daemon dies here. A new process over the same state root and clock.
        self.now = 1_800_000_301.0
        from test_daemon import make_daemon
        d2, api2, clock2 = make_daemon(self.ts)
        d2.queue_now = lambda: self.now
        d2.scan_teams(force=True)
        d2.poll_agents(force=True)
        clock2.advance(1)
        d2.tick()

        stored = self.item(item["id"])
        self.assertEqual(stored["status"], S.STATUS_DELIVERED)          # re-delivered
        self.assertEqual(stored["attempts"], 2)                         # one extra claim
        second = [p for m, p in api2.calls if m == "agent.prompt" and p.get("target") == "w2:p1"]
        self.assertEqual(len(second), 1)                                # exactly one, not a fan-out


class Row19PauseResume(DaemonRows):
    def test_pause_holds_and_resume_drains(self):
        self.queue().pause()
        item = self.submit("review", target_member=REVIEWER)
        self.tick()
        self.tick()
        self.assertEqual(self.prompts_to("w2:p1"), [])
        self.assertEqual(self.status(item["id"]), S.STATUS_PENDING)

        self.queue().resume()
        self.tick()
        self.assertEqual(self.status(item["id"]), S.STATUS_DELIVERED)


class Row20SupervisorMetric(DaemonRows):
    """Row 20's warning + escalation bead is asserted in the supervisor package
    (``test_queue_gate.py``: ``test_high_water_escalates_and_warns``,
    ``test_dlq_growth_escalates``). This pins the checkout metrics that gate reads."""

    def test_status_exposes_the_depth_and_staleness_the_gate_reads(self):
        self.submit("one", target_member=WORKER)      # working member: never delivered
        self.submit("two", target_member=WORKER)
        status = self.queue().status()
        self.assertEqual(status["pending"], 2)        # depth > high_water_mark compares this
        self.assertEqual(status["depth"], 2)
        self.assertIn("dead_letter", status)
        self.assertIn("stale_delivered", status)      # PRF F-01 metric, InterfaceSpec §3
        listed = self.queue().list(status=S.STATUS_PENDING)
        self.assertEqual(len(listed), 2)


class Row21Reassign(CliRig):
    def test_reassign_changes_the_target_and_keeps_the_place(self):
        first = self.ok(self.as_worker("queue", "submit", "one", "--member", WORKER))
        second = self.ok(self.as_worker("queue", "submit", "two", "--member", WORKER))
        moved = self.ok(self.as_manager("queue", "reassign", str(second["id"]), "--member", REVIEWER))
        self.assertEqual(moved["member"], REVIEWER)
        self.assertEqual(moved["submitted_at"], second["submitted_at"])   # not re-queued
        self.assertEqual(moved["priority"], second["priority"])

        worker_items = self.ok(self.as_worker("queue", "list", "--status", "pending", "--member", WORKER))
        self.assertEqual([i["id"] for i in worker_items["items"]], [first["id"]])
        reviewer_items = self.ok(self.as_worker("queue", "list", "--status", "pending", "--member", REVIEWER))
        self.assertEqual([i["id"] for i in reviewer_items["items"]], [second["id"]])


class Row22LinkedTeam(CliRig):
    def test_submitting_into_another_team_without_a_manager_is_refused(self):
        # Links are on by default; delivery goes to the other team's manager,
        # so a team with none is still refused and nothing is routed.
        self.make_team("beta")
        code, _payload, err = self.as_worker("queue", "submit", "x", "--member", "team:beta")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "link_no_manager")
        self.assertEqual(S.load(self.ts.session.team("beta")).items, {})   # nothing routed


class Row23SuiteSize(unittest.TestCase):
    def test_the_acceptance_suite_is_at_least_twenty_tests(self):
        import test_acceptance_prompt_queue as this
        count = sum(1 for name, obj in vars(this).items()
                    if isinstance(obj, type) and issubclass(obj, unittest.TestCase)
                    for attr in vars(obj) if attr.startswith("test_"))
        self.assertGreaterEqual(count, 20)


if __name__ == "__main__":
    unittest.main()
