"""Verifier eligibility (2026-12-13): anyone but the constructor, experienced first.

The operator's rule replaces the earlier "party-distinct" (same team+role):
two seats in one role are different people, and one seat under two names is
the same person.
"""
import unittest

from herdr_team import operator_unblock as OU

OWNER = {"name": "skills-lead", "role": "organizer", "terminal_id": "t1", "principal_id": "t1"}
PEER = {"name": "skills-2", "role": "organizer", "terminal_id": "t2", "principal_id": "t2"}
RENAMED = {"name": "skills-lead-v2", "role": "organizer", "terminal_id": "t9", "principal_id": "t9",
           "previous_names": [{"name": "skills-lead"}]}
LEAD = {"name": "synapse-leader", "role": "lead", "terminal_id": "t3", "principal_id": "t3", "manager": True}
EXPERIENCED = {"name": "old-builder", "role": "lead", "terminal_id": "t4", "principal_id": "t4",
               "previous_roles": [{"role": "builder"}]}
OWNER_BUILDER = {"name": "b1", "role": "builder", "terminal_id": "t5", "principal_id": "t5"}


class PrincipalTests(unittest.TestCase):
    def test_the_same_terminal_is_the_same_seat(self):
        self.assertTrue(OU.same_principal(OWNER, {"name": "other", "terminal_id": "t1"}))
        self.assertTrue(OU.same_principal(OWNER, {"name": "other", "principal_id": "t1"}))

    def test_a_rename_is_the_same_seat(self):
        self.assertTrue(OU.same_principal(OWNER, RENAMED))

    def test_one_role_is_not_one_seat(self):
        self.assertFalse(OU.same_principal(OWNER, PEER), "same role, different seat -> different people")
        self.assertFalse(OU.same_principal(OWNER, LEAD))


class RankingTests(unittest.TestCase):
    def test_the_constructor_is_never_eligible(self):
        ranked = OU.rank_verifiers([OWNER, PEER, LEAD], OWNER, OWNER)
        self.assertNotIn(OWNER, ranked)
        self.assertIn(PEER, ranked)

    def test_an_experienced_verifier_ranks_first(self):
        ranked = OU.rank_verifiers([PEER, LEAD, EXPERIENCED], OWNER_BUILDER, OWNER_BUILDER)
        self.assertEqual(ranked[0]["name"], "old-builder",
                         "a verifier who held the owner's role before should come first")

    def test_a_manager_gains_a_point(self):
        self.assertGreater(OU.verifier_experience(LEAD, OWNER_BUILDER),
                           OU.verifier_experience(PEER, OWNER_BUILDER))


if __name__ == "__main__":
    unittest.main()
