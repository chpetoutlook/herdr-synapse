"""MCD L1: addresses and link rules (W-292)."""
import unittest

from herdr_team.mcd import events as E, links as K


class AddressTests(unittest.TestCase):
    def test_the_three_forms_parse(self):
        self.assertEqual(K.parse_address("bead://git/cima-1"),
                         {"system": "bead", "instance": "git", "id": "cima-1"})
        self.assertEqual(K.parse_address("synapse://synapse/W-7")["system"], "synapse")
        self.assertEqual(K.format_address("macro", "universal", "n1"), "macro://universal/n1")

    def test_a_bad_address_is_refused(self):
        for bad in ("git/cima-1", "bead://git", "http://x/y", ""):
            with self.assertRaises(E.MCDError):
                K.parse_address(bad)


class AliasTests(unittest.TestCase):
    def test_one_primary_per_class_deterministically(self):
        cls = K.AliasClass(["bead://git/a", "synapse://synapse/W-1", "macro://u/x"])
        self.assertEqual(cls.primary, "macro://u/x")
        self.assertEqual(K.AliasClass(["synapse://s/W-1", "bead://g/a"]).primary, "bead://g/a")

    def test_merging_two_classes_unions_them(self):
        a = K.AliasClass(["bead://g/a"])
        b = K.AliasClass(["synapse://s/W-1"])
        self.assertEqual(a.merge(b).addresses, ["bead://g/a", "synapse://s/W-1"])

    def test_divergence_is_reported_not_resolved(self):
        cls = K.AliasClass(["bead://g/a", "synapse://s/W-1"])
        homes = {"bead://g/a": {"title": "one", "status": "open"},
                 "synapse://s/W-1": {"title": "two", "status": "open"}}
        div = cls.divergence(homes)
        self.assertEqual(len(div), 1)
        self.assertEqual(div[0]["other"], "synapse://s/W-1")
        self.assertIn("title", div[0]["fields"])
        self.assertEqual(cls.divergence({"bead://g/a": {"title": "one"}}), [], "one home cannot diverge")


class LinkRuleTests(unittest.TestCase):
    def test_a_dangling_ref_is_detected(self):
        nodes = [K.ref_node("bead://git/a", "r1")]
        self.assertEqual(K.dangling_refs(nodes), ["r1"], "no home was observed")
        self.assertEqual(K.dangling_refs(nodes, known=["bead://git/a"]), [], "an observed home resolves it")

    def test_a_ref_loop_is_detected(self):
        nodes = [K.ref_node("macro://u/r2", "r1"), K.ref_node("macro://u/r1", "r2")]
        loops = K.ref_loops(nodes)
        self.assertEqual(len(loops), 1)
        self.assertEqual(sorted(loops[0]), ["r1", "r2"])

    def test_a_link_owns_no_work(self):
        ref = K.ref_node("bead://git/a", "r1")
        mount = K.mount("m1", "git", ["auth-api@1"])
        self.assertFalse(ref["owns_work"])
        self.assertEqual(mount["exports"], ["auth-api@1"])
        self.assertFalse(K.may_own_work("ref"))
        self.assertFalse(K.may_own_work("mount"))
        self.assertTrue(K.may_own_work("task"))
        for node in (ref, mount):
            with self.assertRaises(E.MCDError) as caught:
                K.refuse_owning_action(node, "claimed")
            self.assertEqual(caught.exception.code, "mcd_link_owns_nothing")

    def test_a_stub_is_blocked_and_never_dispatchable(self):
        spec = K.stub_spec("bead://git/a")
        self.assertIn(K.STUB_LABEL, spec["labels"])
        self.assertTrue(spec["blocked"], "a label alone does not exclude it from bd ready - the blocker does")
        self.assertFalse(spec["dispatchable"] or spec["claimable"] or spec["closable_by_agent"])
        self.assertEqual(spec["status_from"], "bead://git/a")


if __name__ == "__main__":
    unittest.main()
