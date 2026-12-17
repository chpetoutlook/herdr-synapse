"""MCD L2: envelope, lifecycle, action keys and budget (W-295)."""
import unittest

from herdr_team.mcd import events as E, lifecycle as L


def env(**over):
    base = dict(id="n1", type="task", declared_inputs=["src", "cfg"],
                verify={"method": "command", "ref": "pytest"})
    base.update(over)
    return L.Envelope(**base)


class LifecycleTests(unittest.TestCase):
    def test_valid_transitions_and_a_refused_one(self):
        e = env()
        e.advance("ready")
        e.advance("working")
        e.advance("verified")
        with self.assertRaises(E.MCDError) as caught:
            e.advance("working")
        self.assertEqual(caught.exception.code, "mcd_bad_transition")

    def test_a_retry_re_arms_a_failed_node(self):
        e = env()
        e.advance("ready"); e.advance("working"); e.advance("failed")
        e.advance("ready")
        self.assertEqual(e.state, "ready")

    def test_a_work_node_needs_a_verify_method(self):
        self.assertEqual(env().require_verification()["method"], "command")
        with self.assertRaises(E.MCDError):
            env(verify={}).require_verification()

    def test_an_unknown_node_type_is_refused(self):
        with self.assertRaises(E.MCDError):
            L.Envelope(id="x", type="teleporter")


class ActionKeyTests(unittest.TestCase):
    def test_the_key_is_stable_and_changes_with_an_input(self):
        e = env()
        a = L.action_key(e, "build", {"src": "1", "cfg": "2"})
        self.assertEqual(a, L.action_key(e, "build", {"cfg": "2", "src": "1"}))
        self.assertNotEqual(a, L.action_key(e, "build", {"src": "9", "cfg": "2"}))
        self.assertNotEqual(a, L.action_key(e, "test", {"src": "1", "cfg": "2"}))
        self.assertNotEqual(a, L.action_key(e, "build", {"src": "1", "cfg": "2"}, component_version="c@2"))

    def test_an_undeclared_input_is_a_defect(self):
        with self.assertRaises(E.MCDError) as caught:
            L.action_key(env(), "build", {"src": "1", "mystery": "x"})
        self.assertEqual(caught.exception.code, "mcd_undeclared_input")

    def test_reuse_only_on_the_same_key(self):
        cache = L.ReuseCache()
        e = env()
        k1 = L.action_key(e, "build", {"src": "1", "cfg": "2"})
        cache.record(k1, "sha256:artifact")
        self.assertEqual(cache.lookup(k1), "sha256:artifact")
        self.assertIsNone(cache.lookup(L.action_key(e, "build", {"src": "9", "cfg": "2"})))


class BudgetTests(unittest.TestCase):
    def test_the_budget_refuses_when_spent(self):
        b = L.Budget(iterations=2, wall_s=10, tokens=100)
        b.spend(iterations=1, wall_s=5, tokens=50)
        b.spend(iterations=1, wall_s=5, tokens=50)
        with self.assertRaises(E.MCDError) as caught:
            b.spend(iterations=1)
        self.assertEqual(caught.exception.code, "mcd_budget_exhausted")


if __name__ == "__main__":
    unittest.main()
