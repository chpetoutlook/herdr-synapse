"""QueueAck (P1, A-3b): delivered -> completed only on evidence the daemon observed.

Each test drives ``QueueAck`` against a real ``Daemon`` over ``TempState``. The
ack pass is run on its own, after a delivery, so what it may and may not read as
completion evidence is the thing under test (INV-06: no fabricated success).
"""
from __future__ import annotations

import unittest

from support import TempState
from test_daemon import make_daemon

from herdr_team import prompt_queue_jsonl as S
from herdr_team import store
from herdr_team.prompt_queue import PromptQueue
from herdr_team.queue_ack import QueueAck, board_seq_of
from herdr_team.queue_delivery import QueueDelivery

REVIEWER = "alpha-reviewer"   # codex, w2:p1, idle in FAKE_AGENTS
WORKER = "alpha-worker"       # claude, w2:p2, working in FAKE_AGENTS


class Rig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.d, self.api, self.clock = make_daemon(self.ts)
        self.d.scan_teams(force=True)
        self.d.poll_agents(force=True)
        self.team = self.d.teams["alpha"]
        self.delivery = QueueDelivery(self.d, now=lambda: 1_800_000_000.0)
        self.ack = QueueAck(self.d, now=lambda: 1_800_000_000.0)

    def queue(self, **kw):
        return PromptQueue(self.ts.team, now=lambda: 1_800_000_000.0, **kw)

    def state(self):
        return S.load(self.ts.team)

    def status(self, item):
        return self.state().items[item["id"]]["status"]

    def delivere(self, *args, **kw):
        """Enqueue, deliver, and return the item - the common prefix."""
        item = self.queue().enqueue(*args, **kw)
        self.delivery.delivery_tick(self.team)
        self.assertEqual(self.status(item), S.STATUS_DELIVERED)
        return item

    def advance_reviewer(self, status="done"):
        self.api.set_response("agent.get", lambda params: {
            "type": "agent_info",
            "agent": dict(self.d.agents["term_r1"], agent_status=status,
                          state_change_seq=int(self.d.agents["term_r1"]["state_change_seq"]) + 2),
        })


class CompletionNeedsAnObservedAdvance(Rig):
    def test_delivery_alone_does_not_complete(self):
        item = self.delivere("review the patch", target_member=REVIEWER)
        self.assertEqual(self.ack.ack_tick(self.team), [])
        self.assertEqual(self.status(item), S.STATUS_DELIVERED)

    def test_no_ack_waiver_completes_on_delivery(self):
        item = self.delivere("fire and forget", target_member=REVIEWER, requires_ack=False)
        results = self.ack.ack_tick(self.team)
        self.assertEqual([r.item_id for r in results], [item["id"]])
        self.assertEqual(self.status(item), S.STATUS_COMPLETED)

    def test_an_unchanged_sequence_is_not_an_ack(self):
        item = self.delivere("review the patch", target_member=REVIEWER)
        # The pane is polled, but only to where it already was at the send.
        self.assertEqual(self.ack.ack_tick(self.team), [])
        self.assertEqual(self.status(item), S.STATUS_DELIVERED)

    def test_a_sequence_past_the_landing_completes(self):
        item = self.delivere("review the patch", target_member=REVIEWER)
        baseline = self.state().items[item["id"]]["delivery_evidence"]["seq"]
        self.advance_reviewer()
        results = self.ack.ack_tick(self.team)
        self.assertEqual([r.item_id for r in results], [item["id"]])
        self.assertEqual(results[0].evidence["baseline"], baseline)
        self.assertGreater(results[0].evidence["observed"], baseline)
        stored = self.state().items[item["id"]]
        self.assertEqual(stored["status"], S.STATUS_COMPLETED)
        self.assertIsNotNone(stored["completed_at"])

    def test_a_dry_run_is_not_evidence_of_anything(self):
        self.d.dry_nudge = True
        item = self.queue().enqueue("review the patch", target_member=REVIEWER)
        self.delivery.delivery_tick(self.team)
        self.assertEqual(self.state().items[item["id"]]["delivery_evidence"]["result"], "dry")
        # Even a pane that later moves cannot complete text that was never typed.
        self.advance_reviewer()
        self.assertEqual(self.ack.ack_tick(self.team), [])
        self.assertEqual(self.status(item), S.STATUS_DELIVERED)

    def test_a_stranger_on_the_pane_is_not_the_member(self):
        item = self.delivere("review the patch", target_member=REVIEWER)
        self.d.agents["term_r1"] = dict(self.d.agents["term_r1"],
                                        terminal_id="term_impostor",
                                        state_change_seq=self.d.agents["term_r1"]["state_change_seq"] + 5)
        self.assertEqual(self.ack.ack_tick(self.team), [])
        self.assertEqual(self.status(item), S.STATUS_DELIVERED)


class QuestionsWaitForTheirAnswer(Rig):
    def ask(self, prompt="is the build green?"):
        """Post the question to the board, queue it with that post's seq, deliver it."""
        seq = self._post(REVIEWER, kind="question", text=prompt)
        item = self.delivere(prompt, target_member=REVIEWER,
                             kind="question", metadata={"board_seq": seq})
        return item, seq

    def test_a_question_is_not_completed_by_pane_movement(self):
        item, _seq = self.ask()
        self.advance_reviewer()
        self.assertEqual(self.ack.ack_tick(self.team), [])
        self.assertEqual(self.status(item), S.STATUS_DELIVERED)

    def test_a_question_completes_on_the_members_answer(self):
        item, seq = self.ask()
        self._board_answer(REVIEWER, reply_to=seq, kind="answer", text="green as of 12:40")
        results = self.ack.ack_tick(self.team)
        self.assertEqual([r.item_id for r in results], [item["id"]])
        stored = self.state().items[item["id"]]
        self.assertEqual(stored["status"], S.STATUS_COMPLETED)
        self.assertEqual(stored["response"], "green as of 12:40")
        self.assertTrue(stored["completed_at"])

    def test_a_done_post_also_answers(self):
        item, seq = self.ask()
        self._board_answer(REVIEWER, reply_to=seq, kind="done", text="shipped")
        self.assertEqual([r.item_id for r in self.ack.ack_tick(self.team)], [item["id"]])
        self.assertEqual(self.status(item), S.STATUS_COMPLETED)

    def test_an_answer_to_another_post_does_not_count(self):
        item, seq = self.ask()
        self._board_answer(REVIEWER, reply_to=seq - 1, kind="answer", text="about the other thing")
        self.assertEqual(self.ack.ack_tick(self.team), [])
        self.assertEqual(self.status(item), S.STATUS_DELIVERED)

    def test_a_peer_answer_does_not_count(self):
        item, seq = self.ask()
        self._board_answer(WORKER, reply_to=seq, kind="answer", text="looks fine to me")
        self.assertEqual(self.ack.ack_tick(self.team), [])
        self.assertEqual(self.status(item), S.STATUS_DELIVERED)

    def test_a_note_reply_is_not_an_answer(self):
        item, seq = self.ask()
        self._board_answer(REVIEWER, reply_to=seq, kind="note", text="looking")
        self.assertEqual(self.ack.ack_tick(self.team), [])
        self.assertEqual(self.status(item), S.STATUS_DELIVERED)

    def test_a_question_without_a_board_post_falls_back_to_the_pane_rule(self):
        item = self.delivere("is the build green?", target_member=REVIEWER, kind="question")
        self.advance_reviewer()
        results = self.ack.ack_tick(self.team)
        self.assertEqual([r.item_id for r in results], [item["id"]])

    def test_board_seq_is_read_from_metadata(self):
        self.assertEqual(board_seq_of({"metadata": {"board_seq": 4}}), 4)
        self.assertIsNone(board_seq_of({"metadata": {"board_seq": True}}))
        self.assertIsNone(board_seq_of({}))

    def _post(self, author, kind, text, reply_to=None):
        return store.BoardStore(self.ts.team).append({
            "from": author, "from_kind": "codex" if author == REVIEWER else "claude",
            "origin": {"via": "cli", "verified": True}, "to": ["alpha-reviewer"],
            "kind": kind, "text": text, "reply_to": reply_to,
        })

    def _board_answer(self, author, reply_to, kind, text):
        self._post(author, kind, text, reply_to=reply_to)


class Sessions(Rig):
    def test_every_queue_session_is_acked(self):
        other = PromptQueue(self.ts.team, session="night", now=lambda: 1_800_000_000.0)
        item = other.enqueue("review", target_member=REVIEWER, requires_ack=False)
        self.delivery.delivery_tick(self.team)
        self.assertEqual(self.state().items[item["id"]]["status"], S.STATUS_DELIVERED)
        results = self.ack.ack_tick(self.team)
        self.assertEqual([r.item_id for r in results], [item["id"]])
        self.assertEqual(self.state().items[item["id"]]["status"], S.STATUS_COMPLETED)


if __name__ == "__main__":
    unittest.main()
