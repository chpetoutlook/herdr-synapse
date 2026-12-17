"""test_auto_reply.py — automated operator reply (0.23.0).

Covers the code path extracted from daemon.py into herdr_team.auto_reply:

* the record shape posted for operator-addressed posts (from ``human``,
  origin ``schedule`` verified, naming the automation),
* that an answer closes its ask -- and only that ask,
* the loop guard that never answers its own ``AUTO-REPLY`` notice,
* the bounded retry around the board write.

``test_daemon.py`` and ``test_asks.py`` cover no part of this path: an
unconditional sweep of the tests tree found no reference to ``auto_reply``,
``AUTO_REPLY`` or ``_auto_reply_for_human_message`` anywhere in the suite,
so the acceptance gate ("a test that fails if the loop guard or the retry
is removed") starts here.
"""
from __future__ import annotations

import unittest
from unittest import mock

from herdr_team import auto_reply, asks, daemon as D, identity, ledger, store
from support import TempState

MEMBER = "alpha-worker"
LEAD = "alpha-reviewer"


def member_question(to="human", kind="question"):
    """A member record addressed to the operator."""
    return {
        "from": MEMBER,
        "from_kind": "claude",
        "from_terminal": "w2:p2",
        "from_gen": 1,
        "origin": {"via": "cli", "verified": True},
        "to": [to] if isinstance(to, str) else list(to),
        "kind": kind,
        "text": "please review this notice",
    }


def team_state(ts):
    team = D.TeamState(name=ts.team_name, paths=ts.team,
                       ledger=ledger.Ledger(ts.team))
    return team


class RecordShapeTests(unittest.TestCase):
    """The posted record must be the operator's audit trail: human author,
    schedule origin naming this automation, verified, reply_to the ask."""

    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.team = team_state(self.ts)

    def test_post_auto_reply_writes_operator_record_and_closes_the_ask(self):
        rec = member_question()
        seq = store.BoardStore(self.ts.team).append(rec)
        rec["seq"] = seq  # append returns seq but does not mutate the dict
        self.assertEqual([r["seq"] for r in asks.pending(self.team.paths)], [seq])

        ok = auto_reply.post_auto_reply(
            self.team, rec, self.ts.session, now=0.0, lead=LEAD)
        self.assertTrue(ok)

        # Ask close, and only this ask's close: answered_by points at seq.
        # Re-read the real board record and assert the operator shape.
        records = store.BoardStore(self.ts.team).read()
        posted = records[-1]
        self.assertEqual(posted["from"], "human")
        self.assertEqual(posted["kind"], "answer")
        self.assertEqual(posted["reply_to"], seq)
        o = posted["origin"]
        self.assertEqual(o["via"], identity.VIA_SCHEDULE)
        self.assertTrue(o["verified"])
        self.assertEqual(o["schedule"], "auto-reply")
        self.assertEqual(o["scheduled_by"], "synapse-daemon")
        self.assertTrue(posted["text"].startswith("AUTO-REPLY (operator):"))
        self.assertEqual(posted["event"], None)

        # The ask it answered is no longer pending; nothing else's state changed.
        self.assertEqual([r["seq"] for r in asks.pending(self.team.paths)], [])

    def test_posted_text_states_the_delegation_path_and_its_limit(self):
        rec = member_question()
        rec["seq"] = 1
        ok = auto_reply.post_auto_reply(
            self.team, rec, self.ts.session, now=0.0, lead=LEAD)
        self.assertTrue(ok)
        posted = store.BoardStore(self.ts.team).read()[-1]
        self.assertIn("may proceed when a manager or lead verifies it safe", posted["text"])
        self.assertIn("carries no grant and cannot approve an irreversible step", posted["text"])
        self.assertIn(LEAD, posted["text"])


class LoopGuardTests(unittest.TestCase):
    """The automation must never answer its own AUTO-REPLY notice (daemon.py:6467)."""

    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.team = team_state(self.ts)
        self.d = object.__new__(D.Daemon)
        self.d.log = lambda *a, **k: None
        self.d.layout = self.ts.session

    def test_auto_reply_text_is_never_posted_twice(self):
        posted = []

        def fake_post(*a, **k):
            posted.append(True)
            return True

        with mock.patch.object(auto_reply, "post_auto_reply", side_effect=fake_post):
            rec = dict(member_question())
            rec["seq"] = 1  # must pass the isinstance(seq, int) check to reach the loop guard
            rec["text"] = "AUTO-REPLY (operator): your message #99 to the operator received."
            result = self.d._auto_reply_for_human_message(self.team, rec, now=0.0)
        self.assertIsNone(result)
        self.assertEqual(posted, [], "loop guard fired: post_auto_reply must not run")


class RetryTests(unittest.TestCase):
    """The board write retries exactly AUTO_REPLY_ATTEMPTS times then gives up."""

    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.team = team_state(self.ts)
        self.d = object.__new__(D.Daemon)
        self.d.log = lambda *a, **k: None
        self.d.layout = self.ts.session

    def test_bounded_retry_tries_three_times(self):
        rec = member_question()
        rec["seq"] = 1  # must pass the isinstance(seq, int) check to reach post_auto_reply
        with mock.patch.object(auto_reply, "post_auto_reply", return_value=False) as m:
            result = self.d._auto_reply_for_human_message(
                self.team, rec, now=0.0)
        self.assertIsNone(result)
        self.assertEqual(
            m.call_count, 3,
            "bounded retry must try exactly AUTO_REPLY_ATTEMPTS (3) times")


class RealRequestGateTests(unittest.TestCase):
    """Only a member's real ask is answered (asks.is_ask) - defect b of #19187.

    A system notice and a completion report are queued for the operator, never
    replied to; a question is still answered.
    """

    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.team = team_state(self.ts)
        self.d = object.__new__(D.Daemon)
        self.d.log = lambda *a, **k: None
        self.d.layout = self.ts.session

    def _run(self, rec):
        rec = dict(rec)
        rec["seq"] = 1
        with mock.patch.object(auto_reply, "post_auto_reply", return_value=True) as m:
            self.d._auto_reply_for_human_message(self.team, rec, now=0.0)
        return m.call_count

    def test_a_system_toast_is_not_answered(self):
        self.assertEqual(self._run({
            "from": "system", "kind": "system", "event": "toast",
            "to": ["human"], "text": "toast shown",
        }), 0)

    def test_a_member_report_is_not_answered(self):
        self.assertEqual(self._run(member_question(kind="done")), 0)
        self.assertEqual(self._run(member_question(kind="note")), 0)

    def test_a_member_question_is_answered(self):
        self.assertEqual(self._run(member_question()), 1)

    def test_a_delegated_members_question_is_answered(self):
        """Operator ruling 2026-12-12: a delegate seat's ask gets the auto-reply."""
        rec = member_question()
        rec["origin"] = {"via": "cli", "verified": True,
                         "operator": {"granted_at": "2026-10-31T00:00:00Z",
                                      "expires_at": None}}
        self.assertEqual(self._run(rec), 1)


class AskCloseTests(unittest.TestCase):
    """An answer closes only the ask it replies to (``for that event only``)."""

    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.team = team_state(self.ts)
        self.store = store.BoardStore(self.ts.team)

    def test_answer_closes_only_its_own_ask(self):
        first = self.store.append(member_question(to="human"))
        second = self.store.append(member_question(to="human"))
        self.assertEqual(
            [r["seq"] for r in asks.pending(self.team.paths)], [second, first])

        ask = self.store.read()[-2]  # the first ask: reply target of the answer
        ok = auto_reply.post_auto_reply(
            self.team, ask, self.ts.session, now=0.0, lead=LEAD)
        self.assertTrue(ok)

        pending = [r["seq"] for r in asks.pending(self.team.paths)]
        self.assertEqual(pending, [second],
                         "answered_by closes the ask it replies to, and nothing else")
        self.assertEqual(asks.answered_by(self.store.read()[-1]), first)

    def test_a_system_shaped_reply_does_not_close_the_ask(self):
        """The W-98 record-shape verdict's control (the negative direction).

        Only the operator closes an ask. A ``from=system`` notice that carries
        ``reply_to`` the ask still leaves it pending -- ``answered_by`` returns
        None for a system author. The current automation deliberately avoids
        this: it writes ``from=human`` with ``origin.via=schedule`` verified
        (the shape ``test_post_auto_reply_...`` above asserts DOES close its
        ask). Measured against the live board: all 480 ``origin.via=schedule``
        auto-reply records are ``from=human``; every ``from=system`` notice sits
        beside its ask still pending.
        """
        ask_seq = self.store.append(member_question(to="human"))
        self.store.append({
            "from": "system", "from_kind": "system",
            "origin": {"via": "system", "verified": True},
            "to": [MEMBER], "kind": "system", "event": "member_gone",
            "text": "synapse-opencode is missing", "reply_to": ask_seq,
        })
        # The system-shaped reply does not close its ask ...
        still_pending = [r["seq"] for r in asks.pending(self.team.paths)]
        self.assertIn(ask_seq, still_pending,
                      "a system-shaped reply must NOT close the ask it targets")
        # ... and answered_by agrees it counts for nothing.
        self.assertIsNone(asks.answered_by(self.store.read()[-1]))


if __name__ == "__main__":
    unittest.main()
