"""A settled item waiting on a reviewer's verdict keeps being nudged, with the command, until it acts."""
import unittest

from herdr_team import daemon as D
from herdr_team import store
from herdr_team import work as W
from test_peer_offbook import _Base


class ReviewWaitingTests(_Base):
    def setUp(self):
        super().setUp()
        self.wall = 4100000000.0  # far past any item stamp: the item is old enough to remind

    def settled(self, owner="alpha-reviewer", reviewer="alpha-worker"):
        W.append(self.ts.team, {"op": W.OP_CREATE, "id": "W-1", "by": "human", "at": "2026-10-31T00:00:00Z",
                                "title": "review me", "owner": owner, "review_by": [reviewer]})
        W.append(self.ts.team, {"op": W.OP_CLAIM, "id": "W-1", "by": owner, "at": "2026-10-31T00:01:00Z"})
        W.append(self.ts.team, {"op": W.OP_SETTLE, "id": "W-1", "by": owner, "at": "2026-10-31T00:02:00Z",
                                "outcome": "succeeded", "summary": "done"})

    def waiting(self, to):
        return [r for r in store.BoardStore(self.ts.team).read()
                if r.get("event") == "work_review_waiting" and r.get("to") == [to]]

    def advance(self, seconds):
        self.wall += seconds
        self.clock.advance(seconds)

    def test_the_reviewer_is_reminded_with_the_exact_command_until_it_acts(self):
        self.settled()
        self.d._nudge_reviewers_for_team(self.d.teams["alpha"])
        self.assertEqual(len(self.waiting("alpha-worker")), 1)
        self.assertIn("work review W-1 --approve", self.waiting("alpha-worker")[0]["text"])
        # too soon: no second reminder inside the interval
        self.d._nudge_reviewers_for_team(self.d.teams["alpha"])
        self.assertEqual(len(self.waiting("alpha-worker")), 1)
        # after the interval, another
        self.advance(D.REVIEW_RENUDGE_S + 1)
        self.d._nudge_reviewers_for_team(self.d.teams["alpha"])
        self.assertEqual(len(self.waiting("alpha-worker")), 2)

    def test_the_lead_is_escalated_once_the_fast_reminders_are_spent(self):
        doc = store.read_json(self.ts.team.team_json)
        for m in doc["members"]:
            if m["name"] == "alpha-reviewer":
                m["manager"] = True
        store.write_json(self.ts.team.team_json, doc)
        self.d.scan_teams(force=True)
        self.settled()
        for _ in range(D.REVIEW_RENUDGE_FAST):
            self.d._nudge_reviewers_for_team(self.d.teams["alpha"])
            self.advance(D.REVIEW_RENUDGE_S + 1)
        escalations = [r for r in self.waiting("alpha-reviewer") if "REVIEW ESCALATION" in str(r.get("text"))]
        self.assertEqual(len(escalations), 1)
        # not repeated inside the manager re-wake interval
        self.d._nudge_reviewers_for_team(self.d.teams["alpha"])
        escalations = [r for r in self.waiting("alpha-reviewer") if "REVIEW ESCALATION" in str(r.get("text"))]
        self.assertEqual(len(escalations), 1)


if __name__ == "__main__":
    unittest.main()
