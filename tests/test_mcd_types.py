"""MCD L1: the type registry (W-289).

The registry is built from the types our systems actually have (`bd types` on
bd 1.4.0-rc.4) and from the MCD primitives; an unknown MCD type is rejected.
"""
import unittest

from herdr_team.mcd import events as E, types as T


class RegistryTests(unittest.TestCase):
    def test_every_measured_bd_type_maps_to_a_node_type(self):
        for bd_type in ("task", "bug", "feature", "chore", "epic", "decision", "spike", "story", "milestone"):
            self.assertIn(T.node_type_for(bd_type), T.NODE_TYPES, bd_type)

    def test_an_unknown_bd_type_registers_as_task_rather_than_failing(self):
        # bd's system types are an open vocabulary; a bead must always register
        self.assertEqual(T.node_type_for("some-future-bd-type"), "task")
        self.assertEqual(T.node_type_for(None), "task")

    def test_an_unknown_mcd_type_is_rejected(self):
        with self.assertRaises(E.MCDError) as caught:
            T.validate_node_type("teleporter")
        self.assertEqual(caught.exception.code, "mcd_unknown_type")
        with self.assertRaises(E.MCDError):
            T.validate_edge_type("vibes_with")

    def test_every_edge_has_a_plane_and_only_precedence_gates(self):
        for name, plane in T.EDGE_TYPES.items():
            self.assertIn(plane, ("prec", "cont", "data", "know", "annot"), name)
        self.assertTrue(T.is_precedence("needs"))
        self.assertFalse(T.is_precedence("related"))
        self.assertEqual(T.plane_of("child_of"), "cont")

    def test_the_registry_document_is_complete(self):
        doc = T.registry_document()
        self.assertEqual(doc["version"], T.REGISTRY_VERSION)
        self.assertEqual(len(doc["edge_types"]), 14)
        self.assertEqual(len(doc["node_types"]), 11)


if __name__ == "__main__":
    unittest.main()
