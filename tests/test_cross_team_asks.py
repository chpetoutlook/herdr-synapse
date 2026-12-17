"""Cross-team ask tracking (T-6 / W-153).

Run:  python -m pytest tests/test_cross_team_asks.py -q

Pins the team:* half of peer asks: a team recipient is a team, never a seat;
the mirror row is still an ask so the sender's tracker follows the shared
root; an unanswered cross-team ask escalates naming the team, and one answered
on the other board does not escalate.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from test_peer_offbook import _Base

from herdr_team import peer_asks, store


class TeamTargetTests(_Base):
    def test_a_team_recipient_is_a_team_never_a_seat(self):
        seq = self.cross_team_ask()
        row = next(r for r in self.records() if r.get("seq") == seq)
        self.assertEqual(peer_asks.targets(row), [])
        self.assertEqual(peer_asks.team_targets(row), ["beta"])
        self.assertTrue(peer_asks.is_peer_ask(row), "a team-targeted ask is still an ask")
        self.assertIn(seq, [a.get("seq") for a in peer_asks.pending(self.ts.team)])

    def test_an_unanswered_cross_team_ask_escalates_naming_the_team(self):
        self.cross_team_ask()
        self.wall += 1000
        self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])
        self.assertEqual(self.records("peer_ask"), [], "no seat is named, so no seat is nudged")
        escalations = self.records("peer_ask_escalate")
        self.assertEqual(len(escalations), 1)
        self.assertIn("team beta", escalations[0]["text"])

    def test_an_answered_cross_team_ask_does_not_escalate(self):
        self.cross_team_ask()
        self.reply_on_the_other_board(delivered_seq=1)
        self.wall += 1000
        self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])
        self.assertEqual(self.records("peer_ask_escalate"), [])

    # -- priority mail (T-7): the answer to a cross-team ask is not held ------

    def test_a_cross_team_answer_is_priority_mail_and_an_ordinary_note_is_not(self):
        from herdr_team import daemon as D

        ask_seq = self.cross_team_ask()
        board = store.BoardStore(self.ts.team)

        def row(kind, text, **extra):
            doc = {"from": "beta-reviewer", "from_kind": "claude", "origin": {"via": "cli", "verified": True},
                   "to": ["alpha-worker"], "kind": kind, "text": text}
            doc.update(extra)
            return board.append(doc)

        answer = row("answer", "on it", reply_to=ask_seq)
        note = row("note", "fyi, no action")

        closed = peer_asks.priority_replies(self.ts.team)
        self.assertIn(answer, closed.get("alpha-worker", set()), "the cross-team answer is priority mail")
        self.assertNotIn(note, closed.get("alpha-worker", set()))

        team = self.d.teams["alpha"]
        self.assertTrue(self.d._pending_work(team, D.Pending(first_ms=0, seqs=[answer]), 0, "alpha-worker").priority)
        self.assertFalse(self.d._pending_work(team, D.Pending(first_ms=0, seqs=[note]), 0, "alpha-worker").priority)
