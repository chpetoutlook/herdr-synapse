"""PRF F-01: a delivered-but-unacked item expires exactly like an in-flight one.

The failure this pins is the crash between ``mark_delivered`` and an ack: the
prompt was typed, the member never answered, the daemon died, and on restart the
item sat DELIVERED forever because only IN_FLIGHT items were swept. The queue
state is on disk, so a restart is modelled by a second daemon over the same
``TempState`` - nothing of the first process survives in memory.
"""
from __future__ import annotations

import unittest

from support import TempState
from test_daemon import make_daemon

from herdr_team import prompt_queue_jsonl as S
from herdr_team import store
from herdr_team.prompt_queue import PromptQueue
from herdr_team.queue_ack import QueueAck
from herdr_team.queue_delivery import QueueDelivery

REVIEWER = "alpha-reviewer"
WORKER = "alpha-worker"
T0 = 1_800_000_000.0


class Rig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.d, self.api, self.clock = make_daemon(self.ts)
        self.d.scan_teams(force=True)
        self.d.poll_agents(force=True)
        self.team = self.d.teams["alpha"]

    def configure_queue(self, **cfg):
        """The team's ``config.queue``, the way a roster edit would set it."""
        doc = store.read_json(self.ts.team.team_json)
        doc.setdefault("config", {})["queue"] = dict(cfg)
        store.write_json(self.ts.team.team_json, doc)
        self.d.scan_teams(force=True)
        self.team = self.d.teams["alpha"]

    def queue(self, **kw):
        kw.setdefault("now", lambda: T0)
        return PromptQueue(self.ts.team, **kw)

    def deliver(self, item, at=T0):
        delivery = QueueDelivery(self.d, now=lambda: at)
        delivery.delivery_tick(self.team)
        self.assertEqual(self.stored(item)["status"], S.STATUS_DELIVERED)
        return delivery

    def restart(self, at):
        """A fresh daemon over the same files - the process that crashed is gone."""
        daemon, api, _clock = make_daemon(self.ts)
        daemon.scan_teams(force=True)
        daemon.poll_agents(force=True)
        return daemon, api, QueueDelivery(daemon, now=lambda: at)

    def stored(self, item):
        return S.load(self.ts.team).items[item["id"]]


class CrashBetweenDeliveryAndAck(Rig):
    def test_restart_requeues_the_stranded_item(self):
        item = self.queue().enqueue("review the patch", target_member=REVIEWER)
        self.deliver(item)
        daemon, _api, delivery = self.restart(at=T0 + 400)   # default lease is 300 s
        daemon.agents["term_r1"] = dict(daemon.agents["term_r1"], agent_status="working")
        delivery.delivery_tick(self.team)
        stored = self.stored(item)
        self.assertEqual(stored["status"], S.STATUS_PENDING)   # requeued, not stranded
        self.assertEqual(stored["last_error"], "lease expired")
        self.assertEqual(stored["attempts"], 1)                # the retry budget is preserved
        self.assertIsNone(stored["lease_expires"])
        self.assertIsNone(stored["assigned_pane"])

    def test_restart_dead_letters_once_the_budget_is_spent(self):
        self.configure_queue(lease_s=10)
        item = self.queue(lease_s=10).enqueue("review", target_member=REVIEWER, max_retries=1)
        self.deliver(item)
        _daemon, _api, delivery = self.restart(at=T0 + 11)
        delivery.delivery_tick(self.team)
        stored = self.stored(item)
        self.assertEqual(stored["status"], S.STATUS_DEAD_LETTER)
        self.assertEqual(stored["last_error"], "lease expired")

    def test_an_acked_item_is_never_requeued_after_restart(self):
        item = self.queue().enqueue("review the patch", target_member=REVIEWER)
        self.deliver(item)
        # The member acted before the crash: the ack lands, then the process dies.
        self.api.set_response("agent.get", lambda params: {
            "type": "agent_info",
            "agent": dict(self.d.agents["term_r1"],
                          state_change_seq=int(self.d.agents["term_r1"]["state_change_seq"]) + 2),
        })
        QueueAck(self.d, now=lambda: T0 + 1).ack_tick(self.team)
        self.assertEqual(self.stored(item)["status"], S.STATUS_COMPLETED)
        _daemon, api, delivery = self.restart(at=T0 + 400)
        delivery.delivery_tick(self.team)
        self.assertEqual(self.stored(item)["status"], S.STATUS_COMPLETED)
        self.assertEqual([m for m, _p in api.calls if m == "agent.prompt"], [])


class StatusSeparatesStaleness(Rig):
    def test_status_counts_stale_delivered_apart_from_stale_in_flight(self):
        q = self.queue(lease_s=10)
        delivered = q.enqueue("delivered and unacked", target_member=REVIEWER)
        q.next_for_member(REVIEWER)
        q.mark_delivered(delivered["id"], {"adapter": "test"})
        q.enqueue("claimed but unsent")
        q.next_for_member(WORKER)
        status = PromptQueue(self.ts.team, lease_s=10, now=lambda: T0 + 11).status()
        self.assertEqual(status["stale_delivered"], 1)
        self.assertEqual(status["stale_in_flight"], 1)

    def test_a_fresh_delivery_is_not_stale(self):
        q = self.queue(lease_s=300)
        item = q.enqueue("x", target_member=REVIEWER)
        q.next_for_member(REVIEWER)
        q.mark_delivered(item["id"], {"adapter": "test"})
        status = PromptQueue(self.ts.team, lease_s=300, now=lambda: T0 + 1).status()
        self.assertEqual(status["stale_delivered"], 0)
        self.assertEqual(status["delivered"], 1)


if __name__ == "__main__":
    unittest.main()
