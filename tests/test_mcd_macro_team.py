"""MCD L5: the macro team interface (W-303)."""
import unittest

from herdr_team.mcd import links as K, macro_team as MT


class ProposalTests(unittest.TestCase):
    def test_a_proposal_is_typed_and_renders_one_line(self):
        p = MT.proposal("wire", "git", "lead", "bead://git/a", "a requirement is not wired\nsecond line")
        self.assertEqual(p["kind"], "wire")
        text = MT.proposal_text(p)
        self.assertNotIn("\n", text)
        self.assertIn("git", text)
        with self.assertRaises(ValueError):
            MT.proposal("teleport", "git", "lead", "x", "y")

    def test_relay_targets_are_the_teams_managers(self):
        state = {"nodes": {"n1": {"home": {"bead://git/a": {"instance": "git", "owner": "git-plan"}}},
                           "n2": {"home": {"synapse://synapse/W-1": {"instance": "synapse", "owner": "synapse-leader"}}}},
                 "edges": [], "status": {}}
        self.assertEqual(MT.relay_targets(state, "git"), ["git-plan"])
        self.assertEqual(MT.relay_targets(state, "synapse"), ["synapse-leader"])

    def test_projection_commands_block_the_stub(self):
        cmds = MT.projection_commands("bead://git/a", "git")
        joined = " ".join(cmds)
        self.assertIn(K.STUB_LABEL, joined)
        self.assertIn("bd gate create --blocks", joined, "the blocker is what excludes it from ready")
        remove = MT.projection_commands("bead://git/a", "git", remove=True)
        self.assertTrue(any("retired" in c for c in remove))

    def test_a_fact_record_is_versioned_and_attributed(self):
        f = MT.fact_record("the central server is on 63231", "measured", "synapse-runner4")
        self.assertEqual((f["version"], f["source"], f["by"]), (1, "measured", "synapse-runner4"))
        note = MT.relay_note(MT.proposal("set_layer", "git", "lead", "n1", "no layer"), f)
        self.assertEqual(note["kind"], "request")
        self.assertIn("fact:", note["text"])


if __name__ == "__main__":
    unittest.main()
