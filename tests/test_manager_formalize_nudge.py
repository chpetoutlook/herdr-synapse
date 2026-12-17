"""manager_formalize_nudge: one seat, one cadence, one fixed instruction (W-245).

Run:  python -m pytest tests/test_manager_formalize_nudge.py -q

Each test is the seed's acceptance list: the byte-exact text, one seat and the
configured seat winning, the 900s wall-clock boundary, no stacking while the
last nudge is unread, a silent pass with metrics when nothing is pending, one
visible line and no wake when there is no manager, and no work-store write.
"""
import json
import time
import unittest

from herdr_team import nudge, store
from support import TempState
from test_daemon import make_daemon
from test_links import set_manager


def expected_text(team, minutes, open_n, unassigned, unclaimed):
    return (
        "Team Manager Nudge ({m} minutes):\n"
        "- Look at the board, talk to all team members, make sure all remaining steps\n"
        "  and issues are formalized into beads and work items and assigned and claimed\n"
        "  so they can be driven.\n"
        "Board: herdr-synapse --team {t} board --new --last 30\n"
        "Queue: herdr-synapse --team {t} work list\n"
        "Open/unassigned/unclaimed: {o} / {u} / {c}\n"
        "Formalize: work add | work assign | work claim   (beads via /beads-central)\n"
        "Driver: herdr-synapse --team {t} work show <W-ID>"
    ).format(m=minutes, t=team, o=open_n, u=unassigned, c=unclaimed)


class _Base(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.d, self.api, self.clock = make_daemon(self.ts)
        self.d.scan_teams(force=True)
        self.wall = time.time()
        self.d.wall_clock = lambda: self.wall
        self.team = self.d.teams["alpha"]
        self.work_log = self.ts.team.root / "work.jsonl"

    def records(self, event=None):
        recs = store.BoardStore(self.ts.team).read()
        return [r for r in recs if event is None or r.get("event") == event]

    def pass_once(self):
        self.d.manager_formalize_tick(self.wall)

    def add_item(self, work_id="W-1", title="pending work"):
        event = {"v": 1, "op": "create", "id": work_id, "by": "synapse-leader", "by_via": "cli",
                 "by_gen": 1, "title": title, "brief": {}, "owner": None, "deps": [],
                 "review_by": [], "at": "2026-12-15T00:00:00Z"}
        store.append_line(self.work_log,
                          (json.dumps(event) + "\n").encode("utf-8"), fsync=False)

    def configure(self, **cfg):
        doc = store.read_json(self.ts.team.team_json)
        doc.setdefault("config", {})["manager_formalize_nudge"] = dict(cfg)
        store.write_json(self.ts.team.team_json, doc)
        self.d.scan_teams(force=True)
        self.team = self.d.teams["alpha"]


    def test_a_re_nudge_after_the_window_is_one_new_beat_not_a_storm(self):
        """AC-08: once the last nudge is read, the next due pass emits exactly one more."""
        set_manager(self.ts, "alpha", "alpha-reviewer")
        self.d.scan_teams(force=True)
        self.add_item()
        self.pass_once()
        self.wall += 900
        self.pass_once()
        self.assertEqual(len(self.records("manager_formalize_nudge")), 1)
        # the seat reads it: the cursor moves past the nudge
        last = self.records("manager_formalize_nudge")[0]["seq"]
        from herdr_team import store as _store
        _store.Cursors(self.ts.team).advance("alpha-reviewer", last, "term_r1", "cli")
        self.wall += 900
        self.pass_once()
        self.assertEqual(len(self.records("manager_formalize_nudge")), 2, "one new beat, not a storm")
        self.wall += 1  # not due yet
        self.pass_once()
        self.assertEqual(len(self.records("manager_formalize_nudge")), 2)


class TextTests(unittest.TestCase):
    def test_the_text_is_byte_exact(self):
        self.assertEqual(nudge.manager_formalize_text("alpha", 900, 3, 2, 1),
                         expected_text("alpha", 15, 3, 2, 1))


class BeatTests(_Base):
    def test_the_first_beat_is_one_interval_after_start(self):
        set_manager(self.ts, "alpha", "alpha-reviewer")
        self.d.scan_teams(force=True)
        self.add_item()
        self.pass_once()
        self.assertEqual(self.records("manager_formalize_nudge"), [], "no beat at start")
        self.wall += 899
        self.pass_once()
        self.assertEqual(self.records("manager_formalize_nudge"), [], "not at 899s")
        self.wall += 1
        self.pass_once()
        self.assertEqual(len(self.records("manager_formalize_nudge")), 1, "yes at 900s, wall clock")

    def test_one_seat_and_the_configured_seat_wins(self):
        set_manager(self.ts, "alpha", "alpha-reviewer")
        set_manager(self.ts, "alpha", "alpha-worker")
        self.configure(seat="alpha-worker")
        self.add_item()
        self.pass_once()
        self.wall += 900
        self.pass_once()
        rows = self.records("manager_formalize_nudge")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["to"], ["alpha-worker"], "exactly one seat, the configured one")

    def test_no_stacking_while_the_last_nudge_is_unread(self):
        set_manager(self.ts, "alpha", "alpha-reviewer")
        self.d.scan_teams(force=True)
        self.add_item()
        self.pass_once()
        self.wall += 900
        self.pass_once()
        self.assertEqual(len(self.records("manager_formalize_nudge")), 1)
        self.wall += 900
        self.pass_once()
        self.assertEqual(len(self.records("manager_formalize_nudge")), 1, "never stack while unread")

    def test_nothing_pending_is_silent_but_metrics_are_written(self):
        set_manager(self.ts, "alpha", "alpha-reviewer")
        self.d.scan_teams(force=True)
        self.pass_once()
        self.wall += 900
        self.pass_once()
        self.assertEqual(self.records("manager_formalize_nudge"), [])
        metrics = store.read_json(self.ts.team.notifier_dir / "manager_formalize_metrics.json")
        self.assertFalse(metrics["emitted"])
        self.assertEqual(metrics["seat"], "alpha-reviewer")

    def test_no_manager_writes_one_line_and_wakes_nobody(self):
        self.configure()  # no manager on the roster
        self.pass_once()
        self.wall += 900
        self.pass_once()
        self.wall += 900
        self.pass_once()
        self.assertEqual(self.records("manager_formalize_nudge"), [])
        self.assertEqual(len(self.records("manager_formalize_unresolved")), 1, "said once, not every pass")

    def test_the_pass_does_not_write_the_work_store(self):
        set_manager(self.ts, "alpha", "alpha-reviewer")
        self.d.scan_teams(force=True)
        self.add_item()
        before = self.work_log.read_bytes()
        self.pass_once()
        self.wall += 900
        self.pass_once()
        self.assertEqual(self.work_log.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()

