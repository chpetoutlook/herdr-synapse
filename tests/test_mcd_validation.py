"""MCD L1: validation and the gap loop (W-294)."""
import unittest

from herdr_team.mcd import validation as V


def graph():
    return {"nodes": {"n1": {"id": "n1", "type": "ref", "target": "bead://g/a"},
                      "n2": {"id": "n2", "type": "unknown-home-type"},
                      "n3": {"id": "n3", "type": "task"},
                      "m1": {"id": "m1", "type": "mount", "exports": ["x@1"]}},
            "edges": [{"from": "n3", "to": "n1", "type": "needs"},
                      {"from": "n3", "to": "n2", "type": "weird-edge"}],
            "status": {}}


class ValidationTests(unittest.TestCase):
    def test_normalize_maps_every_unknown_type_and_records_it(self):
        state = graph()
        mapped = V.normalize_types(state)
        self.assertEqual(state["nodes"]["n2"]["type"], "task")
        self.assertEqual(state["nodes"]["n2"]["props"]["original_type"], "unknown-home-type")
        self.assertEqual(state["edges"][1]["type"], "related")
        self.assertEqual(mapped.get("unknown-home-type"), 1)

    def test_layers_follow_dependency_depth(self):
        state = graph()
        V.normalize_types(state)
        count = V.assign_layers(state)
        self.assertEqual(count, 2)  # n2 and n3 are work; the ref and mount are links
        self.assertIn(state["nodes"]["n3"]["props"]["layer"], V.LAYERS)
        self.assertIn(state["nodes"]["n2"]["props"]["layer"], V.LAYERS)
        self.assertNotIn("layer", state["nodes"]["n1"].get("props", {}))

    def test_the_gap_loop_leaves_no_unknown_type(self):
        state, report = V.gap_loop(graph())
        self.assertEqual([v for v in report["violations"] if v["code"] == "E_UNKNOWN_TYPE"], [])
        self.assertGreaterEqual(report["passes"], 1)

    def test_a_cycle_is_reported_not_looped_forever(self):
        state = {"nodes": {"a": {"id": "a", "type": "task"}, "b": {"id": "b", "type": "task"}},
                 "edges": [{"from": "a", "to": "b", "type": "needs"}, {"from": "b", "to": "a", "type": "needs"}],
                 "status": {}}
        _state, report = V.gap_loop(state)
        self.assertIn("E_CYCLE", [v["code"] for v in report["violations"]])
        self.assertLessEqual(report["passes"], 5)

    def test_a_dangling_edge_is_reported(self):
        state = {"nodes": {"a": {"id": "a", "type": "task"}}, "edges": [{"from": "a", "to": "ghost", "type": "needs"}], "status": {}}
        self.assertIn("E_DANGLING", [v["code"] for v in V.validate_state(state)])


if __name__ == "__main__":
    unittest.main()
