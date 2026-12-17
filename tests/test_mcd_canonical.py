"""MCD L1: canonical hashing and the graph adapter (W-290)."""
import unittest

from herdr_team.mcd import canonical as C


GRAPH = {"nodes": [{"id": "n1", "target": "bead://git/a", "type": "task"},
                   {"id": "n2", "target": "synapse://synapse/W-1", "type": "task"}],
         "edges": [{"from": "n1", "to": "n2", "type": "needs"},
                   {"from": "n2", "to": "n1", "type": "related"}]}


class CanonicalTests(unittest.TestCase):
    def test_the_hash_is_order_independent_for_edges(self):
        state = C.federation_to_state(GRAPH)
        flipped = dict(state, edges=list(reversed(state["edges"])))
        self.assertEqual(C.graph_hash(state), C.graph_hash(flipped))

    def test_a_changed_node_changes_the_hash(self):
        state = C.federation_to_state(GRAPH)
        before = C.graph_hash(state)
        state["nodes"]["n1"]["type"] = "milestone"
        self.assertNotEqual(C.graph_hash(state), before)

    def test_the_adapter_gives_the_analyzer_its_shape(self):
        out = C.state_to_analyzer(C.federation_to_state(GRAPH))
        self.assertEqual(sorted(n["id"] for n in out["nodes"]), ["n1", "n2"])
        self.assertEqual(next(n for n in out["nodes"] if n["id"] == "n1")["type"], "task")
        self.assertEqual(out["edges"][0], {"from": "n1", "to": "n2", "type": "needs", "props": {}})

    def test_a_node_without_a_type_defaults_to_task(self):
        out = C.state_to_analyzer({"nodes": {"x": {"id": "x"}}, "edges": []})
        self.assertEqual(out["nodes"][0]["type"], "task")

    def test_the_hash_form_is_stable(self):
        self.assertTrue(C.content_hash({"a": 1}).startswith("sha256:"))
        self.assertEqual(C.content_hash({"a": 1, "b": [1, 2]}), C.content_hash({"b": [1, 2], "a": 1}))


if __name__ == "__main__":
    unittest.main()
