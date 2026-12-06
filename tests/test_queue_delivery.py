"""QueueDelivery (P1): the daemon pushes queued prompts, mapped to queue evidence (A-2).

Each test drives ``QueueDelivery`` against a real ``Daemon`` over ``TempState``
with the shared fake Herdr API, so the delivery primitive under test is the
daemon's own ``deliver_line`` (an ``agent.prompt`` JSON-RPC call), not a stub.
"""
from __future__ import annotations

import unittest

from support import TempState
from test_daemon import make_daemon

from herdr_team import prompt_queue_jsonl as S
from herdr_team.prompt_queue import PromptQueue
from herdr_team.queue_delivery import DELIVERED_RESULTS, QueueDelivery, queue_for, queued_sessions

REVIEWER = "alpha-reviewer"   # codex, w2:p1, idle in FAKE_AGENTS
WORKER = "alpha-worker"       # claude, w2:p2, working in FAKE_AGENTS


class Rig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.d, self.api, self.clock = make_daemon(self.ts)
        self.d.scan_teams(force=True)
        self.d.poll_agents(force=True)
        self.team = self.d.teams["alpha"]
        self.delivery = QueueDelivery(self.d, now=lambda: 1_800_000_000.0)

    def queue(self, **kw):
        return PromptQueue(self.ts.team, now=lambda: 1_800_000_000.0, **kw)

    def prompts(self):
        return [m for m, _p in self.api.calls if m == "agent.prompt"]

    def state(self):
        return S.load(self.ts.team)


class Selection(Rig):
    def test_an_idle_member_receives_one_prompt(self):
        item = self.queue().enqueue("review the patch", target_member=REVIEWER)
        results = self.delivery.delivery_tick(self.team)
        mine = [r for r in results if r.item_id == item["id"]]
        self.assertEqual(len(mine), 1)
        self.assertTrue(mine[0].delivered)
        self.assertIn(mine[0].result, DELIVERED_RESULTS)
        self.assertEqual(len(self.prompts()), 1)
        self.assertEqual(self.state().items[item["id"]]["status"], S.STATUS_DELIVERED)
        evidence = self.state().items[item["id"]]["delivery_evidence"]
        self.assertEqual(evidence["adapter"], "daemon.deliver_line")
        self.assertEqual(evidence["pane"], "w2:p1")

    def test_a_working_member_without_interrupt_is_skipped(self):
        item = self.queue().enqueue("review the patch", target_member=WORKER)
        self.delivery.delivery_tick(self.team)
        self.assertNotIn(("agent.prompt", {"target": "w2:p2", "text": "review the patch"}), self.api.calls)
        self.assertEqual(self.prompts(), [])
        # It was not claimed, so it is still pending for a later pass.
        self.assertEqual(self.state().items[item["id"]]["status"], S.STATUS_PENDING)

    def test_cap_one_holds_across_ticks(self):
        first = self.queue().enqueue("one", target_member=REVIEWER)
        second = self.queue().enqueue("two", target_member=REVIEWER)
        self.delivery.delivery_tick(self.team)
        # The member already holds a delivered item: the second is not pushed.
        self.delivery.delivery_tick(self.team)
        self.assertEqual(len(self.prompts()), 1)
        self.assertEqual(self.state().items[first["id"]]["status"], S.STATUS_DELIVERED)
        self.assertEqual(self.state().items[second["id"]]["status"], S.STATUS_PENDING)

    def test_a_member_with_no_live_agent_is_skipped(self):
        self.d.agents.pop("term_r1", None)
        self.api.set_error("agent.get", "agent_not_found", "gone")
        item = self.queue().enqueue("review", target_member=REVIEWER)
        self.delivery.delivery_tick(self.team)
        self.assertEqual(self.state().items[item["id"]]["status"], S.STATUS_PENDING)


class Interrupt(Rig):
    def test_interrupt_into_a_working_turn_when_kind_allows(self):
        item = self.queue().enqueue("stop and reread", target_member=WORKER, interrupt=True)
        results = self.delivery.delivery_tick(self.team)
        mine = [r for r in results if r.item_id == item["id"]]
        self.assertEqual(len(mine), 1)
        self.assertTrue(mine[0].delivered)
        self.assertEqual(self.state().items[item["id"]]["status"], S.STATUS_DELIVERED)

    def test_interrupt_respects_the_cooldown(self):
        item = self.queue().enqueue("stop and reread", target_member=WORKER, interrupt=True, origin="alpha-reviewer")
        self.team.interrupts_sent[("alpha-reviewer", WORKER)] = self.d.now_ms()
        results = self.delivery.delivery_tick(self.team)
        self.assertEqual([r for r in results if r.item_id == item["id"]], [])
        self.assertEqual(self.state().items[item["id"]]["status"], S.STATUS_PENDING)


class FailClosed(Rig):
    def test_wrong_occupant_is_dead_lettered_not_retried(self):
        item = self.queue().enqueue("review", target_member=REVIEWER)
        # The pane now hosts a different terminal: the roster no longer matches.
        self.d.agents["term_r1"] = dict(self.d.agents["term_r1"], terminal_id="term_impostor")
        gone = self.delivery.push(self.team, self.team.member(REVIEWER), self.queue().get(item["id"]))
        self.assertFalse(gone.delivered)
        self.assertEqual(gone.result, "wrong_occupant")
        item = self.state().items[item["id"]]
        self.assertEqual(item["status"], S.STATUS_DEAD_LETTER)
        self.assertIn("wrong_occupant", item["last_error"])

    def test_transient_failure_requeues_through_the_budget(self):
        item = self.queue().enqueue("review", target_member=REVIEWER)

        def stalled(_params):
            from support import FakeError
            raise FakeError("agent_prompt_stalled", "prompt line not clear")

        self.api.set_response("agent.prompt", stalled)
        self.delivery.delivery_tick(self.team)
        item = self.state().items[item["id"]]
        self.assertEqual(item["status"], S.STATUS_PENDING)   # retried, not lost
        self.assertIn("delivery failed", item["last_error"])


class LeaseSweep(Rig):
    def test_the_sweep_runs_before_selection(self):
        # A delivered-but-unacked item whose lease passed (F-01) is requeued, and
        # the same pass may then deliver it again.
        q = self.queue(lease_s=0)
        item = q.enqueue("review", target_member=REVIEWER, max_retries=3)
        q.next_for_member(REVIEWER)
        q.mark_delivered(item["id"], {"adapter": "test"})
        self.assertEqual(self.state().items[item["id"]]["status"], S.STATUS_DELIVERED)
        # A later clock: lease_s=0 means it expired the moment it was delivered.
        later = QueueDelivery(self.d, now=lambda: 1_800_000_100.0)
        later.delivery_tick(self.team)
        item = self.state().items[item["id"]]
        # Requeued by the sweep and re-delivered in the same pass.
        self.assertEqual(item["status"], S.STATUS_DELIVERED)
        self.assertEqual(item["attempts"], 2)


class Sessions(Rig):
    def test_every_queue_session_present_is_delivered(self):
        other = PromptQueue(self.ts.team, session="night", now=lambda: 1_800_000_000.0)
        item = other.enqueue("review", target_member=REVIEWER)
        self.assertEqual(queued_sessions(self.ts.team), ["default", "night"])
        self.delivery.delivery_tick(self.team)
        self.assertEqual(self.state().items[item["id"]]["status"], S.STATUS_DELIVERED)

    def test_queue_for_applies_team_config(self):
        from herdr_team import store
        doc = store.read_json(self.ts.team.team_json)
        doc.setdefault("config", {})["queue"] = {"lease_s": 42, "ttl_s": 60, "max_retries": 1}
        q = queue_for(self.ts.team, doc)
        self.assertEqual((q.lease_s, q.ttl_s, q.max_retries), (42, 60, 1))


if __name__ == "__main__":
    unittest.main()
