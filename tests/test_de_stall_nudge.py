"""The de-stall sweep (W-243): one nudge per state, closed on disposition or disappearance."""
import unittest

from herdr_team import operator_unblock as OU
from herdr_team import store
from test_peer_offbook import _Base


class DeStallSweepTests(_Base):
    def setUp(self):
        super().setUp()
        doc = store.read_json(self.ts.team.team_json)
        for m in doc["members"]:
            if m["name"] == "alpha-reviewer":
                m["manager"] = True
        store.write_json(self.ts.team.team_json, doc)
        self.d.scan_teams(force=True)

    def ask_human(self):
        return store.BoardStore(self.ts.team).append({
            "from": "alpha-worker", "from_kind": "claude", "from_pane": "w2:p2", "from_terminal": "term_w1",
            "from_gen": 1, "origin": {"via": "cli", "verified": True},
            "to": ["human"], "kind": "question", "text": "may I land this?"})

    def sweep(self):
        self.d.de_stall_last_ms.pop("alpha", None)  # the interval is the tick's business; the test calls it directly
        self.d._nudge_de_stall_for_team(self.d.teams["alpha"])

    def records(self, event):
        return [r for r in store.BoardStore(self.ts.team).read() if r.get("event") == event]

    def nudges(self):
        return [r for r in self.records("de_stall") if (r.get("de_stall") or {}).get("lane") != "escalation"]

    def test_one_nudge_per_state_and_closed_on_a_verified_disposition(self):
        seq = self.ask_human()
        store.Cursors(self.ts.team).advance("human", seq, "term_x", "cli")  # read, not answered
        self.sweep()
        got = self.nudges()
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["to"], ["alpha-reviewer"])
        self.assertIn(OU.POLICY, got[0]["text"])
        digest = got[0]["de_stall"]["state_digest"]
        self.sweep()  # the same state is not nudged twice
        self.assertEqual(len(self.nudges()), 1)
        store.BoardStore(self.ts.team).append({
            "from": "human", "from_kind": "human", "to": ["alpha-worker"], "kind": "answer",
            "text": "go, verified by alpha-reviewer", "reply_to": seq,
            "origin": {"via": "outside", "verified": False}})
        self.sweep()
        closed = self.records("de_stall_closed")
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["de_stall_closed"], digest)

    def test_a_wait_that_disappears_is_closed(self):
        seq = self.ask_human()
        store.Cursors(self.ts.team).advance("human", seq, "term_x", "cli")
        self.sweep()
        digest = self.nudges()[0]["de_stall"]["state_digest"]
        store.BoardStore(self.ts.team).append({
            "from": "human", "to": ["alpha-worker"], "kind": "note", "text": "withdrawn", "retracts": seq})
        self.sweep()
        closed = self.records("de_stall_closed")
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["de_stall_closed"], digest)
        self.assertEqual(closed[0]["reason"], "gone")


if __name__ == "__main__":
    unittest.main()
