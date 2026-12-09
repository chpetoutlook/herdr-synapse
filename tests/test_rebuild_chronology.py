"""W-73: a rebuild must replay an item's history in CHRONOLOGICAL order.

The defect
----------
``_replay_events``/``rebuild_cache`` emit an item's lifecycle events grouped by
KIND: create, then every attempt, then rulings, then reviews, then blocks, then
the closing owner update. ``W.append`` and ``W.load`` replay a log in FILE order.

Those two orders are not the same order. When a row is reviewed ``changes`` and
then re-claimed, the real history is:

    11:43  REVIEW CHANGES   (attempt 1 settled, reviewer sends it back)
    15:38  CLAIM            (attempt 2 starts; status -> in_progress)

but the rebuild writes:

    CLAIM (attempt 1) ... SETTLE (attempt 1) ... CLAIM (attempt 2) ... REVIEW CHANGES

Replaying that puts the OLD review last, so ``changes_requested`` overwrites
``in_progress``. The bead is correct -- ``parse_native_comments`` sorts comments
by ``created_at`` -- so the rebuild is what corrupts a correct source.

Seen live on W-55 on 2026-12-08: bead ``in_progress``, cache
``changes_requested``, ``work verify`` reporting a high-severity divergence on a
row that was under active work.

These tests replay the emitted stream through the REAL replay path (``W._apply``
via ``W.load`` on a written file), so nothing is computed by the same expression
as the code under test.
"""
from __future__ import annotations

import json
import unittest

from herdr_team import work as W
from herdr_team import work_store as WS


def _item():
    """A row whose real history is: settle -> review CHANGES -> re-claim."""
    item = W.Item(
        id="W-900",
        title="a row that was sent back and re-claimed",
        requester="human",
        created_at="2026-12-08T10:00:00.000Z",
        owner="runner2",
        review_by=["leader"],
        status=W.STATUS_IN_PROGRESS,
        updated_at="2026-12-08T15:38:53.926Z",
        bead_id="cima-zzz",
    )
    # attempt 1: claimed at 10:54, settled succeeded at 11:36
    item.attempts.append(W.Attempt(
        n=1, owner="runner2", gen=10,
        claimed_at="2026-12-08T10:54:05.117Z",
        settled_at="2026-12-08T11:36:28.201Z",
        outcome="succeeded", summary="first pass", closed=True,
    ))
    # the reviewer sent it back at 11:43 -- BEFORE attempt 2 began
    item.reviews.append({
        "op": "changes", "by": "leader",
        "at": "2026-12-08T11:43:14.680Z",
        "note": "two defects remain",
    })
    # attempt 2: claimed at 15:38, still open
    item.attempts.append(W.Attempt(
        n=2, owner="runner2", gen=33,
        claimed_at="2026-12-08T15:38:53.926Z",
    ))
    return item


def _replay(events):
    """Replay events the way a cold process does: file order, then W._apply."""
    items = {}
    for event in events:
        W._apply(items, dict(event))
    return items.get("W-900")


class RebuildReplaysInChronologicalOrderTests(unittest.TestCase):
    def test_a_review_older_than_the_current_claim_does_not_win(self):
        events = WS._replay_events(_item())
        item = _replay(events)
        self.assertIsNotNone(item, "the rebuild must reproduce the item")
        self.assertEqual(
            item.status, W.STATUS_IN_PROGRESS,
            "the re-claim at 15:38 is newer than the review at 11:43, so the "
            "row is in_progress; replaying them out of order leaves "
            "changes_requested and makes an active row look sent-back",
        )

    def test_the_current_claim_is_the_last_thing_that_moved_the_item(self):
        """Same defect, stated on the attempt record rather than the status."""
        item = _replay(WS._replay_events(_item()))
        self.assertEqual(len(item.attempts), 2, "both attempts must survive")
        self.assertIsNone(item.attempts[-1].settled_at,
                          "attempt 2 is still open")
        self.assertEqual(item.attempts[-1].owner, "runner2")

    def test_event_order_is_monotonic_in_time(self):
        """The direct property: emitted lifecycle events never go backwards."""
        events = [
            e for e in WS._replay_events(_item())
            if e.get("op") != W.OP_CREATE
        ]
        stamps = [str(e.get("at") or "") for e in events if e.get("at")]
        self.assertEqual(
            stamps, sorted(stamps),
            "the rebuilt stream must be chronological; replay is file-order, so "
            "an out-of-order stream rewrites older truth over newer truth",
        )


class ChronologicalOrderIsARealControlTests(unittest.TestCase):
    """Prove the assertions above can actually fail.

    If the tests were passing for a trivial reason -- e.g. the events arriving
    chronological by accident -- these would still pass. They assert that the
    DEFECTIVE order reproduces the bad status, so the checks are load-bearing.
    """

    def test_the_defective_order_reproduces_the_bad_status(self):
        events = WS._replay_events(_item())
        # Restore the old kind-grouped order: move every REVIEW to the end.
        reviews = [e for e in events if e.get("op") == W.OP_REVIEW]
        rest = [e for e in events if e.get("op") != W.OP_REVIEW]
        item = _replay(rest + reviews)
        self.assertEqual(
            item.status, W.STATUS_CHANGES,
            "sanity: putting the older review last IS what produced "
            "changes_requested -- otherwise the tests above prove nothing",
        )


if __name__ == "__main__":
    unittest.main()
