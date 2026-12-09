"""W-55 D1 regression: a SUSTAINED challenge must keep blocking approval.

The defect
----------
``work.apply_move`` records a chair's ``disposition=sustained`` against a
challenge as ``status="sustained"``. ``work.has_open_blocking_challenges``
blocks only ``status == "open"``. So a chair agreeing that a challenge is
VALID silently converts the item from "blocked" to "approvable" — the opposite
of what sustaining means.

Both the writer and the reader carry a comment saying a sustained challenge
"remains open and blocks". Only the comment was ever true.

This is the highest-severity of the four W-55 defects because it defeats the
gate that the whole adversarial-review mechanism rests on: a reviewer can be
forced to approve work whose challenge was upheld.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace

from herdr_team import work as W


def item_with(status, **kw):
    return SimpleNamespace(challenges=[dict({"id": 1, "status": status,
                                             "text": "t", "by": "x"}, **kw)])


class SustainedChallengeStillBlocksTests(unittest.TestCase):
    """D1: sustaining a challenge must not unlock approval."""

    def test_open_challenge_blocks(self):
        self.assertTrue(W.has_open_blocking_challenges(item_with("open")))

    def test_sustained_challenge_blocks(self):
        """THE DEFECT. A sustained challenge is one the chair upheld."""
        self.assertTrue(
            W.has_open_blocking_challenges(item_with("sustained")),
            "a sustained (upheld) challenge must still block approval; "
            "otherwise the gate inverts - agreeing a challenge is valid "
            "makes the item approvable")

    def test_sustained_challenge_is_listed_as_open(self):
        """open_challenges() feeds the refusal message, so it must include it."""
        names = [c["id"] for c in W.open_challenges(item_with("sustained"))]
        self.assertEqual(names, [1],
                         "a sustained challenge must appear in the refusal "
                         "message; otherwise the reviewer is told there is "
                         "nothing blocking")

    def test_overruled_and_withdrawn_do_not_block(self):
        """The two dispositions that genuinely clear a challenge."""
        for status in ("overruled", "withdrawn", "conceded", "disposed"):
            self.assertFalse(
                W.has_open_blocking_challenges(item_with(status)),
                "status=%r should not block approval" % (status,))
        # W-55 D3: ``answered`` is a pending-acceptance state and DOES block.
        # An evidence move answers the challenge; it does not accept it. If it
        # did not block, the party under challenge could clear its own
        # challenge unilaterally.
        self.assertTrue(
            W.has_open_blocking_challenges(item_with("answered")),
            "status='answered' must block until a chair or challenger disposes")

    def test_mixed_panel_blocks_on_the_sustained_one(self):
        item = SimpleNamespace(challenges=[
            {"id": 1, "status": "disposed"},
            {"id": 2, "status": "sustained"},
            {"id": 3, "status": "conceded"},
        ])
        self.assertTrue(W.has_open_blocking_challenges(item))
        self.assertEqual([c["id"] for c in W.open_challenges(item)], [2])

    def test_no_challenges_does_not_block(self):
        self.assertFalse(W.has_open_blocking_challenges(
            SimpleNamespace(challenges=[])))


class DispositionWritePathTests(unittest.TestCase):
    """D1/D3 write path: what ``_apply`` records for each move, through replay.

    The read predicate above is only half the contract. These drive the real
    event-replay path so the statuses it produces are pinned.
    """

    def _fresh_challenge(self):
        item = W.Item(id="W-1", title="t", requester="req", created_at="t0",
                      status=W.STATUS_IN_REVIEW, owner="own")
        item.brief = {}
        items = {"W-1": item}
        W._apply(items, {"op": W.OP_DELIBERATE, "id": "W-1", "at": "t1",
                         "by": "rev", "move": "challenge",
                         "text": "this is wrong"})
        return items["W-1"], items["W-1"].challenges[0]["id"]

    def _apply(self, item, **event):
        items = {"W-1": item}
        W._apply(items, dict({"op": W.OP_DELIBERATE, "id": "W-1",
                              "at": "tz", "by": "x"}, **event))
        return items["W-1"]

    def test_challenge_opens_blocking(self):
        item, _ = self._fresh_challenge()
        self.assertEqual(item.challenges[0]["status"], "open")
        self.assertTrue(W.has_open_blocking_challenges(item))

    def test_sustained_keeps_blocking(self):
        """D1 end to end: chair upholds -> still blocks."""
        item, cid = self._fresh_challenge()
        item = self._apply(item, move="disposition", disposition="sustained",
                           text="upheld", in_response_to=cid)
        self.assertEqual(item.challenges[0]["status"], "sustained")
        self.assertTrue(W.has_open_blocking_challenges(item),
                        "a sustained challenge must still block approval")

    def test_overruled_clears(self):
        item, cid = self._fresh_challenge()
        item = self._apply(item, move="disposition", disposition="overruled",
                           text="rejected", in_response_to=cid)
        self.assertFalse(W.has_open_blocking_challenges(item))

    def test_withdrawn_clears(self):
        item, cid = self._fresh_challenge()
        item = self._apply(item, move="disposition", disposition="withdrawn",
                           text="dropped", in_response_to=cid)
        self.assertFalse(W.has_open_blocking_challenges(item))

    def test_evidence_answers_the_challenge(self):
        """D3: an evidence move answers a challenge but does not clear it.

        The challenged party must not be able to clear its own challenge by
        asserting evidence. ``answered`` therefore still blocks; acceptance
        arrives only through a disposition (design A1: an applied revision
        closes what it answers, in the same act).
        """
        item, cid = self._fresh_challenge()
        item = self._apply(item, move="evidence", text="here is the evidence",
                           in_response_to=cid)
        self.assertEqual(item.challenges[0]["status"], "answered")
        self.assertIsNone(item.challenges[0]["disposition"],
                          "answering records no acceptance")
        self.assertTrue(W.has_open_blocking_challenges(item),
                        "an answered challenge still blocks until accepted")
        # A chair disposition then clears it.
        item = self._apply(item, move="disposition", text="accepted",
                           in_response_to=cid, disposition="accepted")
        self.assertEqual(item.challenges[0]["status"], "disposed")
        self.assertFalse(W.has_open_blocking_challenges(item))

    def test_concede_clears(self):
        item, cid = self._fresh_challenge()
        item = self._apply(item, move="concede", text="fair", in_response_to=cid)
        self.assertFalse(W.has_open_blocking_challenges(item))
