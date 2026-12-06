"""End-to-end: the daemon's own tick drains the prompt queue (bead .16).

These tests drive only the public seams - ``PromptQueue`` for submits and reads,
and ``Daemon.tick`` for everything else - so what they pin is the wiring, not the
components' internals: one ``queue`` phase per tick, delivery before ack, the
idle gate, the per-member cap, C-ORD-01 ordering, lease retry, and the adapter's
own result codes turning into queue evidence (A-2).

The daemon's monotonic ``clock`` (a ``FakeClock`` starting at 1000 s) drives the
tick intervals; the queue's wall clock is the separate ``queue_now`` hook, which
leases, TTLs, aging and retention are stamped from. The two are deliberately
different clocks, as they are in production.

The server-side agent rows are programmable per test (``set_reviewer``), so a
"turn finished" observation is what the daemon's ack evidence reads, and nothing
in the test fabricates a completion (INV-06).
"""
from __future__ import annotations

import json
import unittest

from support import FAKE_AGENTS, FakeError, TempState
from test_daemon import make_daemon

from herdr_team import prompt_queue_jsonl as S
from herdr_team import store
from herdr_team.prompt_queue import PromptQueue
from herdr_team.queue_webhook import SIGNATURE_HEADER

REVIEWER = "alpha-reviewer"   # codex, w2:p1, idle in FAKE_AGENTS
WORKER = "alpha-worker"       # claude, w2:p2, working in FAKE_AGENTS

#: The queue's wall clock; per-test offsets move it.
T0 = 1_800_000_000.0


def _row_for(rows, params):
    target = params.get("target")
    for row in rows:
        if target in (row["pane_id"], row["name"]):
            return row
    raise FakeError("agent_not_found", "agent target {} not found".format(target))


def _agent_info(rows, params):
    """``agent.get`` over a test's own agent rows (the fake's static table is too coarse)."""
    return {"type": "agent_info", "agent": dict(_row_for(rows, params))}


def _prompted(rows, params):
    """The server's post-prompt snapshot: the turn started, the sequence advanced.

    Derived from the same rows ``agent.list`` reports, so a delivery's recorded
    baseline and the next poll's observation come from one state, not two.
    """
    row = dict(_row_for(rows, params))
    row["agent_status"] = "working"
    row["state_change_seq"] = int(row.get("state_change_seq") or 0) + 1
    return {"type": "agent_prompted", "agent": row}


class Rig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.d, self.api, self.clock = make_daemon(self.ts)
        self.now = T0
        # The daemon's queue components read this hook, so one assignment moves
        # every lease, TTL and retention window.
        self.d.queue_now = lambda: self.now
        self.d.scan_teams(force=True)
        self.d.poll_agents(force=True)
        self.team = self.d.teams["alpha"]

    # -- harness ---------------------------------------------------------

    def queue(self, **kw):
        kw.setdefault("now", lambda: self.now)
        return PromptQueue(self.ts.team, **kw)

    def submit(self, prompt, **kw):
        return self.queue().enqueue(prompt, **kw)

    def item(self, item_id):
        return S.load(self.ts.team).items[int(item_id)]

    def status(self, item_id):
        return self.item(item_id)["status"]

    def prompts_to(self, pane):
        return [p for m, p in self.api.calls if m == "agent.prompt" and p.get("target") == pane]

    def configure_queue(self, **cfg):
        doc = store.read_json(self.ts.team.team_json)
        doc.setdefault("config", {})["queue"] = dict(cfg)
        store.write_json(self.ts.team.team_json, doc)
        self.d.scan_teams(force=True)
        self.team = self.d.teams["alpha"]

    def set_reviewer(self, status="idle", seq=1):
        """What the server reports for the reviewer's terminal on the next poll/read."""
        rows = []
        for row in FAKE_AGENTS:
            row = dict(row)
            if row["terminal_id"] == "term_r1":
                row["agent_status"] = status
                row["state_change_seq"] = seq
            rows.append(row)
        self.api.set_response("agent.list", {"type": "agent_list", "agents": rows})
        self.api.set_response("agent.get", lambda params: _agent_info(rows, params))
        self.api.set_response("agent.prompt", lambda params: _prompted(rows, params))

    def complete_reviewer_turn(self):
        """The reviewer's next observed state is a finished turn, past the landing's seq."""
        self.set_reviewer(status="done", seq=3)

    def tick(self):
        self.clock.advance(1)
        self.d.tick()


class IdleMemberEndToEnd(Rig):
    """seed.md acceptance rows 1-5: submit -> status -> deliver -> ack -> complete."""

    def test_submit_deliver_ack_complete(self):
        item = self.submit("review the patch", target_member=REVIEWER)
        self.assertEqual(self.status(item["id"]), S.STATUS_PENDING)

        self.tick()   # delivery only: the text reached the pane
        self.assertEqual(self.status(item["id"]), S.STATUS_DELIVERED)
        evidence = self.item(item["id"])["delivery_evidence"]
        self.assertEqual(evidence["adapter"], "daemon.deliver_line")
        self.assertEqual(evidence["pane"], "w2:p1")
        self.assertEqual(len(self.prompts_to("w2:p1")), 1)

        self.tick()   # nothing observed yet: delivered is not completed (C-DEL-04)
        self.assertEqual(self.status(item["id"]), S.STATUS_DELIVERED)

        self.complete_reviewer_turn()
        self.tick()   # the observed seq advance completes it (A-3b)
        stored = self.item(item["id"])
        self.assertEqual(stored["status"], S.STATUS_COMPLETED)
        self.assertIsNotNone(stored["completed_at"])
        self.assertEqual(len(self.prompts_to("w2:p1")), 1)   # completion typed nothing

        self.assertEqual(self.d.counters["phase_errors"], 0, self.d.logged)

    def test_no_ack_waiver_completes_through_the_tick(self):
        item = self.submit("fire and forget", target_member=REVIEWER, requires_ack=False)
        self.tick()   # deliver ...
        self.tick()   # ... then the waiver completes it, no observed advance needed
        self.assertEqual(self.status(item["id"]), S.STATUS_COMPLETED)


class WorkingMemberIsLeftAlone(Rig):
    """InterfaceSpec §5: offer an item only to an idle/done member."""

    def test_a_working_member_receives_nothing_and_keeps_the_item_pending(self):
        item = self.submit("rewrite the parser", target_member=WORKER)
        self.tick()
        self.tick()
        self.assertEqual(self.prompts_to("w2:p2"), [])
        self.assertEqual(self.status(item["id"]), S.STATUS_PENDING)

    def test_an_interrupt_item_reaches_the_working_member(self):
        item = self.submit("stop: the schema changed", target_member=WORKER, interrupt=True)
        self.tick()
        self.assertEqual(self.status(item["id"]), S.STATUS_DELIVERED)
        calls = self.prompts_to("w2:p2")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("wait", calls[0])   # an in-turn line is typed without a wait


class DispatchOrder(Rig):
    def test_one_item_per_member_across_ticks(self):
        first = self.submit("one", target_member=REVIEWER)
        second = self.submit("two", target_member=REVIEWER)
        self.tick()
        self.tick()
        self.assertEqual(len(self.prompts_to("w2:p1")), 1)          # INV-02 cap 1
        self.assertEqual(self.status(first["id"]), S.STATUS_DELIVERED)
        self.assertEqual(self.status(second["id"]), S.STATUS_PENDING)

    def test_an_urgent_item_submitted_later_goes_first(self):
        """seed.md row 13: priority 9 submitted after priority 5 is delivered first."""
        routine = self.submit("routine", target_member=REVIEWER, priority=5)
        self.now = T0 + 60
        urgent = self.submit("urgent", target_member=REVIEWER, priority=9)
        self.tick()
        self.assertEqual(self.status(urgent["id"]), S.STATUS_DELIVERED)
        self.assertEqual(self.status(routine["id"]), S.STATUS_PENDING)
        self.complete_reviewer_turn()
        self.tick()   # acks the urgent item
        self.tick()   # the freed slot hands out the routine item
        self.assertEqual(self.status(routine["id"]), S.STATUS_DELIVERED)


class Configuration(Rig):
    def test_config_queue_disabled_stops_the_drain(self):
        self.configure_queue(enabled=False)
        item = self.submit("review the patch", target_member=REVIEWER)
        self.tick()
        self.assertEqual(self.prompts_to("w2:p1"), [])
        self.assertEqual(self.status(item["id"]), S.STATUS_PENDING)

    def test_two_ticks_do_not_deliver_the_same_item_twice(self):
        self.submit("review", target_member=REVIEWER)
        self.tick()
        self.tick()
        self.assertEqual(len(self.prompts_to("w2:p1")), 1)


class LeaseAndRetries(Rig):
    def test_an_unacked_delivery_expires_and_is_delivered_again(self):
        item = self.submit("review", target_member=REVIEWER)
        self.tick()
        self.assertEqual(self.status(item["id"]), S.STATUS_DELIVERED)
        self.now = T0 + 301          # default lease 300 s
        self.tick()
        stored = self.item(item["id"])
        self.assertEqual(stored["status"], S.STATUS_DELIVERED)
        self.assertEqual(stored["attempts"], 2)
        self.assertEqual(len(self.prompts_to("w2:p1")), 2)

    def test_exhausted_retries_dead_letter_through_the_tick(self):
        item = self.submit("review", target_member=REVIEWER, max_retries=0)
        self.tick()
        self.now = T0 + 301
        self.tick()
        stored = self.item(item["id"])
        self.assertEqual(stored["status"], S.STATUS_DEAD_LETTER)
        self.assertEqual(stored["last_error"], "lease expired")
        self.assertEqual(len(self.prompts_to("w2:p1")), 1)

    def test_an_adapter_refusal_requeues_through_the_budget(self):
        self.api.set_error("agent.prompt", "agent_blocked", "the agent is showing a dialog")
        item = self.submit("review", target_member=REVIEWER)
        self.tick()
        stored = self.item(item["id"])
        self.assertEqual(stored["status"], S.STATUS_PENDING)          # retried, not lost
        self.assertIn("delivery failed: refused", stored["last_error"])

    def test_a_wrong_occupant_is_dead_lettered_not_retried(self):
        # The pane now hosts a different terminal. Mutated directly (not through a
        # poll) so no reconcile pass adopts the stranger before the queue sees it.
        self.d.agents["term_r1"] = dict(self.d.agents["term_r1"], terminal_id="term_impostor")
        item = self.submit("review", target_member=REVIEWER)
        self.tick()
        stored = self.item(item["id"])
        self.assertEqual(stored["status"], S.STATUS_DEAD_LETTER)
        self.assertIn("wrong_occupant", stored["last_error"])
        self.assertEqual(self.prompts_to("w2:p1"), [])                # nothing was typed


class BackgroundTasks(Rig):
    """Aging, retention and the webhook run off the same tick (their own cadences)."""

    def test_a_starved_item_ages_while_a_working_member_holds_it_up(self):
        item = self.submit("rewrite the parser", target_member=WORKER, priority=5)
        self.now = T0 + 11 * 60
        self.tick()
        stored = self.item(item["id"])
        self.assertEqual(stored["status"], S.STATUS_PENDING)
        self.assertEqual(stored["priority"], 6)                       # 5 -> 6
        self.assertEqual(stored["original_priority"], 5)              # INV-11

    def test_completed_items_archive_after_the_retention_window(self):
        self.configure_queue(completed_ttl_days=1)
        item = self.submit("review", target_member=REVIEWER)
        self.tick()
        self.complete_reviewer_turn()
        self.tick()
        self.assertEqual(self.status(item["id"]), S.STATUS_COMPLETED)
        self.now = T0 + 2 * 86400
        self.tick()
        self.assertEqual(self.status(item["id"]), S.STATUS_ARCHIVED)
        self.assertEqual(self.queue().list(), [])

    def test_a_completion_reaches_the_webhook_without_the_prompt(self):
        self.configure_queue(webhook_url="http://hook.invalid/queue", webhook_secret="s3cret")
        sent = []
        self.d.queue_webhook._sender = lambda url, body, headers, timeout: sent.append((url, body, headers))
        item = self.submit("review the private draft", target_member=REVIEWER)
        self.tick()
        self.complete_reviewer_turn()
        self.tick()
        self.assertTrue(self.d.queue_webhook.drain(2.0), self.d.queue_webhook.errors)
        self.assertEqual(len(sent), 1)
        url, body, headers = sent[0]
        self.assertEqual(url, "http://hook.invalid/queue")
        payload = json.loads(body.decode("utf-8"))
        self.assertEqual((payload["id"], payload["status"]), (item["id"], S.STATUS_COMPLETED))
        self.assertNotIn("prompt", payload)                            # C-WHB-02
        self.assertNotIn("private draft", body.decode("utf-8"))
        self.assertTrue(headers[SIGNATURE_HEADER].startswith("sha256="))   # C-WHB-01


if __name__ == "__main__":
    unittest.main()
