"""Prioritize work: the rank orders the queue, is lead-set, mirrors, never gates, ages."""
from __future__ import annotations

import unittest

from herdr_team import store
from herdr_team import work as W
from herdr_team import work_store as WS

from test_work import REVIEWER, Rig


def epoch(stamp):
    return W.store_parse_iso(stamp)


class RankLedger(unittest.TestCase):
    def test_default_is_two_and_the_json_carries_it(self):
        item = W.Item(id="W-1", title="T", requester="human", created_at="2026-12-13T00:00:00Z")
        self.assertEqual(item.priority, 2)
        self.assertEqual(item.to_json()["priority"], 2)

    def test_an_update_replays_the_rank(self):
        from support import TempState

        with TempState() as ts:
            W.append(ts.team, {"op": W.OP_CREATE, "id": "W-1", "title": "T", "by": "human",
                               "at": "2026-12-13T00:00:00Z"})
            W.append(ts.team, {"op": W.OP_UPDATE, "id": "W-1", "by": "human",
                               "at": "2026-12-13T00:01:00Z", "priority": 0})
            item = W.load(ts.team)["W-1"]
            self.assertEqual(item.priority, 0)
            self.assertEqual(W.priority_of(W.load(ts.team)["W-1"]), 0)

    def test_an_out_of_range_rank_is_refused(self):
        from support import TempState
        from herdr_team.errors import HerdrTeamError

        with TempState() as ts:
            W.append(ts.team, {"op": W.OP_CREATE, "id": "W-1", "title": "T", "by": "human",
                               "at": "2026-12-13T00:00:00Z"})
            with self.assertRaises(HerdrTeamError) as ctx:
                W.append(ts.team, {"op": W.OP_UPDATE, "id": "W-1", "by": "human",
                                   "at": "2026-12-13T00:01:00Z", "priority": 9})
            self.assertEqual(ctx.exception.code, "work_bad_priority")
            self.assertEqual(W.load(ts.team)["W-1"].priority, 2)

    def test_an_unreadable_rank_reads_as_the_default(self):
        self.assertEqual(W.priority_of({"priority": "high"}), 2)
        self.assertEqual(W.priority_of({"priority": None}), 2)
        self.assertEqual(W.priority_of({"priority": -3}), 0)
        self.assertEqual(W.priority_of({"priority": 12}), 4)


class RankOrdering(unittest.TestCase):
    def item(self, wid, priority, created="2026-12-13T00:00:00Z"):
        return W.Item(id=wid, title=wid, requester="human", created_at=created, priority=priority)

    def test_lower_rank_comes_first_then_id(self):
        items = {"W-3": self.item("W-3", 0), "W-1": self.item("W-1", 2),
                 "W-2": self.item("W-2", 1), "W-4": self.item("W-4", 1)}
        order = [i.id for i in W.sorted_items(items, now=epoch("2026-12-13T00:00:00Z"))]
        self.assertEqual(order, ["W-3", "W-2", "W-4", "W-1"])

    def test_aging_promotes_an_old_low_ranked_item(self):
        now = epoch("2026-12-13T00:00:00Z")
        old = self.item("W-9", 3, created="2026-11-01T00:00:00Z")   # 42 days -> 2 steps -> rank 1
        fresh = self.item("W-1", 2, created="2026-12-12T00:00:00Z")  # rank 2
        order = [i.id for i in W.sorted_items({"W-9": old, "W-1": fresh}, now=now)]
        self.assertEqual(order, ["W-9", "W-1"])

    def test_aging_is_capped_and_never_goes_below_zero(self):
        now = epoch("2026-12-13T00:00:00Z")
        ancient = self.item("W-9", 4, created="2020-01-01T00:00:00Z")
        self.assertEqual(W.effective_priority(ancient, now), 2, "two steps at most")
        urgent = self.item("W-8", 0, created="2020-01-01T00:00:00Z")
        self.assertEqual(W.effective_priority(urgent, now), 0)

    def test_a_missing_stamp_does_not_age(self):
        now = epoch("2026-12-13T00:00:00Z")
        bare = W.Item(id="W-9", title="x", requester="h", created_at="", priority=3)
        self.assertEqual(W.effective_priority(bare, now), 3)


class RankCli(Rig):
    def add_item(self, *extra):
        return self.ok(self.human("work", "add", "Ranked", *extra))["work"]["id"]

    def test_a_member_cannot_rank_but_a_manager_can(self):
        wid = self.add_item()
        code, _, err = self.worker("work", "update", wid, "--priority", "1")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "author_mismatch")
        doc = store.read_json(self.ts.team.team_json)
        for member in doc["members"]:
            if member["name"] == REVIEWER:
                member["manager"] = True
        store.write_json(self.ts.team.team_json, doc)
        payload = self.ok(self.reviewer("work", "update", wid, "--priority", "1"))
        self.assertEqual(payload["work"]["priority"], 1)
        shown = self.ok(self.human("work", "show", wid))["work"]
        self.assertEqual(shown["priority"], 1)

    def test_the_operator_can_rank(self):
        wid = self.add_item("--priority", "0")
        self.assertEqual(self.ok(self.human("work", "show", wid))["work"]["priority"], 0)
        payload = self.ok(self.human("work", "update", wid, "--priority", "3"))
        self.assertEqual(payload["work"]["priority"], 3)

    def test_rank_never_gates_claim(self):
        wid = self.add_item("--priority", "4")
        self.ok(self.worker("work", "claim", wid))
        shown = self.ok(self.human("work", "show", wid))["work"]
        self.assertEqual(shown["status"], "in_progress")

    def test_list_can_restore_creation_order(self):
        first = self.add_item("--priority", "4")
        second = self.add_item("--priority", "0")
        rows = self.ok(self.human("work", "list"))["work"]
        self.assertEqual([r["id"] for r in rows][:2], [second, first])
        rows = self.ok(self.human("work", "list", "--sort", "id"))["work"]
        self.assertEqual([r["id"] for r in rows][:2], [first, second])


class RankNative(unittest.TestCase):
    def test_the_update_comment_carries_the_rank(self):
        comment = WS._native_comment(
            {"op": W.OP_UPDATE, "by": "runner2", "at": "2026-12-13T00:00:00Z", "priority": 1},
            "runner2")
        self.assertIn("priority=1", comment)
        parsed = WS.parse_native_comments([{"text": comment,
                                           "created_at": "2026-12-13T00:00:00Z"}])
        self.assertEqual(parsed["priority"], 1)

    def test_the_rebuild_emits_the_rank(self):
        item = W.Item(id="W-1", title="T", requester="human", created_at="2026-12-13T00:00:00Z",
                      priority=1)
        events = WS._replay_events(item)
        ranks = [e for e in events if e.get("op") == W.OP_UPDATE and e.get("priority") == 1]
        self.assertEqual(len(ranks), 1)

    def test_the_bead_priority_is_read(self):
        self.assertEqual(WS._priority_of_bead({"priority": 0}), 0)
        self.assertEqual(WS._priority_of_bead({"priority": 4}), 4)
        self.assertEqual(WS._priority_of_bead({}), 2)
        self.assertEqual(WS._priority_of_bead({"priority": True}), 2)


if __name__ == "__main__":
    unittest.main()
