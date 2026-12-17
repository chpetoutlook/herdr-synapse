"""MCD L4: the scheduler (W-299)."""
import unittest

from herdr_team.mcd import scheduler as S


def state():
    return {"nodes": {"a": {"id": "a", "type": "task", "props": {"scope": ["/x"], "layer": "SUB"}},
                      "b": {"id": "b", "type": "task", "props": {"scope": ["/x/sub"], "layer": "FU"}},
                      "c": {"id": "c", "type": "task", "props": {"scope": ["/y"], "layer": "EN"}},
                      "d": {"id": "d", "type": "task", "props": {"scope": ["/z"], "layer": "APX"}}},
            "edges": [{"from": "b", "to": "a", "type": "needs"}, {"from": "c", "to": "b", "type": "needs"},
                      {"from": "d", "to": "c", "type": "needs"}],
            "status": {}}


class SchedulerTests(unittest.TestCase):
    def test_readiness_respects_needs(self):
        st = state()
        self.assertEqual(S.ready_set(st), ["a"])
        st["status"]["a"] = "done"
        self.assertEqual(S.ready_set(st), ["b"])

    def test_a_cancelled_dependency_is_closed(self):
        st = state()
        st["status"]["a"] = "cancelled"
        self.assertEqual(S.ready_set(st), ["b"])

    def test_load_ranks_the_root_highest(self):
        loads = S.load_scores(state())
        self.assertEqual(loads["a"], 3)
        self.assertEqual(loads["d"], 0)

    def test_the_batch_is_conflict_aware_and_wip_bounded(self):
        st = state()
        st["status"] = {"b": "done", "c": "done"}  # now a and d are ready
        out = S.dispatch_batch(st, wip=5)
        ids = [r["id"] for r in out["batch"]]
        self.assertEqual(ids, ["a", "d"])  # a has the load; d is disjoint
        out = S.dispatch_batch(st, wip=1)
        self.assertEqual(len(out["batch"]), 1)
        self.assertIn("wip limit", out["held"][0]["why"])

    def test_an_overlapping_scope_is_held(self):
        st = {"nodes": {"a": {"id": "a", "props": {"scope": ["/x"]}},
                        "b": {"id": "b", "props": {"scope": ["/x/sub"]}},
                        "c": {"id": "c", "props": {"scope": ["/y"]}}},
              "edges": [], "status": {}}
        out = S.dispatch_batch(st, wip=5)
        self.assertEqual([r["id"] for r in out["batch"]], ["a", "c"])
        self.assertEqual(out["held"], [{"id": "b", "why": "scope overlaps a"}])

    def test_scopes_overlap_is_prefix_aware(self):
        self.assertTrue(S.scopes_overlap(["/x"], ["/x/sub"]))
        self.assertFalse(S.scopes_overlap(["/x"], ["/xy"]))
        self.assertFalse(S.scopes_overlap(["/x"], ["/y"]))


if __name__ == "__main__":
    unittest.main()
