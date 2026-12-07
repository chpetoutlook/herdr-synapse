"""End-to-end, no stub: a real team layout, a real board append, a real read-back.

Run from the plugin root:  python -m pytest tests/test_zz_verifypost_e2e.py -q
"""
import json
import os
import unittest

from herdr_team import daemon as D, store
from support import TempState


class RealBoardAppendTests(unittest.TestCase):
    """The unit tests stub `_append_system`, so prove the real path accepts it."""

    def setUp(self):
        self.ts = TempState()

    def tearDown(self):
        self.ts.cleanup()

    def test_the_divergence_record_lands_and_a_seat_can_see_it(self):
        team_paths = self.ts.team
        rec = D.system_record(team_paths.name, "work_cache_diverged",
                              "Work cache diverges from beads for the team.",
                              ["all"], "test-socket")
        seq = D.append_board_record(team_paths, rec)
        self.assertIsInstance(seq, int)

        rows = [json.loads(line) for line in
                open(team_paths.board_jsonl, encoding="utf-8") if line.strip()]
        hit = [r for r in rows if r.get("event") == "work_cache_diverged"]
        self.assertEqual(len(hit), 1, "the record was refused or lost")
        self.assertEqual(hit[0]["to"], ["all"])
        self.assertEqual(hit[0]["kind"], "system")
        # The point of the fix: a seat, not only the human, is shown this.
        self.assertTrue(store.is_member_awareness(hit[0], "some-seat"),
                        "a seat would not see the divergence in board --new")


if __name__ == "__main__":
    unittest.main()
