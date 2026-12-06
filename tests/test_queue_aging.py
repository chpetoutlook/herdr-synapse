"""Priority aging (P3, C-AGE-01..04): starved pending items rise, originals never move.

The clock is the one the queue stamps items with, so "waited past the
threshold" is produced by advancing it, not by back-dating files.
"""
from __future__ import annotations

import unittest

from support import TempState
from test_daemon import make_daemon

from herdr_team import prompt_queue_jsonl as S
from herdr_team import store
from herdr_team.prompt_queue import PromptQueue
from herdr_team.prompt_queue_aging import AGING_DEFAULTS, QueueAging, aging_config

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
        self.now = T0

    def configure(self, **cfg):
        doc = store.read_json(self.ts.team.team_json)
        doc.setdefault("config", {})["queue"] = dict(cfg)
        store.write_json(self.ts.team.team_json, doc)
        self.d.scan_teams(force=True)
        self.team = self.d.teams["alpha"]

    def q(self, **kw):
        kw.setdefault("now", lambda: self.now)
        return PromptQueue(self.ts.team, **kw)

    def aging(self, last_run=None):
        return QueueAging(now=lambda: self.now, last_run=last_run)

    def item(self, item_id):
        return S.load(self.ts.team).items[item_id]


class AgingRaisesOnlyTheCurrentPriority(Rig):
    def test_a_starved_pending_item_ages_one_step(self):
        item = self.q().enqueue("low", target_member=REVIEWER, priority=1)
        self.now = T0 + 11 * 60
        moved = self.aging().aging_tick(self.team)
        self.assertEqual([m.item_id for m in moved], [item["id"]])
        self.assertEqual((moved[0].before, moved[0].after), (1, 2))
        stored = self.item(item["id"])
        self.assertEqual(stored["priority"], 2)
        self.assertEqual(stored["original_priority"], 1)   # INV-11

    def test_an_item_inside_the_threshold_is_left_alone(self):
        item = self.q().enqueue("new", target_member=REVIEWER, priority=1)
        self.now = T0 + 9 * 60
        self.assertEqual(self.aging().aging_tick(self.team), [])
        self.assertEqual(self.item(item["id"])["priority"], 1)

    def test_aging_stops_at_the_cap(self):
        self.configure(aging_threshold_min=0, aging_max_priority=3)
        item = self.q().enqueue("chatty", target_member=REVIEWER, priority=2)
        aging = self.aging()
        for step in range(1, 5):
            self.now = T0 + step
            aging.last_run.clear()   # skip the interval wait; the step under test is the cap
            aging.aging_tick(self.team)
        stored = self.item(item["id"])
        self.assertEqual(stored["priority"], 3)
        self.assertEqual(stored["original_priority"], 2)

    def test_aging_never_touches_in_flight_or_delivered(self):
        q = self.q()
        in_flight = q.enqueue("claimed", target_member=REVIEWER, priority=0)
        q.next_for_member(REVIEWER)   # PENDING -> IN_FLIGHT
        self.now = T0 + 3600
        self.assertEqual(self.aging().aging_tick(self.team), [])
        self.assertEqual(self.item(in_flight["id"])["status"], S.STATUS_IN_FLIGHT)
        self.assertEqual(self.item(in_flight["id"])["priority"], 0)

    def test_an_aged_item_keeps_its_original_in_status(self):
        self.q().enqueue("low", target_member=REVIEWER, priority=0)
        self.now = T0 + 11 * 60
        self.aging().aging_tick(self.team)
        status = self.q().status()
        self.assertEqual(status["by_original_priority"]["0"], 1)
        self.assertEqual(status["by_priority"]["1"], 1)

    def test_aging_is_an_audited_transition(self):
        item = self.q().enqueue("low", target_member=REVIEWER, priority=0)
        self.now = T0 + 11 * 60
        self.aging().aging_tick(self.team)
        ages = [e for e in S.read_events(self.ts.team) if e["op"] == S.OP_AGE]
        self.assertEqual(len(ages), 1)
        self.assertEqual((ages[0]["id"], ages[0]["priority"]), (item["id"], 1))


class AgingIsASeparateBackgroundTask(Rig):
    def test_the_interval_gates_the_sweep(self):
        self.q().enqueue("low", target_member=REVIEWER, priority=0)
        aging = self.aging()
        self.now = T0 + 11 * 60
        self.assertEqual(len(aging.aging_tick(self.team)), 1)
        # Within the 5-minute interval the next call is not due, even though
        # the item would still qualify.
        self.now = T0 + 12 * 60
        self.assertEqual(aging.aging_tick(self.team), [])
        self.now = T0 + 16 * 60
        self.assertEqual(len(aging.aging_tick(self.team)), 1)

    def test_disabled_aging_does_nothing(self):
        self.configure(aging_enabled=False)
        self.assertEqual(aging_config(self.team.roster)["aging_enabled"], False)
        item = self.q().enqueue("low", target_member=REVIEWER, priority=0)
        self.now = T0 + 7200
        self.assertEqual(self.aging().aging_tick(self.team), [])
        self.assertEqual(self.item(item["id"])["priority"], 0)

    def test_defaults_fill_in_and_bad_values_are_kept_sane(self):
        cfg = aging_config({})
        self.assertEqual(cfg, AGING_DEFAULTS)
        cfg = aging_config({"config": {"queue": {
            "aging_interval_min": 0, "aging_threshold_min": -4,
            "aging_max_priority": 99, "aging_enabled": "yes",
        }}})
        self.assertEqual(cfg["aging_interval_min"], 1)      # never per-tick
        self.assertEqual(cfg["aging_threshold_min"], 0)
        self.assertEqual(cfg["aging_max_priority"], 9)      # PRIORITY_MAX
        self.assertTrue(cfg["aging_enabled"])

    def test_every_session_with_pending_items_ages(self):
        other = PromptQueue(self.ts.team, session="night", now=lambda: T0)
        item = other.enqueue("low", target_member=REVIEWER, priority=0)
        self.now = T0 + 11 * 60
        moved = self.aging().aging_tick(self.team)
        self.assertEqual([m.item_id for m in moved], [item["id"]])
        self.assertEqual(self.item(item["id"])["priority"], 1)


class AgingActuallyPromotes(Rig):
    """INV-04 (F-02): aging is the exception that moves a starved item ahead.

    With 9 = most urgent, raising the current priority must move the item *up*
    the dispatch order. This is the regression that pinned an inverted sort.
    """

    def test_a_starved_item_overtakes_a_newer_arrival_at_its_original_priority(self):
        starved = self.q().enqueue("starved", target_member=REVIEWER, priority=5)
        self.now = T0 + 11 * 60
        self.aging().aging_tick(self.team)                     # 5 -> 6
        newer = self.q().enqueue("newer", target_member=REVIEWER, priority=5)
        order = [i["id"] for i in self.q().list(status=S.STATUS_PENDING)]
        self.assertEqual(order[0], starved["id"])
        self.assertEqual(self.item(starved["id"])["priority"], 6)
        self.assertEqual(self.item(newer["id"])["priority"], 5)

    def test_aging_never_outranks_a_prior_higher_priority_item(self):
        high = self.q().enqueue("high", target_member=REVIEWER, priority=9)
        low = self.q().enqueue("low", target_member=REVIEWER, priority=5)
        self.now = T0 + 11 * 60
        self.aging().aging_tick(self.team)                     # 5 -> 6, 9 stays at cap
        order = [i["id"] for i in self.q().list(status=S.STATUS_PENDING)]
        self.assertEqual(order, [high["id"], low["id"]])


if __name__ == "__main__":
    unittest.main()
