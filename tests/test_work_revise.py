"""Tests for work revision (W-133 / W-142): record, order, bands, two-seat approval.

Run:  python -m pytest tests/test_work_revise.py -q

Pins: a proposal changes nothing; a back edge is refused with the edge named;
bands keep a chain serial and group independent items; only a party-distinct
approver unlocks apply; apply is once per revision; undo restores the recorded
prior order (including "was unranked").
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli
from test_links import set_manager

from herdr_team import work as W
from herdr_team import work_revise as R
from herdr_team.errors import HerdrTeamError


def item(work_id, deps=None, brief=None):
    return W.Item(id=work_id, title="t", requester="r", created_at="2026-12-13T00:00:00Z",
                  deps=list(deps or []), brief=dict(brief or {}))


def items_of(*rows):
    return {i.id: i for i in rows}


class ValidateTests(unittest.TestCase):
    def test_a_back_edge_is_named(self):
        its = items_of(item("W-1"), item("W-2", deps=["W-1"]))
        errors = R.validate(its, ["W-2", "W-1"])
        self.assertTrue(any("W-2 is ordered after its dependency W-1" in e for e in errors), errors)

    def test_a_missing_item_is_named(self):
        self.assertEqual(R.validate(items_of(item("W-1"), item("W-2")), ["W-1"]),
                         ["W-2 is missing from the order"])

    def test_a_cycle_is_named(self):
        its = items_of(item("W-1", deps=["W-2"]), item("W-2", deps=["W-1"]))
        errors = R.validate(its, ["W-1", "W-2"])
        self.assertTrue(any("cycle" in e for e in errors), errors)

    def test_a_valid_order_has_no_errors(self):
        its = items_of(item("W-1"), item("W-2", deps=["W-1"]))
        self.assertEqual(R.validate(its, ["W-1", "W-2"]), [])


class BandTests(unittest.TestCase):
    def test_independent_items_share_a_band_and_a_chain_does_not(self):
        its = items_of(item("W-1"), item("W-2"), item("W-3", deps=["W-1"]))
        self.assertEqual(R.bands(its, ["W-1", "W-2", "W-3"]), [["W-1", "W-2"], ["W-3"]])

    def test_a_shared_declared_path_separates(self):
        its = items_of(item("W-1", brief={"ownership": "herdr_team/work.py"}),
                       item("W-2", brief={"ownership": "herdr_team/work.py"}))
        self.assertEqual(R.bands(its, ["W-1", "W-2"]), [["W-1"], ["W-2"]])


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)

    def store(self):
        return R.RevisionStore(self.ts.team)

    def test_propose_approve_apply_undo(self):
        its = items_of(item("W-1"), item("W-2"))
        rev = R.propose(self.ts.team, its, by="lead", order=["W-2", "W-1"], rationale="why")
        self.assertEqual(rev.status, R.STATUS_PROPOSED)
        self.assertEqual(rev.order(), ["W-2", "W-1"])
        self.assertIsNone(its["W-2"].rank, "a proposal changes nothing")

        with self.assertRaises(HerdrTeamError) as caught:
            R.approve(self.store(), rev.id, by="lead")
        self.assertEqual(caught.exception.code, "approver_not_distinct")
        R.approve(self.store(), rev.id, by="other-lead")

        writes = []
        R.apply(self.store(), rev.id, by="lead", write_rank=lambda i, r: writes.append((i, r)))
        self.assertEqual(writes, [("W-2", 100), ("W-1", 200)])
        writes.clear()
        R.apply(self.store(), rev.id, by="lead", write_rank=lambda i, r: writes.append((i, r)))
        self.assertEqual(writes, [], "a second apply is a no-op")

        writes.clear()
        R.undo(self.store(), rev.id, by="lead", write_rank=lambda i, r: writes.append((i, r)))
        self.assertEqual(writes, [("W-2", None), ("W-1", None)])

    def test_apply_needs_approval(self):
        rev = R.propose(self.ts.team, items_of(item("W-1")), by="lead")
        with self.assertRaises(HerdrTeamError) as caught:
            R.apply(self.store(), rev.id, by="x", write_rank=lambda i, r: None)
        self.assertEqual(caught.exception.code, "revision_not_approved")

    def test_a_refused_order_writes_no_record(self):
        its = items_of(item("W-1"), item("W-2", deps=["W-1"]))
        with self.assertRaises(HerdrTeamError) as caught:
            R.propose(self.ts.team, its, by="lead", order=["W-2", "W-1"])
        self.assertEqual(caught.exception.code, "order_invalid")
        self.assertEqual(self.store().all(), {})


class OrderTests(unittest.TestCase):
    def test_a_revision_rank_sorts_before_aged_priority(self):
        ranked = item("W-9")
        ranked.rank = 200
        first = item("W-1")
        first.rank = 100
        plain = item("W-2")
        order = [i.id for i in W.sorted_items(items_of(ranked, plain, first))]
        self.assertEqual(order, ["W-1", "W-9", "W-2"], "ranked by rank, then the unranked by priority/id")

    def test_unranked_items_keep_the_aged_priority_order(self):
        its = items_of(item("W-2"), item("W-1"))
        self.assertEqual([i.id for i in W.sorted_items(its)], ["W-1", "W-2"])


class CliTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        set_manager(self.ts, "alpha", "alpha-reviewer")

    def cli(self, *argv, pane=None):
        overrides = {"HERDR_PANE_ID": pane} if pane else {}
        return json_out(run_cli(["--json", "--team", "alpha"] + list(argv),
                                env_no_daemon(self.ts, **overrides), live_api()))

    def add(self, title):
        code, payload, err = self.cli("work", "add", title, "--quick")
        self.assertEqual(code, 0, err)
        return payload.get("id") or (payload.get("work") or {}).get("id")

    def test_the_whole_cycle_through_the_cli(self):
        a = self.add("first")
        b = self.add("second")
        code, payload, err = self.cli("work", "revise", "propose", "--order", "{},{}".format(b, a),
                                      "--rationale", "b first")
        self.assertEqual(code, 0, err)
        rev_id = payload["revision"]["id"]
        self.assertEqual(payload["revision"]["status"], "proposed")

        code, _p, err = self.cli("work", "revise", "approve", rev_id)
        self.assertEqual((code, err["code"]), (1, "approver_not_distinct"))

        code, payload, err = self.cli("work", "revise", "approve", rev_id, pane="w2:p1")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["revision"]["approved_by"], "alpha-reviewer")

        code, payload, err = self.cli("work", "revise", "apply", rev_id)
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["revision"]["status"], "applied")

        code, payload, err = self.cli("work", "revise", "show", rev_id)
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["revision"]["after"][b], 100)
        # INV-6: apply wrote the rank and nothing else.
        code, shown, err = self.cli("work", "show", b, "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(shown["work"]["status"], "open")
        self.assertIsNone(shown["work"]["owner"])
        self.assertEqual(shown["work"]["rank"], 100)


if __name__ == "__main__":
    unittest.main()
