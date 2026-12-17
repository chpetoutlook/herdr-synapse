"""The daemon's no-silent-block check (W-121).

Pure unit tests with the board and blocked-list seams: no live store, no
daemon. The check reports a blocked item that has sat T with no ask, once per
item per UTC day, and never acts on it.
"""
from __future__ import annotations

import json
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from herdr_team import operator_unblock_check as C
from support import TempState

T0 = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc).timestamp()
HOUR = 3600.0


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def rec(seq, ts, op="block", item="W-1", to=("all",), frm="system", kind="system"):
    return {"seq": seq, "ts": iso(ts), "from": frm, "kind": kind, "to": list(to),
            "work": {"id": item, "op": op}}


def disp_rec(seq, ts, frm="alpha-worker"):
    return {"seq": seq, "ts": iso(ts), "from": frm, "kind": "answer",
            "to": ["human"], "text": "FINAL_DISPOSITION re W-1: converged, no dissent. Recommended: proceed."}


class Team:
    def __init__(self, ts, enabled):
        self.name = "alpha"
        self.paths = ts.team
        self.roster = {"config": {"operator_unblock": {"enabled": enabled}}}

    def manager_names(self):
        return ["alpha-reviewer"]


class NoSilentBlockTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.said = []

    def run_check(self, records, blocked=("W-1",), enabled=True, now=T0 + 3 * HOUR, blocked_item=None):
        items = [blocked_item] if blocked_item is not None else [SimpleNamespace(id=b) for b in blocked]
        return C.check_team(
            Team(self.ts, enabled),
            append_system=lambda *a: self.said.append(a),
            now=now, records=records,
            blocked=items)

    def test_a_team_that_has_not_adopted_the_protocol_sees_nothing(self):
        self.assertEqual(self.run_check([rec(1, T0)], enabled=False), [])

    def test_a_long_block_with_no_ask_is_reported_once(self):
        self.assertEqual(self.run_check([rec(1, T0)]), ["W-1"])
        event, text, to = self.said[0][1], self.said[0][2], self.said[0][3]
        self.assertEqual(event, "operator_ask_missing")
        self.assertIn("W-1", text)
        self.assertIn("human", to)
        self.assertIn("alpha-reviewer", to)

    def test_the_same_item_is_not_reported_twice_in_one_day(self):
        self.assertEqual(self.run_check([rec(1, T0)]), ["W-1"])
        self.assertEqual(self.run_check([rec(1, T0)]), [])

    def test_an_ask_to_the_operator_closes_the_finding(self):
        records = [rec(1, T0), rec(2, T0 + 60, op="note", to=("human",), frm="alpha-worker", kind="question")]
        self.assertEqual(self.run_check(records), [])

    def test_a_packet_closes_the_finding(self):
        records = [rec(1, T0), rec(2, T0 + 60, op="packet", frm="alpha-worker", kind="note")]
        self.assertEqual(self.run_check(records), [])

    def test_a_recent_block_is_not_reported_yet(self):
        self.assertEqual(self.run_check([rec(1, T0)], now=T0 + HOUR), [])

    def test_the_finding_returns_the_next_day(self):
        self.assertEqual(self.run_check([rec(1, T0)]), ["W-1"])
        self.assertEqual(self.run_check([rec(1, T0)], now=T0 + 27 * HOUR), ["W-1"])

    def test_an_item_with_no_block_record_is_skipped(self):
        self.assertEqual(self.run_check([]), [])

    def test_metrics_are_written_and_move(self):
        """W-128: the counters exist every pass, and the re-affirmation meter moves."""
        self.run_check([rec(1, T0)])
        path = self.ts.team.notifier_dir / C.METRICS_NAME
        first = json.loads(path.read_text(encoding="utf-8"))
        for key in ("blocked_items", "with_ask", "with_packet", "duplicate_block_rulings",
                    "reported_this_pass", "updated"):
            self.assertIn(key, first)
        self.assertEqual(first["blocked_items"], 1)
        self.assertEqual(first["reported_this_pass"], 1)
        # a packet note + a block ruling after it: the meter counts the re-affirmation
        item = SimpleNamespace(
            id="W-1",
            notes=[{"at": "2026-12-12T12:10:00Z", "text": '{"v": 2, "item": "W-1"}'}],
            rulings=[{"at": "2026-12-12T12:20:00Z", "status": "blocked"}])
        self.run_check([rec(1, T0)], blocked_item=item)
        second = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(second["with_packet"], 1)
        self.assertEqual(second["duplicate_block_rulings"], 1)


    def test_an_old_unanswered_disposition_is_reported_once(self):
        self.assertEqual(self.run_check([disp_rec(7, T0)], blocked=()), [])
        self.assertEqual(len(self.said), 1)
        event, text, to = self.said[0][1], self.said[0][2], self.said[0][3]
        self.assertEqual(event, "disposition_unanswered")
        self.assertIn("human", to)
        self.assertIn("alpha-reviewer", to)
        self.run_check([disp_rec(7, T0)], blocked=())
        self.assertEqual(len(self.said), 1, "same disposition, same day: still one")

    def test_a_human_action_closes_the_disposition(self):
        human = {"seq": 8, "ts": iso(T0 + HOUR), "from": "human", "kind": "note",
                 "to": ["all"], "reply_to": 7, "text": "yes, proceed with #7"}
        self.assertEqual(self.run_check([disp_rec(7, T0), human], blocked=()), [])
        self.assertEqual(self.said, [])

    def test_an_unrelated_human_post_does_not_close_the_disposition(self):
        human = {"seq": 8, "ts": iso(T0 + HOUR), "from": "human", "kind": "note",
                 "to": ["all"], "text": "seen, holding"}
        self.run_check([disp_rec(7, T0), human], blocked=())
        self.assertEqual([s[1] for s in self.said], ["disposition_unanswered"])

    def test_an_auto_reply_record_is_not_a_human_action(self):
        auto = {"seq": 8, "ts": iso(T0 + HOUR), "from": "human", "kind": "answer",
                "to": ["alpha-worker"], "reply_to": 7,
                "origin": {"via": "schedule", "verified": True, "schedule": "auto-reply"},
                "text": "AUTO-REPLY (operator): your message #7 received"}
        self.run_check([disp_rec(7, T0), auto], blocked=())
        self.assertEqual([s[1] for s in self.said], ["disposition_unanswered"])

    def test_a_recent_disposition_is_not_reported_yet(self):
        self.assertEqual(self.run_check([disp_rec(7, T0)], blocked=(), now=T0 + HOUR), [])
        self.assertEqual(self.said, [])

    def test_an_ordinary_human_post_is_not_a_disposition(self):
        plain = {"seq": 9, "ts": iso(T0), "from": "alpha-worker", "kind": "note",
                 "to": ["human"], "text": "status update, nothing needed"}
        self.assertEqual(self.run_check([plain], blocked=()), [])
        self.assertEqual(self.said, [])

    def test_the_disposition_finding_returns_the_next_day(self):
        self.run_check([disp_rec(7, T0)], blocked=())
        self.run_check([disp_rec(7, T0)], blocked=(), now=T0 + 27 * HOUR)
        self.assertEqual(len([s for s in self.said if s[1] == "disposition_unanswered"]), 2)

    def test_production_blocked_load_uses_paths(self):
        """blocked=None must load through team.paths (work.py needs .root)."""
        from herdr_team import work_store as _WS
        seen = {}

        class FakeStore:
            def blocked(self, team_arg):
                seen["root"] = team_arg.root
                return [SimpleNamespace(id="W-1")]

        orig = _WS.get_store
        _WS.get_store = lambda team: FakeStore()
        try:
            out = C.check_team(Team(self.ts, True),
                               append_system=lambda *a: self.said.append(a),
                               now=T0 + 3 * HOUR,
                               records=[rec(1, T0)], blocked=None)
        finally:
            _WS.get_store = orig
        self.assertEqual(out, ["W-1"])
        self.assertEqual(seen["root"], self.ts.team.root)

    def test_disposition_scan_survives_a_broken_work_store(self):
        """A blocked-load failure must not silence the disposition branch."""
        from herdr_team import work_store as _WS

        class BrokenStore:
            def blocked(self, team_arg):
                raise RuntimeError("store down")

        orig = _WS.get_store
        _WS.get_store = lambda team: BrokenStore()
        try:
            C.check_team(Team(self.ts, True),
                         append_system=lambda *a: self.said.append(a),
                         now=T0 + 3 * HOUR,
                         records=[disp_rec(7, T0)], blocked=None)
        finally:
            _WS.get_store = orig
        self.assertEqual([s[1] for s in self.said], ["disposition_unanswered"])

    def test_a_disposition_older_than_the_window_is_not_reported(self):
        """Only recent dispositions are catch candidates (no history flood)."""
        self.assertEqual(self.run_check([disp_rec(7, T0)], blocked=(), now=T0 + 72 * HOUR), [])
        self.assertEqual(self.said, [])

    def test_an_archived_unanswered_disposition_is_reported(self):
        """Production path: a disposition rotated into archive/ is still caught."""
        from herdr_team import store as _store
        _store.BoardStore(self.ts.team).append(rec(1, T0, op="note", frm="alpha-worker", kind="note"))
        arch = self.ts.team.root / "archive"
        arch.mkdir(parents=True, exist_ok=True)
        (arch / "board.1-100.jsonl").write_text(
            json.dumps(disp_rec(7, T0)) + "\n", encoding="utf-8")
        C.check_team(Team(self.ts, True),
                     append_system=lambda *a: self.said.append(a),
                     now=T0 + 3 * HOUR, records=None, blocked=[])
        self.assertEqual([s[1] for s in self.said], ["disposition_unanswered"])



class ItemTypeMetricsTests(unittest.TestCase):
    """W-227: the four item_type formulas are computed from the ledger."""

    def test_the_four_counters(self):
        from datetime import datetime, timezone
        from herdr_team import work as W

        now = datetime(2026, 12, 14, tzinfo=timezone.utc).timestamp()
        old = "2026-12-01T00:00:00Z"       # 13 days old
        fresh = "2026-12-13T00:00:00Z"     # 1 day old
        items = [
            W.Item(id="W-1", title="t", requester="r", created_at=old, task_type="build"),
            W.Item(id="W-2", title="t", requester="r", created_at=fresh, task_type="build"),
            W.Item(id="W-3", title="t", requester="r", created_at=fresh, task_type="fix",
                   fill={"by": "role", "roles": ["builder"]},
                   attempts=[W.Attempt(n=2, owner="b1", gen=1, claimed_at=fresh)]),
            W.Item(id="W-4", title="t", requester="r", created_at=fresh, task_type="fix",
                   fill={"by": "role", "roles": ["builder"]},
                   attempts=[W.Attempt(n=1, owner="l1", gen=1, claimed_at=fresh)]),
        ]
        m = C.compute_item_type_metrics(items, [{"name": "b1", "role": "builder"},
                                                {"name": "l1", "role": "lead"}], now)
        self.assertEqual(sorted(m["unclaimed_age_by_type"]), ["build"])       # only unclaimed items
        self.assertEqual(m["starvation_by_type"], {"build": 1})               # > 7 days
        self.assertEqual(m["role_match_claims"], 0.5)                          # 1 of 2 matched
        self.assertEqual(m["reopens_per_claimer"], {"b1": 1})                  # attempt n>1

if __name__ == "__main__":
    unittest.main()
