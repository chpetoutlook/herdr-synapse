"""MCD L4: the federation runtime (W-302)."""
import unittest

from herdr_team.mcd import canonical as C, federation as F


def snap(system, instance, items):
    return {"schema": "mcd.snapshot/1", "system": system, "instance": instance, "team": instance,
            "taken_at": "t", "illustrative": False, "items": items}


def empty():
    return {"nodes": {}, "edges": [], "status": {}}


BEADS = snap("beads", "git", [
    {"id": "b1", "title": "one", "status": "open", "deps": ["b2"]},
    {"id": "b2", "title": "two", "status": "closed"},
])
WORK = snap("synapse", "synapse", [
    {"id": "W-1", "title": "one as work", "status": "working", "correlates": ["bead://git/b1"]},
])


class RegisterTests(unittest.TestCase):
    def test_an_alias_class_is_one_node(self):
        st, _ = F.register(empty(), BEADS)
        st, rep = F.register(st, WORK)
        self.assertEqual(len(st["nodes"]), 2, "W-1 and b1 are one unit; b2 is another")
        node = next(n for n in st["nodes"].values() if "bead://git/b1" in (n.get("aliases") or []))
        self.assertIn("synapse://synapse/W-1", node["aliases"])

    def test_registration_is_idempotent_and_order_independent(self):
        a, _ = F.register(empty(), BEADS)
        a, _ = F.register(a, WORK)
        b, _ = F.register(empty(), WORK)
        b, _ = F.register(b, BEADS)
        self.assertEqual(C.graph_hash(a), C.graph_hash(b))
        again, rep = F.register(a, BEADS)
        self.assertEqual(rep["created"], [], "a second registration creates nothing")
        self.assertEqual(C.graph_hash(again), C.graph_hash(a))

    def test_a_same_system_dep_becomes_an_edge(self):
        st, _ = F.register(empty(), BEADS)
        self.assertTrue(any(e["type"] == "needs" for e in st["edges"]))


class OverlayTests(unittest.TestCase):
    def test_an_unknown_external_is_returned_not_invented(self):
        st, _ = F.register(empty(), BEADS)
        st["edges"].append({"from": "n1", "to": "external:other:cap", "type": "needs"})
        _st, unresolved = F.link_externals(st)
        self.assertEqual(unresolved, ["external:other:cap"])

    def test_a_known_external_links_to_the_provider_node(self):
        st, _ = F.register(empty(), BEADS)
        st["edges"].append({"from": "n1", "to": "bead://git/b2", "type": "needs", "props": {"origins": ["cli"]}})
        _st, unresolved = F.link_externals(st)
        self.assertEqual(unresolved, [])

    def test_gap_analysis_proposes_and_never_applies(self):
        st = {"nodes": {"n1": {"id": "n1", "type": "task", "props": {}}},
              "edges": [{"from": "n1", "to": "ghost", "type": "needs", "props": {"origins": ["overlay"]}}], "status": {}}
        proposals = F.gap_analysis(st)
        kinds = {p["kind"] for p in proposals}
        self.assertEqual(kinds, {"set_layer", "wire"})
        self.assertNotIn("layer", st["nodes"]["n1"].get("props", {}), "nothing applied")
        F.apply_proposal(st, proposals[0])
        self.assertTrue(any((n.get("props") or {}).get("layer") for n in st["nodes"].values()))

    def test_the_projection_plan_proposes_blocked_stubs_only(self):
        st, _ = F.register(empty(), BEADS)
        st["edges"].append({"from": "n1", "to": "macro://universal/n9", "type": "needs", "props": {"origins": ["overlay"]}})
        plan = F.projection_plan(st)
        self.assertEqual(len(plan["create"]), 1)
        self.assertTrue(plan["create"][0]["blocked"])
        self.assertFalse(plan["create"][0]["dispatchable"])

    def test_a_team_mounts(self):
        st, _ = F.register(empty(), BEADS)
        F.mount_team(st, "git", ["auth-api@1"])
        mount = st["nodes"]["mount:git"]
        self.assertEqual((mount["type"], mount["exports"]), ("mount", ["auth-api@1"]))


if __name__ == "__main__":
    unittest.main()
