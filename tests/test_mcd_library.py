"""MCD L2: the component library lifecycle (W-297)."""
import unittest

from herdr_team.mcd import events as E, library as LB


def component(**over):
    base = dict(id="verified-task", version="1.0.0",
                params={"who": {"kind": "string"}, "n": {"kind": "integer"}},
                ports={"entries": ["impl"], "exits": ["impl"]},
                body={"nodes": [{"id": "impl", "type": "task", "assignee": "{{who}}", "budget": "{{n}}"}],
                      "edges": []})
    base.update(over)
    return LB.Component(**base)


def approved(**over):
    c = LB.check(component(**over))
    return LB.sign(c, by="lead")


class LifecycleTests(unittest.TestCase):
    def test_a_valid_component_moves_to_validated(self):
        self.assertEqual(LB.check(component()).state, "validated")

    def test_an_undeclared_placeholder_is_refused(self):
        c = component(body={"nodes": [{"id": "impl", "x": "{{mystery}}"}], "edges": []})
        with self.assertRaises(E.MCDError) as caught:
            LB.check(c)
        self.assertEqual(caught.exception.code, "mcd_undeclared_placeholder")

    def test_an_unused_param_and_a_cyclic_body_are_refused(self):
        with self.assertRaises(E.MCDError):
            LB.check(component(params={"who": {"kind": "string"}, "extra": {"kind": "string"}}))
        cyc = component(body={"nodes": [{"id": "impl", "a": "{{who}}", "b": "{{n}}"}],
                              "edges": [{"from": "a", "to": "b"}, {"from": "b", "to": "a"}]})
        with self.assertRaises(E.MCDError) as caught:
            LB.check(cyc)
        self.assertEqual(caught.exception.code, "mcd_component_cycle")

    def test_release_needs_a_signature_and_freezes_it(self):
        c = LB.check(component())
        with self.assertRaises(E.MCDError):
            LB.release(c)
        LB.release(LB.sign(c, by="lead"))
        self.assertEqual(c.state, "released")
        with self.assertRaises(E.MCDError) as caught:
            LB.check(c)
        self.assertEqual(caught.exception.code, "mcd_component_immutable")

    def test_instantiate_is_namespaced_and_typed(self):
        out = LB.instantiate(approved(), "inst1", {"who": "me", "n": 2})
        self.assertEqual([n["id"] for n in out["nodes"]], ["inst1.impl"])
        self.assertEqual(out["nodes"][0]["source"], {"component": "verified-task@1.0.0", "instance": "inst1"})
        self.assertEqual(out["entries"], ["inst1.impl"])
        with self.assertRaises(E.MCDError):
            LB.instantiate(approved(), "inst1", {"who": "me"})              # missing
        with self.assertRaises(E.MCDError):
            LB.instantiate(approved(), "inst1", {"who": "me", "n": "two"})  # mistyped
        with self.assertRaises(E.MCDError):
            LB.instantiate(approved(), "inst1", {"who": "me", "n": 2, "x": 1})  # unknown

    def test_a_draft_cannot_instantiate_and_a_released_one_pins(self):
        with self.assertRaises(E.MCDError):
            LB.instantiate(component(), "i", {"who": "me", "n": 1})
        comp = approved()
        self.assertEqual(LB.pin({}, comp), {"pins": {"verified-task": "1.0.0"}})


if __name__ == "__main__":
    unittest.main()
