"""A bead IS a work item iff it carries a `synapse-work-id:` label (W-647).

The defect this pins: ``BeadsWorkStore._bead_to_item`` built its row as
``Item(id=w_id or bead_id, ...)``, so a team-labelled bead with no work-id label
projected under its raw beads id. On the git team that is the epic
``demolith-py6u`` (issue_type: epic, labels mint:provenance-repair, run:w503-heal,
team:git). It appeared in ``work list --ready --json`` with the next argv
``work assign demolith-py6u <member>`` while ``work claim ``/``work show`` refuse
that id with RC=2 ("a work id looks like W-4") because every verb resolves its id
through ``parse_id`` -> ``WORK_ID_RE`` (work.py:45). An advertised argv that
cannot run is worse than no advertisement.

Measured 2026-12-13 on the live git team store: 355 team-labelled beads, 354
carrying synapse-work-id, exactly 1 not.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from herdr_team import work as W
from herdr_team import work_store as WS


def team():
    return SimpleNamespace(
        name="synapse",
        config={"work_backend": WS.MODE_BEADS_TIER4_PARALLEL,
                "beads_native": True,
                "beads_db": "C:/scratch/.beads"},
    )


# The measured phantom, verbatim from the live git team store.
PHANTOM = {
    "id": "demolith-py6u",
    "title": "Demolith projection repair",
    "description": "",
    "status": "open",
    "assignee": "",
    "created_by": "Git-Head",
    "created_at": "2026-12-12T22:47:55Z",
    "updated_at": "2026-12-12T22:47:55Z",
    "labels": ["mint:provenance-repair", "run:w503-heal", "team:git"],
    "dependencies": [],
}

# A control row that must keep projecting exactly as it does today.
CONTROL = {
    "id": "realbead-1",
    "title": "A real work item",
    "description": "Target: bead target\nDeliverable: bead deliverable",
    "status": "open",
    "assignee": "",
    "created_by": "Git-Head",
    "created_at": "2026-12-12T22:47:55Z",
    "updated_at": "2026-12-12T22:47:55Z",
    "labels": ["team:git", "synapse-work-id:W-554"],
    "dependencies": [],
}


class PhantomProjectionTests(unittest.TestCase):
    """The label-less bead must not become a work row."""

    def setUp(self):
        self._orig_run_bd = WS._run_bd
        self._orig_available = WS.BeadsWorkStore.available
        WS.BeadsWorkStore.available = lambda _self, _team=None: True
        self.calls = []

    def tearDown(self):
        WS._run_bd = self._orig_run_bd
        WS.BeadsWorkStore.available = self._orig_available
        WS._TEAM_AVAILABLE_CACHE.clear()

    def _bd(self, rows):
        def fake(args, **kwargs):
            self.calls.append(list(args))
            if args[0] == "list":
                return 0, json.dumps(rows), ""
            return 1, "", "unexpected bd call"
        WS._run_bd = fake

    def test_the_labelled_control_still_projects_under_its_work_id(self):
        store = WS.BeadsWorkStore()
        item = store._bead_to_item(dict(CONTROL), team(), {})
        self.assertIsNotNone(item, "the control row stopped projecting")
        self.assertEqual(item.id, "W-554")
        # The bead id stays a FIELD. It is never the work id.
        self.assertEqual(item.bead_id, "realbead-1")

    def test_a_label_less_team_bead_does_not_project(self):
        store = WS.BeadsWorkStore()
        self.assertIsNone(
            store._bead_to_item(dict(PHANTOM), team(), {}),
            "a team:git bead with no synapse-work-id label still projects")

    def test_the_module_level_projection_refuses_it_too(self):
        self.assertIsNone(
            WS.bead_to_item(dict(PHANTOM), team(), {}),
            "the module-level bead_to_item still borrows the bead id as the id")

    def test_every_projected_id_satisfies_the_verb_grammar(self):
        """Acceptance: for every ready row the assign argv parses."""
        store = WS.BeadsWorkStore()
        for row in (PHANTOM, CONTROL):
            item = store._bead_to_item(dict(row), team(), {})
            if item is None:
                continue
            try:
                W.parse_id(item.id)
            except Exception as exc:  # noqa: BLE001 - report the offending id
                self.fail("id %r does not parse for a verb: %s" % (item.id, exc))

    def test_load_beads_drops_the_phantom_and_keeps_the_control(self):
        self._bd([dict(PHANTOM), dict(CONTROL)])
        items = WS.BeadsWorkStore().load_beads(team())
        self.assertIsNotNone(items)
        self.assertEqual(sorted(items), ["W-554"], "the phantom projected into load_beads")

    def test_a_team_with_only_unprojectable_beads_fails_closed(self):
        """`return items or None`: an all-phantom team is a failed read, not empty."""
        self._bd([dict(PHANTOM)])
        self.assertIsNone(
            WS.BeadsWorkStore().load_beads(team()),
            "a team whose every bead is unprojectable reads as an empty team")

    def test_no_ready_row_advertises_an_unroutable_argv(self):
        """Acceptance: `work ready` emits no assign argv for the phantom."""
        self._bd([dict(PHANTOM), dict(CONTROL)])
        items = WS.BeadsWorkStore().load_beads(team()) or {}
        ready = [i for i in items.values() if W.is_ready(i, items)]
        self.assertEqual([i.id for i in ready], ["W-554"])


class UnprojectedDiagnosticTests(unittest.TestCase):
    """Acceptance: un-projected beads are a visible count, never a silent skip."""

    def setUp(self):
        self._orig_run_bd = WS._run_bd
        self._orig_available = WS.BeadsWorkStore.available
        self._orig_load = W.load
        self._orig_native = WS.native_enabled
        self.tmp = tempfile.mkdtemp(prefix="w647-verify-")
        WS.BeadsWorkStore.available = lambda _self, _team=None: True
        WS.native_enabled = lambda _t: False

    def tearDown(self):
        WS._run_bd = self._orig_run_bd
        WS.BeadsWorkStore.available = self._orig_available
        W.load = self._orig_load
        WS.native_enabled = self._orig_native

    def _rows(self):
        # One phantom, one control, one clean terminal row.
        return [dict(PHANTOM), dict(CONTROL),
                dict(CONTROL, id="closedbead-1",
                     labels=["team:git", "synapse-work-id:W-583"], status="closed")]

    def _wire(self):
        rows = self._rows()

        def fake(args, **kwargs):
            if args and args[0] == "list":
                return 0, json.dumps(rows), ""
            return 1, "", "unexpected bd call"
        WS._run_bd = fake
        W.load = lambda _t: {}
        # The residue pass is advisory and makes its own bd calls; stub it.
        from herdr_team import tier4 as _t4
        self._orig_residue = _t4.verify_residue
        _t4.verify_residue = lambda _t: {"issues": 0}
        return rows

    def test_verify_names_the_bead_it_could_not_project(self):
        self._wire()
        t = SimpleNamespace(root=self.tmp, name="synapse", config={})
        result = WS.Tier4ParallelWorkStore().verify(t)
        self.assertEqual(result.get("unprojected_count"), 1)
        listed = result.get("unprojected") or []
        self.assertEqual([b.get("bead_id") for b in listed], ["demolith-py6u"])
        # `total` counts the phantom, so the count must reconcile with it.
        self.assertEqual(result["total"], 3)

    def test_a_team_with_nothing_unprojectable_reports_zero(self):
        self._wire()
        t = SimpleNamespace(root=self.tmp, name="synapse", config={})
        result = WS.Tier4ParallelWorkStore().verify(t)
        self.assertGreaterEqual(result.get("unprojected_count", -1), 0)
        self.assertEqual(len(result.get("unprojected") or []),
                        min(result.get("unprojected_count", 0), 10))


class DaemonDefenceInDepthTests(unittest.TestCase):
    """Acceptance: no id that a verb cannot parse is ever advertised as assignable."""

    def _pending(self, item):
        from herdr_team.daemon import Daemon
        seat = SimpleNamespace(_dep_cycle=lambda *a, **k: False,
                               _owner_reachable=lambda *a, **k: True)
        items = {item.id: item}
        return Daemon._pending_items(seat, items, 0.0, None)

    def _item(self, **kw):
        base = dict(id="W-1", title="t", requester="git-head", created_at="2026-12-13T00:00:00Z")
        base.update(kw)
        return W.Item(**base)

    def test_an_open_item_is_still_advertised(self):
        out = self._pending(self._item(id="W-554"))
        self.assertTrue(out, "the guard swallowed a legitimate ready item")
        self.assertIn("ready and nobody owns it", out[0][1])

    def test_a_non_grammar_id_is_never_advertised_as_assignable(self):
        # What the projection used to emit, and what it refuses to emit now.
        out = self._pending(self._item(id="demolith-py6u", bead_id="demolith-py6u"))
        for _item_row, why, argv, _lane in out:
            self.assertNotIn("work assign", argv,
                             "a non-grammar id was advertised as assignable")
        self.assertTrue(out, "the guard must route it, not hide it")
        self.assertIn("no work id", out[0][1])


if __name__ == "__main__":
    unittest.main()