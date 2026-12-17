"""MCD L7: policy, change classes, HITL, audit replay (W-305)."""
import unittest

from support import TempState

from herdr_team.mcd import events as E, graph as G, policy as P


def base():
    return {"nodes": {"a": {"id": "a", "type": "task", "home": {"bead://git/a": {"instance": "git"}}},
                      "b": {"id": "b", "type": "task", "home": {"bead://git/b": {"instance": "git"}}},
                      "s": {"id": "s", "type": "task", "home": {"synapse://synapse/W-1": {"instance": "synapse"}}}},
            "edges": [{"from": "b", "to": "a", "type": "needs"}], "status": {}}


class ClassTests(unittest.TestCase):
    def test_an_additive_local_change_is_A(self):
        old = base()
        new = {"nodes": dict(old["nodes"], c={"id": "c", "type": "task", "home": {"bead://git/c": {"instance": "git"}}}),
               "edges": old["edges"] + [{"from": "c", "to": "a", "type": "needs"}], "status": {}}
        self.assertEqual(P.classify(old, new)["class"], P.CLASS_A)

    def test_a_cross_team_edge_is_B(self):
        old = base()
        new = {"nodes": old["nodes"], "edges": old["edges"] + [{"from": "s", "to": "a", "type": "needs"}], "status": {}}
        out = P.classify(old, new)
        self.assertEqual(out["class"], P.CLASS_B)
        self.assertTrue(any("cross-team edge" in r for r in out["reasons"]))

    def test_a_removal_is_B_and_a_frozen_change_is_C(self):
        old = base()
        removed = {"nodes": {k: v for k, v in old["nodes"].items() if k != "b"}, "edges": [], "status": {}}
        self.assertEqual(P.classify(old, removed)["class"], P.CLASS_B)
        frozen = {"nodes": dict(old["nodes"]), "edges": old["edges"], "status": {}}
        frozen["nodes"]["a"] = dict(frozen["nodes"]["a"], props={"changed": 1})
        self.assertEqual(P.classify(old, frozen, frozen=["a"])["class"], P.CLASS_C)


class ApprovalTests(unittest.TestCase):
    def test_a_class_C_needs_a_matching_signature(self):
        old = base()
        new = {"nodes": dict(old["nodes"]), "edges": old["edges"], "status": {"a": "done"}}
        new["nodes"]["a"] = dict(new["nodes"]["a"], props={"x": 1})
        change = P.classify(old, new, frozen=["a"])
        self.assertEqual(change["class"], P.CLASS_C)
        with self.assertRaises(E.MCDError):
            P.require_approval(change, None)
        with self.assertRaises(E.MCDError) as caught:
            P.require_approval(change, {"by": "lead", "digest": "sha256:wrong"})
        self.assertEqual(caught.exception.code, "mcd_approval_mismatch")
        signed = P.require_approval(dict(change), {"by": "lead", "digest": change["digest"]})
        self.assertEqual(signed["approved_by"], "lead")

    def test_a_class_A_needs_no_approval(self):
        change = {"class": P.CLASS_A, "digest": "sha256:x", "reasons": []}
        self.assertIs(P.require_approval(change, None), change)


class AuditReplayTests(unittest.TestCase):
    def test_replay_verifies_the_chain_and_reports_the_state(self):
        ts = TempState()
        self.addCleanup(ts.cleanup)
        g = G.GraphStore(ts.team)
        g.apply("add_node", id="a")
        g.apply("add_node", id="b")
        out = P.audit_replay(ts.team)
        self.assertEqual((out["events"], out["epoch"], out["chain"]), (2, 2, "ok"))
        self.assertTrue(out["state_hash"].startswith("sha256:"))

    def test_a_tampered_log_is_caught(self):
        ts = TempState()
        self.addCleanup(ts.cleanup)
        g = G.GraphStore(ts.team)
        g.apply("add_node", id="a")
        path = E.log_path(ts.team)
        path.write_text(path.read_text(encoding="utf-8").replace('"a"', '"evil"'), encoding="utf-8")
        with self.assertRaises(E.MCDError):
            P.audit_replay(ts.team)


if __name__ == "__main__":
    unittest.main()
