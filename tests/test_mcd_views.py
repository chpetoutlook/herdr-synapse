"""MCD L6: views, queries, metrics, drift (W-304)."""
import unittest

from herdr_team.mcd import views as V


def state():
    return {"nodes": {"bead1": {"id": "bead1", "type": "ref", "home": {"bead://git/a": {"instance": "git", "owner": "git-plan"}}},
                      "work1": {"id": "work1", "type": "ref", "home": {"synapse://synapse/W-1": {"instance": "synapse", "owner": "synapse-leader"}}},
                      "art1": {"id": "art1", "type": "artifact"}},
            "edges": [{"from": "work1", "to": "bead1", "type": "needs"},
                      {"from": "art1", "to": "work1", "type": "produces"}],
            "status": {"bead1": "done"}}


class ViewTests(unittest.TestCase):
    def test_the_program_view_contracts_each_team(self):
        pv = V.program_view(state())
        self.assertEqual(sorted(pv["nodes"]), ["git", "macro", "synapse"])  # un-homed macro nodes keep their own bucket
        self.assertIn({"from": "synapse", "to": "git", "type": "needs"}, pv["edges"])

    def test_the_team_view_splits_internal_from_boundary(self):
        tv = V.team_view(state(), "synapse")
        self.assertEqual(sorted(tv["nodes"]), ["work1"])
        self.assertEqual(tv["internal"], [])
        self.assertEqual(len(tv["boundary"]), 2)  # needs to bead1 + produces from art1

    def test_the_vcs_view_is_the_artifact_lineage(self):
        vv = V.vcs_view(state())
        self.assertEqual(sorted(vv["nodes"]), ["art1"])
        self.assertEqual(vv["edges"][0]["type"], "produces")


class QueryTests(unittest.TestCase):
    def test_why_is_machine_readable(self):
        st = state()
        self.assertEqual(V.why(st, "bead1")["cause"], "closed")
        st["status"]["bead1"] = "open"
        w = V.why(st, "work1")
        self.assertEqual((w["cause"], w["waiting_on"]), ("waiting_on", ["bead1"]))
        st["status"]["bead1"] = "done"
        self.assertEqual(V.why(st, "work1")["cause"], "ready")

    def test_impact_is_the_dependants(self):
        imp = V.impact(state(), "bead1")
        self.assertEqual(imp["reaches"], ["work1"])
        self.assertEqual(imp["count"], 1)

    def test_metrics_counts(self):
        m = V.metrics(state())
        self.assertEqual(m["nodes"], 3)
        self.assertEqual(m["by_type"]["ref"], 2)
        self.assertEqual(m["deadlocks"], 0)
        st = state()
        st["edges"] += [{"from": "art1", "to": "bead1", "type": "waits_for"},
                        {"from": "bead1", "to": "art1", "type": "waits_for"}]
        self.assertEqual(V.metrics(st)["deadlocks"], 1, "a wait cycle is a deadlock")


class DriftTests(unittest.TestCase):
    def test_a_changed_field_drifts_and_an_unobserved_one_is_unknown(self):
        recorded = {"status": "open", "owner": "a", "title": "t"}
        observed = {"status": "closed", "owner": "a"}
        self.assertEqual(V.drift(observed, recorded), [{"field": "status", "observed": "closed", "recorded": "open"}])
        self.assertEqual(V.drift({"mystery": "x"}, recorded), [], "an unrecorded field is not a drift")


if __name__ == "__main__":
    unittest.main()

