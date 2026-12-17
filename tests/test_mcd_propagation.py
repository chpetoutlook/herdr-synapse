"""MCD L4: invalidation, failure routing, deadlock (W-300)."""
import unittest

from herdr_team.mcd import propagation as P


def state():
    return {"nodes": {"build": {"id": "build", "type": "task", "props": {"digest": "d1"}},
                      "test": {"id": "test", "type": "task", "props": {"digest": "d2"}},
                      "release": {"id": "release", "type": "milestone", "props": {"digest": "d3"}},
                      "fact-user": {"id": "fact-user", "type": "task", "props": {"fact_pins": {"style": 3}}}},
            "edges": [{"from": "test", "to": "build", "type": "needs"},
                      {"from": "release", "to": "test", "type": "needs"},
                      {"from": "build", "to": "art-1", "type": "produces"},
                      {"from": "test", "to": "art-1", "type": "consumes"},
                      {"from": "release", "to": "art-2", "type": "consumes"},
                      {"from": "release", "to": "fact-x", "type": "depends_on_fact"}],
            "status": {}}


class PropagationTests(unittest.TestCase):
    def test_a_changed_artifact_invalidates_its_consumers_and_beyond(self):
        stale = P.propagate_stale(state(), changed_artifacts=["art-1"])
        self.assertIn("test", stale)
        self.assertIn("release", stale)   # test is a dependant of release? no: release needs test

    def test_the_early_cutoff_stops_at_an_unchanged_rebuild(self):
        # rebuild 'test' yields the same digest -> release is NOT invalidated
        stale = P.propagate_stale(state(), changed_artifacts=["art-1"],
                                  rebuild=lambda node: {"d2": "d2"}.get("d2") if node == "test" else None)
        self.assertIn("test", stale)
        self.assertNotIn("release", stale)

    def test_a_changed_fact_invalidates_only_older_pins(self):
        self.assertIn("fact-user", P.propagate_stale(state(), changed_facts={"style": 4}))
        self.assertNotIn("fact-user", P.propagate_stale(state(), changed_facts={"style": 2}))

    def test_a_failure_routes_to_its_on_failure_target(self):
        st = state()
        st["edges"].append({"from": "test", "to": "quarantine", "type": "on_failure"})
        self.assertEqual(P.route_failure(st, "test"), "quarantine")
        self.assertIsNone(P.route_failure(st, "build"))

    def test_a_wait_cycle_is_a_deadlock(self):
        self.assertEqual(P.find_wait_cycles({"a": ["b"], "b": ["a"]}), [["a", "b", "a"]])
        self.assertEqual(P.find_wait_cycles({"a": ["b"], "b": ["c"]}), [])
        st = {"nodes": {}, "edges": [{"from": "x", "to": "y", "type": "waits_for"},
                                     {"from": "y", "to": "x", "type": "waits_for"}], "status": {}}
        self.assertEqual(len(P.deadlocked(st)), 1)


if __name__ == "__main__":
    unittest.main()
