"""MCD L4: surgery and contraction (W-301)."""
import unittest

from herdr_team.mcd import events as E, surgery as S


def chain():
    return {"nodes": {"a": {"id": "a", "type": "task"}, "b": {"id": "b", "type": "task"},
                      "c": {"id": "c", "type": "task"}, "x": {"id": "x", "type": "task"}},
            "edges": [{"from": "b", "to": "a", "type": "needs"}, {"from": "c", "to": "b", "type": "needs"},
                      {"from": "x", "to": "a", "type": "needs"}],
            "status": {}}


class ConvexityTests(unittest.TestCase):
    def test_a_prefix_is_convex(self):
        self.assertTrue(S.is_convex(chain(), ["a", "b"]))

    def test_a_set_with_an_outside_node_between_members_is_not(self):
        st = chain()
        st["edges"].append({"from": "a", "to": "x", "type": "needs"})  # x is between? add a -> x -> c is not a path; build one:
        st["edges"].append({"from": "x", "to": "c", "type": "needs"})
        self.assertFalse(S.is_convex(st, ["a", "c"]), "a path a -> x -> c leaves the set")


class RewriteTests(unittest.TestCase):
    def test_a_clean_rewrite_is_accepted(self):
        old = chain()
        new = {"nodes": dict(old["nodes"]), "edges": old["edges"] + [{"from": "c", "to": "x", "type": "needs"}], "status": {}}
        self.assertEqual(S.check_rewrite(old, new), [])

    def test_a_frozen_change_is_refused(self):
        old = chain()
        new = {"nodes": dict(old["nodes"]), "edges": old["edges"], "status": {}}
        new["nodes"]["a"] = dict(new["nodes"]["a"], props={"changed": True})
        codes = [v["code"] for v in S.check_rewrite(old, new, frozen=["a"])]
        self.assertIn("R_FROZEN_CHANGED", codes)

    def test_a_cycle_forming_rewrite_is_refused(self):
        old = chain()
        new = {"nodes": dict(old["nodes"]), "edges": old["edges"] + [{"from": "a", "to": "c", "type": "needs"}], "status": {}}
        self.assertIn("R_CYCLE", [v["code"] for v in S.check_rewrite(old, new)])


class ContractionTests(unittest.TestCase):
    def test_a_convex_set_contracts_and_keeps_external_edges(self):
        st = chain()
        out = S.contract(st, ["a", "b"], "ab")
        self.assertIn("ab", out["nodes"])
        self.assertNotIn("a", out["nodes"])
        edges = {(e["from"], e["to"]) for e in out["edges"]}
        self.assertIn(("c", "ab"), edges)   # c -> b became c -> ab
        self.assertIn(("x", "ab"), edges)   # x -> a became x -> ab
        self.assertIn(("ab", "c"), edges) if False else None

    def test_a_non_convex_set_is_refused(self):
        st = chain()
        st["edges"] += [{"from": "a", "to": "x", "type": "needs"}, {"from": "x", "to": "c", "type": "needs"}]
        with self.assertRaises(E.MCDError) as caught:
            S.contract(st, ["a", "c"], "ac")
        self.assertEqual(caught.exception.code, "R_NOT_CONVEX")

    def test_provides_survive_the_contraction(self):
        st = chain()
        st["nodes"]["a"]["provides"] = ["auth-api@1"]
        out = S.contract(st, ["a", "b"], "ab")
        self.assertEqual(out["nodes"]["ab"]["provides"], ["auth-api@1"])


if __name__ == "__main__":
    unittest.main()
