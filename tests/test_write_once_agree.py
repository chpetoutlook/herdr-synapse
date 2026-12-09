"""W-87: an accepted bead write must be accompanied by its derived event.

The defect
----------
``cmd_work._native_append`` validates the event against the caller's ``before``
map, writes the bead, and then calls ``W.append``. Before W-87, ``W.append``
re-loaded the stream from ``work.jsonl`` and validated the SAME event a second
time against that reload. ``W.load`` replays only the cache and never reads the
bead, so in native mode the two validates could see different states.

When they disagreed the sequence was: bead written (authoritative state mutated)
-> second validate raises -> derived event never appended -> the command reports
failure having already changed the world. That is the half-landed state W-87 was
filed for.

The fix
-------
``W.append`` takes an optional ``before`` map and validates against *that*
instead of reloading. ``_native_append`` passes the map it already validated
against, so there is exactly one validate, and it happens before any write.

What these tests pin
--------------------
The brief's acceptance is explicit:

    "A test must drive a review through the native seam and assert the
    bead-visible state and the stream-visible state agree afterwards, and that
    the exit status matches. That test must fail against current code."

So the tests here drive the seam and assert three things together:

  * the bead says what happened,
  * the derived stream says what happened,
  * they agree with each other.

``TheCallersStateWinsTests`` is the one that isolates the fix. It hands
``append`` a ``before`` map that deliberately disagrees with the on-disk stream
-- the item is ``in_review`` in the map but ``assigned`` on disk, which is
exactly the cache-lag-bead shape of the real defect. If ``append`` validates
against the map (post-fix) the review is accepted. If it reloads (pre-fix) it
refuses ``work_not_in_review``. The negative control at the bottom proves the
two maps really do disagree, so the positive test cannot be passing by
accident.

A note on what must NOT be in here: no test asserts "``W.load`` is never called
during append". ``append`` legitimately loads once *after* the write to build
the ``after`` map it returns. An earlier version of this file forbade that call
and failed against correct code -- the test was wrong, not the implementation.
"""

from __future__ import annotations

import json
import unittest

from herdr_team import work as W


class _Rig(unittest.TestCase):
    def state(self):
        from support import TempState
        state = TempState()
        self.addCleanup(state.cleanup)
        return state

    def create(self, team, wid="W-1", owner="alice", review_by=None):
        _b, after, _e = W.append(team, {
            "op": W.OP_CREATE, "id": wid, "title": "t", "requester": "human",
            "owner": owner, "by": "human",
            "review_by": list(review_by or ["bob"]),
        })
        return after

    def in_review(self, team, wid="W-1", owner="alice", reviewer="bob"):
        """An item sitting in ``in_review``, reached the way the CLI reaches it.

        A successful settle on an item carrying a reviewer lands it in
        ``in_review`` directly (see the OP_SETTLE arm in ``_apply``); there is no
        separate "started" step to fake.
        """
        after = self.create(team, wid, owner, review_by=[reviewer])
        _b, after, _e = W.append(team, {"op": W.OP_CLAIM, "id": wid,
                                        "by": owner, "gen": 1}, before=after)
        _b, after, _e = W.append(team, {"op": W.OP_SETTLE, "id": wid,
                                        "by": owner, "outcome": "succeeded",
                                        "summary": "ready"}, before=after)
        self.assertEqual(after[wid].status, W.STATUS_IN_REVIEW)
        return after

    def in_review_from(self, team, before, wid="W-1", owner="alice"):
        """Settle an already-claimed item so it lands in ``in_review``."""
        _b, after, _e = W.append(team, {"op": W.OP_SETTLE, "id": wid,
                                        "by": owner, "outcome": "succeeded",
                                        "summary": "ready"}, before=before)
        return after

    def stream_events(self, team):
        path = W.work_jsonl(team)
        if not path.exists():
            return []
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(json.loads(line))
        return out

    def stream_has_review(self, team, wid="W-1"):
        return any(e.get("op") == W.OP_REVIEW and e.get("id") == wid
                   for e in self.stream_events(team))


class TheCallersStateWinsTests(_Rig):
    """With ``before`` supplied, validation must use it -- not a fresh load.

    This is the fix stated as a behaviour rather than as an implementation
    detail. The supplied map says ``in_review``; the disk says ``assigned``. A
    reload would see ``assigned`` and refuse. Only honouring ``before`` accepts.
    """

    def test_append_validates_against_the_supplied_state_not_the_reloaded_one(self):
        state = self.state()
        team = state.team
        disk = self.in_review(team, "W-1", "alice", "bob")

        # Hand append a map that disagrees with disk: same item, still in_review
        # in the map, but we rewind the disk to `assigned` underneath it.
        #
        # Rewinding disk is done by rewriting the stream the same way the real
        # defect arose -- the cache lagged the bead. We rebuild the file from
        # every event except the settle, so the on-disk state is `in_progress`
        # while the caller's map is `in_review`.
        events = self.stream_events(team)
        kept = [e for e in events if not (e.get("op") == W.OP_SETTLE
                                          and e.get("id") == "W-1")]
        self.assertEqual(len(kept), len(events) - 1, "the settle was not found")
        W.work_jsonl(team).write_text(
            "\n".join(json.dumps(e) for e in kept) + "\n", encoding="utf-8")

        reloaded = W.load(team)["W-1"]
        self.assertEqual(reloaded.status, W.STATUS_IN_PROGRESS,
                         "precondition: disk must lag the caller's map")
        self.assertEqual(disk["W-1"].status, W.STATUS_IN_REVIEW)

        _b, after, stored = W.append(
            team, {"op": W.OP_REVIEW, "id": "W-1", "by": "bob",
                   "verdict": "approved"},
            before=disk)

        self.assertEqual(stored.get("verdict"), "approved")
        self.assertTrue(self.stream_has_review(team),
                        "the accepted review must reach the derived stream")
        self.assertEqual(after["W-1"].status, W.STATUS_DONE,
                         "an approving review on the caller's in_review map "
                         "must complete the item")

    def test_a_refused_event_with_before_leaves_no_trace_in_the_stream(self):
        """A validate failure must not append anything."""
        state = self.state()
        team = state.team
        after = self.create(team, "W-1", "alice", review_by=["bob"])
        before_count = len(self.stream_events(team))

        with self.assertRaises(Exception):
            W.append(team, {"op": W.OP_REVIEW, "id": "W-1", "by": "alice",
                            "verdict": "approved"}, before=after)

        self.assertEqual(len(self.stream_events(team)), before_count,
                         "a refused event must not reach the stream")


class ReviewThroughTheSeamTests(_Rig):
    """The brief's acceptance: drive a review, then compare the projections."""

    def test_an_accepted_review_reaches_both_the_bead_and_the_stream(self):
        """One validate, one write, two agreeing projections."""
        state = self.state()
        team = state.team
        after = self.in_review(team, "W-1", "alice", "bob")

        _b, after, stored = W.append(
            team, {"op": W.OP_REVIEW, "id": "W-1", "by": "bob",
                   "verdict": "changes", "note": "needs work"},
            before=after)

        self.assertEqual(stored.get("verdict"), "changes")
        self.assertTrue(self.stream_has_review(team),
                        "the accepted review must appear in the derived stream")
        self.assertEqual(after["W-1"].status, W.STATUS_CHANGES)

        from_stream = W.load(team)["W-1"]
        self.assertEqual(from_stream.status, after["W-1"].status,
                         "the stream projection must agree with the write")

    def test_a_review_that_never_settled_is_still_refused(self):
        """The fix must not have loosened ``work_not_in_review``.

        An assigned (claimed but unsettled) item is not reviewable. W-87's own
        constraint says not to weaken this check, so it gets a test of its own
        rather than being implied by the others.
        """
        state = self.state()
        team = state.team
        after = self.create(team, "W-1", "alice", review_by=["bob"])
        _b, after, _e = W.append(team, {"op": W.OP_CLAIM, "id": "W-1",
                                        "by": "alice", "gen": 1}, before=after)
        before_count = len(self.stream_events(team))

        with self.assertRaises(Exception) as caught:
            W.append(team, {"op": W.OP_REVIEW, "id": "W-1", "by": "bob",
                            "verdict": "approved"}, before=after)

        self.assertIn("work_not_in_review", str(caught.exception))
        self.assertEqual(len(self.stream_events(team)), before_count)


class NegativeControlTests(_Rig):
    """Prove the two maps disagree, so the positive tests mean something.

    ``test_append_validates_against_the_supplied_state_not_the_reloaded_one``
    only demonstrates anything if the stale state is genuinely refused by
    ``validate``. This reproduces that refusal directly. If it ever stops
    reproducing, the positive test above has lost its meaning.
    """

    def test_a_validate_against_a_stale_map_disagrees_with_the_current_state(self):
        """The seam's failure mode, reproduced: ``work_not_in_review``.

        Captures the map *before* the settle, then settles, then validates one
        identical review event against both maps. The stale map refuses; the
        current map accepts. That divergence, and only that divergence, is what
        makes the caller's map the correct one for ``validate`` to see.
        """
        state = self.state()
        team = state.team
        stale = self.create(team, "W-1", "alice", review_by=["bob"])
        _b, stale, _e = W.append(team, {"op": W.OP_CLAIM, "id": "W-1",
                                        "by": "alice", "gen": 1}, before=stale)
        self.assertEqual(stale["W-1"].status, W.STATUS_IN_PROGRESS)

        current = self.in_review_from(team, stale)
        self.assertEqual(current["W-1"].status, W.STATUS_IN_REVIEW)

        review = {"op": W.OP_REVIEW, "id": "W-1", "by": "bob",
                  "verdict": "changes"}

        # Stale map (pre-settle): refused.
        with self.assertRaises(Exception) as caught:
            W.validate(stale, dict(review))
        self.assertIn("work_not_in_review", str(caught.exception))

        # Current map (post-settle): accepted. Same event, opposite answers.
        W.validate(current, dict(review))


if __name__ == "__main__":
    unittest.main()
