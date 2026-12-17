"""The item_type bead labels (W-225 / IT-4).

One label per fact, compared as a SET: a missing, extra or duplicated label is a
divergence. No live store is touched.
"""
import unittest

from herdr_team import work as W, work_store as WS


def item(**over):
    base = dict(id="W-1", title="t", requester="r", created_at="x")
    base.update(over)
    return W.Item(**base)


class LabelTests(unittest.TestCase):
    def test_labels_are_one_per_fact_and_sorted(self):
        it = item(task_type="build", fill={"by": "role", "roles": ["organizer", "builder"], "team": "git"})
        self.assertEqual(WS.item_type_labels(it),
                         ["task_type:build", "fill_role:builder", "fill_role:organizer", "fill_team:git"])

    def test_an_untyped_item_has_no_labels(self):
        self.assertEqual(WS.item_type_labels(item()), [])

    def test_a_clean_mirror_has_no_divergence(self):
        it = item(task_type="build", fill={"by": "role", "roles": ["builder"]})
        self.assertEqual(WS.item_type_label_divergence(it, ["team:x", "task_type:build", "fill_role:builder"]), [])

    def test_a_missing_extra_or_duplicate_label_is_a_divergence(self):
        it = item(task_type="build", fill={"by": "role", "roles": ["builder"]})
        self.assertTrue(WS.item_type_label_divergence(it, ["task_type:build"]))           # missing
        self.assertTrue(WS.item_type_label_divergence(it, ["task_type:build", "fill_role:lead"]))  # extra
        self.assertTrue(WS.item_type_label_divergence(
            it, ["task_type:build", "task_type:build", "fill_role:builder"]))             # duplicate

    def test_clearing_the_fill_removes_its_labels(self):
        it = item(task_type="build", fill={"by": "open"})
        self.assertEqual(WS.item_type_labels(it), ["task_type:build"])


if __name__ == "__main__":
    unittest.main()
