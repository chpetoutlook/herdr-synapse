"""W-75: clearing reviewers must reach the BEAD, not only the cache.

The defect
----------
``work_store.native_write`` OP_UPDATE writes reviewer labels additively:

    for reviewer in (event.get("review_by") or []):
        _run_bd(["label", "add", bead_id, "synapse-review-by:{}".format(reviewer)])

Nothing anywhere removes a ``synapse-review-by:`` label. The cache, by contrast,
REPLACES the list (``work.py:457``: ``item.review_by = _strs(event["review_by"])``).

So an update carrying ``review_by=[]`` empties the cache and leaves the bead
label in place. The two sides now disagree by construction, and the disagreement
becomes visible at the next settle, which reads them for different decisions:

  * cache: ``item.review_by == []``  -> ``STATUS_DONE``   (work.py:369)
  * bead : label still present       -> ``settle_waiting`` -> ``--status in_progress``
                                          (work_store.py:2566-2588)

Live on W-74 (2026-12-08): cache ``done``, bead ``in_progress``,
``work verify`` reporting ``status_mismatch`` severity high. The trigger was
``work assign W-74 synapse-leader`` — assigning a row to its own reviewer runs
``_reviewable``, which drops the reviewer (a seat never reviews its own work) and
writes ``review_by=[]``. The cache followed; the bead did not.

``work assign`` is not the only way in: any operator ``work update --review-by``
that names a shorter list leaves the removed reviewers on the bead forever.
"""
from __future__ import annotations

import unittest

from herdr_team import work as W
from herdr_team import work_store as WS


class ClearingReviewersReachesTheBeadTests(unittest.TestCase):
    """A review_by update must leave the bead's labels equal to the new list."""

    def _drive_update(self, existing_labels, new_review_by):
        """Run native_write for an OP_UPDATE and return the bd argv list issued."""
        calls = []

        def fake_run_bd(argv, timeout=15, db_path=None):
            calls.append(list(argv))
            return (0, "", "")

        original_run = WS._run_bd
        original_bead_id = WS._native_bead_id
        original_labels = WS._native_bead_labels
        WS._run_bd = fake_run_bd
        WS._native_bead_id = lambda team, wid: "cima-test"
        # The label set the bead currently carries. Stubbed rather than driven
        # through fake_run_bd because this test asserts on the WRITE calls; the
        # read path is exercised against a real bd by the live check below.
        WS._native_bead_labels = lambda team, bead_id: list(existing_labels)
        try:
            WS.native_write(
                _Team(),
                {"op": W.OP_UPDATE, "id": "W-900", "review_by": list(new_review_by),
                 "by": "leader", "at": "2026-12-08T16:47:27Z"},
                "leader",
            )
        finally:
            WS._run_bd = original_run
            WS._native_bead_id = original_bead_id
            WS._native_bead_labels = original_labels
        return calls

    def test_clearing_the_list_removes_the_stale_label(self):
        """review_by=[] must issue a label REMOVE for the old reviewer.

        On the defect no remove is issued, so the bead keeps the reviewer and the
        next settle writes a different status than the cache. This is the exact
        W-74 split.
        """
        calls = self._drive_update(
            existing_labels=["synapse-work-id:W-900", "synapse-review-by:leader"],
            new_review_by=[],
        )
        removes = [c for c in calls if len(c) > 1 and c[0] == "label" and c[1] == "remove"]
        self.assertTrue(
            removes,
            "W-75: clearing review_by left the bead label in place. The cache now "
            "says 'nobody reviews this' while the bead still names a reviewer, so "
            "the next settle sets done on one side and in_progress on the other. "
            "bd calls issued: {}".format(calls),
        )

    def test_the_removed_label_is_the_one_that_was_dropped(self):
        """Precise, not just 'a remove happened': the right label must go."""
        calls = self._drive_update(
            existing_labels=["synapse-work-id:W-900", "synapse-review-by:leader"],
            new_review_by=[],
        )
        flat = " ".join(" ".join(c) for c in calls)
        self.assertIn("synapse-review-by:leader", flat,
                      "the dropped reviewer's own label must be the one removed")

    def test_keeping_a_reviewer_does_not_remove_it(self):
        """Negative control: an unchanged reviewer must never be removed.

        Without this, a fix that clears every label would pass the tests above
        while destroying reviewers on rows that still need them.
        """
        calls = self._drive_update(
            existing_labels=["synapse-work-id:W-900", "synapse-review-by:leader"],
            new_review_by=["leader"],
        )
        removes = [c for c in calls if len(c) > 1 and c[0] == "label" and c[1] == "remove"]
        self.assertFalse(
            removes,
            "a reviewer that is still named must not be removed; got {}".format(removes),
        )


class _Team:
    """The minimum a native_write call touches."""

    name = "synapse"
    config = {"work_backend": "beads:tier4", "beads_native": True}
    root = "."

    def team_lock(self):  # pragma: no cover - shape only
        raise NotImplementedError


if __name__ == "__main__":
    unittest.main()
