"""Cross-team waiting-on resolution (T-11 / W-147).

Run:  python -m pytest tests/test_cross_team_waiting.py -q

Pins the reference model: a ref stores WHERE the other item lives, never its
status (ADR-X-03), so waiting is resolved live at read time. A blocking ref
that is open -- or whose team cannot be read -- keeps the item waiting; once
the other item settles, the wait clears with no copy of the status anywhere.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from herdr_team import cmd_work, work as W


def item(work_id, status=W.STATUS_OPEN, refs=None):
    return W.Item(id=work_id, title="t", requester="r", created_at="2026-12-13T00:00:00Z",
                  status=status, refs=refs or [])


def blocking(ref_id="W-2", team="beta", role="blocks"):
    return {"team": team, "id": ref_id, "role": role, "added_by": "lead", "added_at": "2026-12-13T00:00:00Z"}


class WaitingOnRefsTests(unittest.TestCase):
    def test_an_open_blocking_ref_keeps_the_item_waiting(self):
        other = {"W-2": item("W-2", W.STATUS_IN_PROGRESS)}
        self.assertEqual(W.waiting_on_refs(item("W-1", refs=[blocking()]), lambda t, i: other.get(i)),
                         ["beta/W-2"])

    def test_a_settled_ref_clears_with_no_copy(self):
        other = {"W-2": item("W-2", W.STATUS_DONE)}
        self.assertEqual(W.waiting_on_refs(item("W-1", refs=[blocking()]), lambda t, i: other.get(i)), [])

    def test_an_unreadable_ref_counts_as_waiting(self):
        def broken(team, work_id):
            raise OSError("team unreadable")
        self.assertEqual(W.waiting_on_refs(item("W-1", refs=[blocking()]), broken), ["beta/W-2"])
        self.assertEqual(W.waiting_on_refs(item("W-1", refs=[blocking()]), lambda t, i: None), ["beta/W-2"])

    def test_non_blocking_roles_are_context_not_dependencies(self):
        for role in ("informs", "review", "handoff"):
            self.assertEqual(W.waiting_on_refs(item("W-1", refs=[blocking(role=role)]),
                                               lambda t, i: item("W-2", W.STATUS_OPEN)), [])

    def test_waiting_on_merges_local_deps_and_refs(self):
        items = {"W-0": item("W-0", W.STATUS_OPEN)}
        merged = W.waiting_on(item("W-1", refs=[blocking()]), items, lambda t, i: item("W-2", W.STATUS_OPEN))
        self.assertEqual(merged, ["beta/W-2"])
        local = item("W-1", refs=[blocking()])
        local.deps = ["W-0"]
        merged = W.waiting_on(local, items, lambda t, i: item("W-2", W.STATUS_OPEN))
        self.assertEqual(merged, ["W-0", "beta/W-2"])

    def test_is_ready_consults_blocking_refs(self):
        mine = item("W-1", refs=[blocking()])
        self.assertFalse(W.is_ready(mine, {"W-1": mine}, lambda t, i: item("W-2", W.STATUS_OPEN)))
        self.assertTrue(W.is_ready(mine, {"W-1": mine}, lambda t, i: item("W-2", W.STATUS_DONE)))
        # without a resolver the behaviour is the pre-W-147 one exactly
        self.assertTrue(W.is_ready(mine, {"W-1": mine}))


class DisplayTests(unittest.TestCase):
    def test_the_row_resolves_live_and_the_item_stores_no_status_copy(self):
        mine = item("W-1", refs=[blocking()])
        other = {"W-2": item("W-2", W.STATUS_OPEN)}

        def resolve(team, work_id):
            return other.get(work_id)

        row = cmd_work._row(mine, {"W-1": mine}, {}, resolve)
        self.assertEqual(row["waiting_on"], ["beta/W-2"])
        self.assertFalse(row["ready"])
        self.assertNotIn(W.STATUS_OPEN, [r.get("status") for r in mine.refs], "a ref never stores the status")

        other["W-2"].status = W.STATUS_DONE  # the other team settles
        row = cmd_work._row(mine, {"W-1": mine}, {}, resolve)
        self.assertEqual(row["waiting_on"], [])
        self.assertTrue(row["ready"])


if __name__ == "__main__":
    unittest.main()
