"""Peer asks and off-book work: the two states the item nudges cannot see."""
from __future__ import annotations

import time
import unittest
from datetime import datetime, timezone
from unittest import mock

from herdr_team import daemon as D
from herdr_team import nudge
from herdr_team import store
from herdr_team import work as W
from support import TempState, fake_agent
from test_daemon import make_daemon, post


def _epoch(ts: str) -> float:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp()


class _Base(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.d, self.api, self.clock = make_daemon(self.ts)
        self.d.scan_teams(force=True)
        self.wall = time.time()
        self.d.wall_clock = lambda: self.wall

    def records(self, event=None, to=None):
        recs = store.BoardStore(self.ts.team).read()
        return [r for r in recs
                if (event is None or r.get("event") == event)
                and (to is None or to in (r.get("to") or []))]

    def ask(self, to="alpha-reviewer", author="alpha-worker", kind="question", text="can you take this?"):
        seq = post(self.ts, to, text=text, author=author, kind=kind)
        rec = next(r for r in store.BoardStore(self.ts.team).read() if r.get("seq") == seq)
        self.wall = _epoch(rec["ts"])
        return seq

    def read_it(self, seq, member="alpha-reviewer", terminal="term_r1"):
        store.Cursors(self.ts.team).advance(member, seq, terminal, "cli")

    def cross_team_ask(self, link_id="m-1", other="beta"):
        """An ask this team sent across a link: the mirror row on our board."""
        return store.BoardStore(self.ts.team).append({
            "from": "alpha-worker", "from_kind": "claude", "from_pane": "w2:p2", "from_terminal": "term_w1",
            "from_gen": 1, "origin": {"via": "cli", "verified": True},
            "to": ["team:{}".format(other)], "kind": "question", "text": "can you take this?",
            "link": {"id": link_id, "from_team": "alpha", "to_team": other, "reply_to_id": None, "mirror": True},
        })

    def reply_on_the_other_board(self, delivered_seq, link_id="m-1", other="beta", author="beta-reviewer"):
        other_paths = self.ts.session.team(other)
        other_paths.root.mkdir(parents=True, exist_ok=True)
        store.BoardStore(other_paths).append({
            "from": "beta-worker", "from_kind": "claude", "origin": {"via": "cli", "verified": True},
            "to": ["team:alpha"], "kind": "question", "text": "ask from alpha",
            "link": {"id": link_id, "from_team": other, "to_team": "alpha"},
        })
        return store.BoardStore(other_paths).append({
            "from": author, "from_kind": "claude", "origin": {"via": "cli", "verified": True},
            "to": ["team:alpha"], "kind": "answer", "text": "on it", "reply_to": delivered_seq,
        })

    def reply(self, seq, author="alpha-reviewer"):
        return store.BoardStore(self.ts.team).append({
            "from": author, "from_kind": "codex", "from_pane": "w2:p1", "from_terminal": "term_r1",
            "from_gen": 1, "origin": {"via": "cli", "verified": True},
            "to": ["alpha-worker"], "kind": "answer", "text": "on it", "reply_to": seq,
        })

    def retract(self, seq, author="alpha-worker"):
        return store.BoardStore(self.ts.team).append({
            "from": author, "from_kind": "claude", "from_pane": "w2:p2", "from_terminal": "term_w1",
            "from_gen": 1, "origin": {"via": "cli", "verified": True},
            "to": ["alpha-reviewer"], "kind": "note", "text": "withdrawn", "retracts": seq,
        })


class PeerAskNudgeTests(_Base):
    def test_an_unread_peer_ask_is_left_to_the_unread_mail_ladder(self):
        self.ask()
        self.wall += 600
        self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])
        self.assertEqual(self.records("peer_ask"), [],
                         "unread is the mail ladder's; a second voice would duplicate it")

    def test_a_read_but_unanswered_ask_is_nudged_and_not_repeated(self):
        seq = self.ask()
        self.read_it(seq)
        self.wall += 600
        self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])
        records = self.records("peer_ask", to="alpha-reviewer")
        self.assertEqual(len(records), 1)
        text = records[0]["text"]
        self.assertIn("PEER ASK", text)
        self.assertIn("seq {}".format(seq), text)
        self.assertIn("alpha-worker", text)
        self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])
        self.assertEqual(len(self.records("peer_ask")), 1, "the same words again say nothing")

    def test_a_reply_clears_the_ask(self):
        seq = self.ask()
        self.read_it(seq)
        self.reply(seq)
        self.wall += 600
        self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])
        self.assertEqual(self.records("peer_ask"), [])

    def test_a_cross_team_ask_closes_when_answered_on_the_other_board(self):
        """The reply is on beta's board; alpha's tracker must follow the link."""
        seq = self.cross_team_ask()
        self.reply_on_the_other_board(delivered_seq=1)
        from herdr_team import peer_asks
        pending = [r.get("seq") for r in peer_asks.pending(self.ts.team)]
        self.assertNotIn(seq, pending, "the answer on the other board closes the ask")

    def test_an_unrelated_reply_on_the_other_board_does_not_close_it(self):
        seq = self.cross_team_ask()
        self.reply_on_the_other_board(delivered_seq=999)
        from herdr_team import peer_asks
        pending = [r.get("seq") for r in peer_asks.pending(self.ts.team)]
        self.assertIn(seq, pending)

    def test_a_retract_clears_the_ask(self):
        seq = self.ask()
        self.read_it(seq)
        self.retract(seq)
        self.wall += 600
        self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])
        self.assertEqual(self.records("peer_ask"), [])

    def test_a_one_line_reply_to_the_ask_clears_it(self):
        """The target's one-liner is enough: any kind, as long as it links the ask."""
        seq = self.ask()
        self.read_it(seq)
        store.BoardStore(self.ts.team).append({
            "from": "alpha-reviewer", "from_kind": "codex", "from_pane": "w2:p1",
            "from_terminal": "term_r1", "from_gen": 1, "origin": {"via": "cli", "verified": True},
            "to": ["alpha-worker"], "kind": "note", "text": "not mine: alpha-worker owns it",
            "reply_to": seq,
        })
        self.wall += 600
        self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])
        self.assertEqual(self.records("peer_ask"), [])

    def test_the_askers_own_follow_up_does_not_close_the_ask(self):
        seq = self.ask()
        self.read_it(seq)
        store.BoardStore(self.ts.team).append({
            "from": "alpha-worker", "from_kind": "claude", "from_pane": "w2:p2",
            "from_terminal": "term_w1", "from_gen": 1, "origin": {"via": "cli", "verified": True},
            "to": ["alpha-reviewer"], "kind": "note", "text": "any update?", "reply_to": seq,
        })
        self.wall += 600
        self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])
        self.assertEqual(len(self.records("peer_ask", to="alpha-reviewer")), 1)

    def test_the_sender_is_given_an_escalation_lane(self):
        seq = self.ask()
        self.read_it(seq)
        self.wall += 1000
        self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])
        escalations = self.records("peer_ask_escalate", to="alpha-worker")
        self.assertEqual(len(escalations), 1)
        self.assertIn("seq {}".format(seq), escalations[0]["text"])
        self.assertIn("Escalate", escalations[0]["text"])

    def test_the_target_reminder_is_bounded(self):
        seq = self.ask()
        self.read_it(seq)
        for _ in range(5):
            self.wall += 601
            self.clock.advance(601)
            self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])
        self.assertEqual(len(self.records("peer_ask")), D.PEER_ASK_MAX_TARGET_NUDGES)

    def test_a_silent_target_escalates_to_its_manager_until_answered(self):
        doc = store.read_json(self.ts.team.team_json)
        for m in doc["members"]:
            if m["name"] == "alpha-worker":
                m["manager"] = True
        store.write_json(self.ts.team.team_json, doc)
        self.d.scan_teams(force=True)
        seq = self.ask()
        self.read_it(seq)
        for _ in range(D.PEER_ASK_MAX_TARGET_NUDGES + 1):
            self.wall += 601
            self.clock.advance(601)
            self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])

        def silent():
            return [r for r in self.records("peer_ask_escalate", to="alpha-worker")
                    if "TARGET SILENT" in str(r.get("text"))]

        self.assertEqual(len(silent()), 1)
        # not repeated before the re-wake interval
        self.wall += 60
        self.clock.advance(60)
        self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])
        self.assertEqual(len(silent()), 1)
        # and told again after it: the manager lane does not go quiet
        self.wall += D.PEER_ASK_MANAGER_REWAKE_S + 1
        self.clock.advance(D.PEER_ASK_MANAGER_REWAKE_S + 1)
        self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])
        self.assertEqual(len(silent()), 2)
        # the target itself is still reminded, slowly, until it answers
        self.assertGreater(len(self.records("peer_ask")), D.PEER_ASK_MAX_TARGET_NUDGES,
                           "the target keeps getting the explicit answer command")
        self.assertIn("--reply-to", self.records("peer_ask")[-1]["text"])

    def test_a_question_to_the_operator_is_not_a_peer_ask(self):
        self.ask(to="human")
        self.wall += 600
        self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])
        self.assertEqual(self.records("peer_ask"), [])

    def test_a_role_ask_reaches_a_holder_that_joined_later(self):
        """``to_role`` is live: a holder that joined after the post is still addressed."""
        seq = store.BoardStore(self.ts.team).append({
            "from": "alpha-worker", "from_kind": "claude", "from_pane": "w2:p2",
            "from_terminal": "term_w1", "from_gen": 1, "origin": {"via": "cli", "verified": True},
            "to": ["all"], "to_role": "reviewer", "kind": "question", "text": "review this?",
        })
        rec = next(r for r in store.BoardStore(self.ts.team).read() if r.get("seq") == seq)
        self.wall = _epoch(rec["ts"]) + 600
        self.read_it(seq)
        self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])
        self.assertEqual(len(self.records("peer_ask", to="alpha-reviewer")), 1)

    def test_a_broadcast_ask_does_not_nag_every_member_but_escalates_to_the_sender(self):
        self.ask(to="all")
        self.wall += 1000
        self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])
        self.assertEqual(self.records("peer_ask"), [])
        escalations = self.records("peer_ask_escalate", to="alpha-worker")
        self.assertEqual(len(escalations), 1)
        self.assertIn("the team", escalations[0]["text"])

    def test_the_sender_learns_when_the_ask_is_still_unread(self):
        self.ask()
        self.wall += 650
        self.d._nudge_peer_asks_for_team(self.d.teams["alpha"])
        self.assertEqual(len(self.records("peer_ask_unread", to="alpha-worker")), 1)
        self.assertEqual(self.records("peer_ask"), [], "the unread ladder owns the target")

    def test_the_sweep_names_peer_asks_and_offbook_seats(self):
        doc = store.read_json(self.ts.team.team_json)
        for m in doc["members"]:
            if m["name"] == "alpha-reviewer":
                m["role"] = "lead"
                m["manager"] = True
        store.write_json(self.ts.team.team_json, doc)
        self.d.scan_teams(force=True)
        W.append(self.ts.team, {"op": W.OP_CREATE, "id": "W-1", "by": "human",
                                "at": "2026-10-31T00:00:00Z", "title": "real work"})
        self.ask()
        self.d.offbook_active_ms["alpha|alpha-worker"] = 700000
        self.d._nudge_manager_sweep_for_team(self.d.teams["alpha"])
        text = "".join(r["text"] for r in self.records("manager_sweep"))
        self.assertIn("peer asks unanswered", text)
        self.assertIn("seats working with no work item", text)
        self.assertIn("alpha-worker", text)

    def test_the_sweep_names_a_backlog(self):
        doc = store.read_json(self.ts.team.team_json)
        for m in doc["members"]:
            if m["name"] == "alpha-reviewer":
                m["role"] = "lead"
                m["manager"] = True
        store.write_json(self.ts.team.team_json, doc)
        self.d.scan_teams(force=True)
        W.append(self.ts.team, {"op": W.OP_CREATE, "id": "W-1", "by": "human",
                                "at": "2026-10-31T00:00:00Z", "title": "real work"})
        for i in range(D.BACKLOG_SWEEP_AFTER + 1):
            post(self.ts, "alpha-worker", text="m{}".format(i), author="alpha-reviewer", kind="note")
        self.d._nudge_manager_sweep_for_team(self.d.teams["alpha"])
        text = "".join(r["text"] for r in self.records("manager_sweep"))
        self.assertIn("backlog:", text)
        self.assertIn("alpha-worker: {} unread".format(D.BACKLOG_SWEEP_AFTER + 1), text)
        self.assertIn("oldest", text)


class PriorityMailTests(_Base):
    """Mail that answers the member's own ask is priority mail for the gate."""

    def test_priority_replies_names_the_asker(self):
        from herdr_team import peer_asks
        ask = self.ask(to="alpha-reviewer", author="alpha-worker")
        answer = self.reply(ask, author="alpha-reviewer")
        closed = peer_asks.priority_replies(self.ts.team)
        self.assertEqual(closed.get("alpha-worker"), {answer})
        self.assertNotIn("alpha-reviewer", closed)

    def test_a_reply_to_another_seats_ask_is_that_seats_mail(self):
        from herdr_team import peer_asks
        ask = self.ask(to="alpha-worker", author="alpha-reviewer")
        answer = self.reply(ask, author="alpha-worker")
        closed = peer_asks.priority_replies(self.ts.team)
        self.assertEqual(closed.get("alpha-reviewer"), {answer})
        self.assertNotIn("alpha-worker", closed)

    def test_a_parent_outside_the_window_falls_back_to_the_addressing(self):
        from herdr_team import peer_asks
        ask = self.ask(to="alpha-reviewer", author="alpha-worker")
        answer = self.reply(ask, author="alpha-reviewer")
        # the ask is out of the window: the reply's addressing still says who it answers
        narrowed = peer_asks.priority_replies(self.ts.team, lookback=1)
        self.assertIn(answer, narrowed.get("alpha-worker", set()))

    def test_an_answer_without_a_thread_link_is_still_attributed(self):
        from herdr_team import peer_asks
        answer = store.BoardStore(self.ts.team).append({
            "from": "alpha-reviewer", "from_kind": "codex", "from_pane": "w2:p1", "from_terminal": "term_r1",
            "from_gen": 1, "origin": {"via": "cli", "verified": True},
            "to": ["alpha-worker"], "kind": "answer", "text": "here is the verdict",
        })
        attributed = peer_asks.priority_replies(self.ts.team)
        self.assertIn(answer, attributed.get("alpha-worker", set()))

    def test_the_pending_work_is_priority_only_for_my_own_answer(self):
        ask = self.ask(to="alpha-reviewer", author="alpha-worker")
        answer = self.reply(ask, author="alpha-reviewer")
        team = self.d.teams["alpha"]
        self.assertTrue(self.d._pending_work(team, D.Pending(first_ms=0, seqs=[answer]), 0, "alpha-worker").priority)
        self.assertFalse(self.d._pending_work(team, D.Pending(first_ms=0, seqs=[ask]), 0, "alpha-worker").priority)


class OffBookTests(_Base):
    def working(self, status="working"):
        self.d.agents["term_w1"] = fake_agent("w2:p2", "term_w1", "claude", "alpha-worker", status=status)

    def hold_item(self):
        W.append(self.ts.team, {"op": W.OP_CREATE, "id": "W-1", "by": "human",
                                "at": "2026-10-31T00:00:00Z", "title": "real work",
                                "owner": "alpha-worker"})

    def ticks(self, seconds, step=60):
        """Advance the clock in tick-sized steps, running the off-book check each time."""
        done = 0
        while done < seconds:
            chunk = min(step, seconds - done)
            self.clock.advance(chunk)
            self.d._nudge_offbook_work(self.d.teams["alpha"])
            done += chunk

    def test_working_with_no_item_is_nudged_once_after_the_threshold(self):
        self.working()
        self.ticks(600)
        self.assertEqual(self.records("work_offbook"), [], "a fresh working state is too young to judge")
        self.ticks(60)
        records = self.records("work_offbook", to="alpha-worker")
        self.assertEqual(len(records), 1)
        self.assertIn("hold no work item", records[0]["text"])
        self.assertIn("Post to them", records[0]["text"])
        self.ticks(120)
        self.assertEqual(len(self.records("work_offbook")), 1, "deduped until the re-wake interval")

    def test_a_seat_holding_an_item_is_not_off_book(self):
        self.working()
        self.hold_item()
        self.ticks(660)
        self.assertEqual(self.records("work_offbook"), [])

    def test_an_idle_seat_is_left_to_the_idle_nudge(self):
        self.working(status="idle")
        self.ticks(660)
        self.assertEqual(self.records("work_offbook"), [])

    def test_a_turn_boundary_pauses_the_clock_instead_of_restarting_it(self):
        """An agent goes idle between turns; two spells add up instead of restarting."""
        self.working()
        self.ticks(300)
        self.working(status="idle")
        self.ticks(60)
        self.working()
        self.ticks(360)
        self.assertEqual(len(self.records("work_offbook")), 1)

    def test_a_long_idle_gap_resets_the_clock(self):
        self.working()
        self.ticks(300)
        self.working(status="idle")
        self.ticks(240)
        self.working()
        self.ticks(300)
        self.assertEqual(self.records("work_offbook"), [],
                         "after a long gap only the new spell counts, and it is under the threshold")

    def test_recent_board_activity_counts_as_active(self):
        """A seat that posted recently is active even if its pane reads idle between turns."""
        self.working(status="idle")
        post(self.ts, "alpha-reviewer", author="alpha-worker", kind="note")
        self.ticks(660)
        self.assertEqual(len(self.records("work_offbook", to="alpha-worker")), 1)

    def test_the_seat_is_nudged_again_after_the_rewake_interval(self):
        self.working()
        self.ticks(660)
        self.assertEqual(len(self.records("work_offbook")), 1)
        self.ticks(1800)
        self.assertEqual(len(self.records("work_offbook")), 2)


class ThreadSpanTests(_Base):
    def test_spans_group_by_thread_and_merge_contiguous(self):
        team = self.d.teams["alpha"]
        team.reply_to = {2: 1, 5: 2, 9: 8}
        self.assertEqual(self.d._thread_spans(team, [1, 2, 5, 9]), [(1, 5), (9, 9)])
        team.reply_to = {}
        self.assertEqual(self.d._thread_spans(team, [3, 1, 2]), [(1, 3)])

    def test_the_nudge_text_shows_thread_spans(self):
        line = nudge.nudge_text("alpha-worker", [1, 2, 9], 1, spans=[(1, 2), (9, 9)])
        self.assertIn("(seq 1-2, 9)", line)

    def test_a_reply_in_a_landed_thread_does_not_earn_a_follow_up(self):
        team = self.d.teams["alpha"]
        team.reply_to = {2: 1}
        pending = D.Pending(seqs=[1], landed_ms=1000.0, landed_seq_max=1)
        team.pending["alpha-worker"] = pending
        self.d._add_pending(team, "alpha-worker", 2, False, "alpha-reviewer", 2000.0)
        self.assertFalse(pending.follow_up_due)
        self.assertIn(2, pending.seqs, "the post is still carried; only the immediate re-send is skipped")

    def test_a_post_in_a_new_thread_still_earns_a_follow_up(self):
        team = self.d.teams["alpha"]
        pending = D.Pending(seqs=[1], landed_ms=1000.0, landed_seq_max=1)
        team.pending["alpha-worker"] = pending
        self.d._add_pending(team, "alpha-worker", 3, False, "alpha-reviewer", 2000.0)
        self.assertTrue(pending.follow_up_due)


class PriorityTests(_Base):
    def test_the_pending_keeps_the_highest_tier(self):
        team = self.d.teams["alpha"]
        self.d._add_pending(team, "alpha-worker", 1, False, "x", 0.0, priority=1)
        self.d._add_pending(team, "alpha-worker", 2, False, "x", 0.0, priority=2)
        self.d._add_pending(team, "alpha-worker", 3, False, "x", 0.0, priority=0)
        self.assertEqual(team.pending["alpha-worker"].priority, 2)

    def test_delivery_order_is_priority_then_age(self):
        team = self.d.teams["alpha"]
        team.pending["alpha-worker"] = D.Pending(seqs=[5], priority=0, first_ms=100.0)
        team.pending["alpha-reviewer"] = D.Pending(seqs=[6], priority=3, first_ms=900.0)
        with mock.patch.object(self.d, "_evaluate_member") as ev:
            self.d.evaluate_pending()
        names = [c.args[1].get("name") for c in ev.call_args_list]
        self.assertEqual(names, ["alpha-reviewer", "alpha-worker"])


class DigestTests(_Base):
    def fill(self, n, kind="note"):
        return [post(self.ts, "alpha-worker", text="m{}".format(i), kind=kind) for i in range(n)]

    def test_a_large_backlog_becomes_one_digest(self):
        seqs = self.fill(D.DIGEST_AFTER - 1)
        seqs.append(post(self.ts, "alpha-worker", kind="request"))
        line = self.d._lines_for_pending(self.d.teams["alpha"], "alpha-worker", D.Pending(seqs=seqs), False)[0]
        self.assertTrue(line.startswith("[herdr-team digest]"))
        self.assertIn("{} unread board posts".format(D.DIGEST_AFTER), line)
        self.assertIn("1 ask(s)", line)
        self.assertIn("oldest", line)

    def test_a_small_backlog_keeps_the_span(self):
        seqs = self.fill(2)
        line = self.d._lines_for_pending(self.d.teams["alpha"], "alpha-worker", D.Pending(seqs=seqs), False)[0]
        self.assertTrue(line.startswith("[herdr-team nudge]"))
        self.assertIn("(seq {}-{})".format(seqs[0], seqs[-1]), line)


if __name__ == "__main__":
    unittest.main()
