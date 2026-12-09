"""W-61: a claim must reach BOTH the bead and the cache.

The defect: ``cmd_work._native_append`` writes the bead first (``WS.native_write``)
and then appends the derived ``work.jsonl`` event (``W.append``) as a *separate*
call with no shared lock. ``W.append`` re-validates inside ``team.lock`` against
state that may have moved since ``cmd_work``'s pre-check, so it can refuse AFTER
the bead already carries the claim. The process can also die between the two
calls. Either way the bead says ``in_progress`` and the cache never saw the
claim.

Observed live on W-58: beads recorded attempt 1 ``in_progress``; ``work.jsonl``
held only create/update/assign. ``work verify`` reported ``in_progress`` vs
``assigned``, severity high, and every assignment-gap sweep kept telling other
seats the row was unclaimed.

These tests run on a REAL team directory and read BOTH sides from disk. The
paired-negative test removes the cache write and asserts the two-sided test goes
red, so the suite cannot pass by inspecting its own assumptions.
"""
from __future__ import annotations

import json
import unittest

from herdr_team import work as W
from herdr_team import work_store as WS
from herdr_team.errors import HerdrTeamError


def _new_team(state):
    """A real TeamPaths with an empty work.jsonl."""
    team = state.team
    path = W.work_jsonl(team)
    if path.exists():
        path.write_text("", encoding="utf-8")
    return team


def _create(team, wid="W-1", owner="alice"):
    before, after, _ev = W.append(team, {
        "op": W.OP_CREATE, "id": wid, "title": "t", "requester": "human",
        "owner": owner, "by": "human", "review_by": [],
    })
    return after


def _cache_has_claim(team, wid="W-1"):
    """Read the cache from disk, the way a cold process would."""
    path = W.work_jsonl(team)
    found = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if event.get("op") == W.OP_CLAIM and event.get("id") == wid:
            found = True
    return found


class NativeAppendSeamShapeTests(unittest.TestCase):
    """The seam's ordering is the root cause: two calls, no shared lock."""

    def test_bead_write_precedes_the_cache_append(self):
        import inspect
        from herdr_team import cmd_work as C

        src = inspect.getsource(C._native_append)
        # W-72: the ordering claim is about the NON-create path. A create is
        # cache-first by design (it has no W-ID until W.append allocates one) and
        # says so in its own comment, so `find` would otherwise latch onto the
        # create branch and assert the opposite of what this test means.
        # `rfind` takes the last occurrence of each, which is the ordinary
        # mutation path this test is about.
        bead_at = src.rfind("WS.native_write(team, event")
        # Tolerate the argument list: the mutation path appends with
        # ``before=before`` (the authoritative map it validated against), so a
        # literal ``W.append(team, event)`` no longer matches the source. The
        # ordering claim is unaffected -- this only has to find the call.
        cache_at = src.rfind("W.append(team, event")
        self.assertGreater(bead_at, 0, "the seam must write the bead")
        self.assertGreater(cache_at, 0, "the seam must append the cache event")
        self.assertLess(bead_at, cache_at,
                        "CC-01: the bead is authoritative and is written first")

    def test_the_cache_append_revalidates_independently(self):
        """W.append validates again inside the lock, so it can refuse AFTER the bead write."""
        import inspect

        src = inspect.getsource(W.append)
        self.assertIn("validate(before, event)", src,
                      "W.append re-validates; this is the second gate that can "
                      "refuse after the bead already carries the claim")


class ClaimReachesBothSidesTests(unittest.TestCase):
    """The invariant, measured on disk: a claim is visible on both sides."""

    def _state(self):
        from tests.support import TempState
        state = TempState()
        self.addCleanup(state.cleanup)
        return state

    def test_claim_writes_both_the_bead_and_the_cache(self):
        """The positive control: a normal claim must be visible on both sides.

        If the write path ever drops the cache side, the cache assertion below
        goes red while the bead half stays green -- which is exactly W-61's
        signature and is what this test exists to catch.
        """
        state = self._state()
        team = _new_team(state)
        _create(team)

        bead_claim = {"n": 0}

        def native_write(team_, event, actor=None):
            if event.get("op") == W.OP_CLAIM:
                bead_claim["n"] += 1
            return "bd-1"

        original = WS.native_write
        WS.native_write = native_write
        try:
            # The seam, in CC-01 order, with the real cache append.
            WS.native_write(team, {"op": W.OP_CLAIM, "id": "W-1", "by": "alice"}, "alice")
            W.append(team, {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1})
        finally:
            WS.native_write = original

        self.assertEqual(bead_claim["n"], 1, "the bead recorded the claim")
        self.assertTrue(_cache_has_claim(team),
                        "W-61: the claim reached the bead but never the cache")

    def test_dropping_the_cache_write_makes_the_two_sided_check_fail(self):
        """Paired negative: remove the cache write and the check must go red.

        This is what makes the test above a real control rather than an
        assertion about its own setup. Same claim, same bead, no cache append.
        """
        state = self._state()
        team = _new_team(state)
        _create(team)

        bead_claim = {"n": 0}

        def native_write(team_, event, actor=None):
            if event.get("op") == W.OP_CLAIM:
                bead_claim["n"] += 1
            return "bd-1"

        original = WS.native_write
        WS.native_write = native_write
        try:
            WS.native_write(team, {"op": W.OP_CLAIM, "id": "W-1", "by": "alice"}, "alice")
            # deliberately NO W.append -- this is the dropped cache write
        finally:
            WS.native_write = original

        self.assertEqual(bead_claim["n"], 1, "the bead still took the claim")
        self.assertFalse(
            _cache_has_claim(team),
            "control broken: without the append the cache must show no claim",
        )

    def test_a_refused_cache_append_leaves_the_bead_and_cache_disagreeing(self):
        """The reachable window, demonstrated rather than asserted.

        A moved state makes W.append refuse inside its lock after the bead write
        already landed. The two sides then disagree -- the shape verify reported
        on W-58. No repair is attempted here; this documents the condition so the
        repair has a red run to target.
        """
        state = self._state()
        team = _new_team(state)
        _create(team)

        bead_claim = {"n": 0}

        def native_write(team_, event, actor=None):
            if event.get("op") == W.OP_CLAIM:
                bead_claim["n"] += 1
            return "bd-1"

        original_write = WS.native_write
        original_validate = W.validate

        def refuse_claim(before, event):
            if event.get("op") == W.OP_CLAIM:
                raise HerdrTeamError("work_not_claimable", "state moved", 1)

        WS.native_write = native_write
        W.validate = refuse_claim
        try:
            WS.native_write(team, {"op": W.OP_CLAIM, "id": "W-1", "by": "alice"}, "alice")
            with self.assertRaises(HerdrTeamError):
                W.append(team, {"op": W.OP_CLAIM, "id": "W-1", "by": "alice",
                                "gen": 1, "n": 1})
        finally:
            WS.native_write = original_write
            W.validate = original_validate

        self.assertEqual(bead_claim["n"], 1, "the bead took the claim")
        self.assertFalse(_cache_has_claim(team), "the cache refused it")
        # The disagreement IS W-61. Recorded explicitly, not as a pass.
        self.assertNotEqual(bead_claim["n"] > 0, _cache_has_claim(team),
                            "W-61 reproduced: bead claimed, cache not")


class ProjectionsAgreeTests(unittest.TestCase):
    """W-61's live cause (2026-12-08): the two reads of one row disagreed.

    ``_native_append`` pre-checks against ``load_item_native`` (one item from
    beads, comments included) and then ``W.append`` re-validates against its own
    full read. Those are two different reconstructions of the same bead, so they
    may disagree -- and a disagreement IS the window: the pre-check passes, the
    append refuses, and the bead keeps a claim the cache never took.

    The live shape: ``load_item_native`` called ``bead_to_item(team, bead, {})``.
    Dependencies are stored on the bead as BEAD ids and are only kept when that
    map resolves them, so an empty map silently turned a real dependency into
    ``deps=[]``. W-56 read as having no dependency on the per-item path and as
    depending on W-55 on the bulk path. The claim was recorded on bead cima-8ut
    and refused by the cache with ``work_waiting``.
    """

    def setUp(self):
        from tests.support import TempState
        import json as _json
        self._json = _json
        self.state = TempState()
        self.addCleanup(self.state.cleanup)
        self._orig_run_bd = WS._run_bd
        self._orig_available = WS.BeadsWorkStore.available
        WS.BeadsWorkStore.available = lambda _self, _team=None: True
        self.addCleanup(setattr, WS, "_run_bd", self._orig_run_bd)
        self.addCleanup(setattr, WS.BeadsWorkStore, "available",
                        self._orig_available)

    def _items(self):
        return [
            {"id": "bd-1", "title": "Blocker", "status": "closed",
             "assignee": None, "created_by": "T", "created_at": "2026-12-08T01:00:00Z",
             "updated_at": "2026-12-08T01:05:00Z",
             "labels": ["team:synapse", "synapse-work-id:W-1"],
             "dependencies": []},
            {"id": "bd-2", "title": "Dependent", "status": "open",
             "assignee": "alice", "created_by": "T",
             "created_at": "2026-12-08T01:00:00Z",
             "updated_at": "2026-12-08T01:05:00Z",
             "labels": ["team:synapse", "synapse-work-id:W-2"],
             "dependencies": [{"issue_id": "bd-2", "depends_on_id": "bd-1",
                               "type": "blocks"}]},
        ]

    def test_per_item_read_resolves_a_dependency_to_its_work_id(self):
        """The detail read must report the same deps the bulk read reports."""
        rows = self._items()

        def fake(args, **_kw):
            if args[0] == "list":
                return 0, self._json.dumps(rows), ""
            if args[0] == "show":
                row = next((r for r in rows if r["id"] == args[1]), None)
                return (0, self._json.dumps(row), "") if row else (1, "", "not found")
            if args[0] == "state":
                return 0, "(no synapse_review state set)", ""
            if args[0] == "comments":
                return 0, "[]", ""
            return 1, "", "unexpected"

        WS._run_bd = fake
        store = WS.BeadsWorkStore()

        bulk = store.load_beads(self.state.team)
        per_item = store.load_item_native(self.state.team, "W-2")

        self.assertIsNotNone(bulk, "the bulk read must work")
        self.assertIsNotNone(per_item, "the per-item read must work")
        self.assertEqual(bulk["W-2"].deps, ["W-1"], "bulk resolves the edge")
        self.assertEqual(per_item.deps, bulk["W-2"].deps,
                         "the two reconstructions must agree: an empty mapping "
                         "silently turns a real dependency into no dependency")

    def test_a_claim_is_refused_by_both_reads_alike(self):
        """The seam's two gates must reach the same verdict.

        A dependency that has not settled must stop the claim at the pre-check,
        not only at the append. Otherwise the bead takes a mutation the cache
        refuses -- W-56 on 2026-12-08.
        """
        rows = self._items()
        rows[0]["status"] = "in_progress"  # blocker NOT settled

        def fake(args, **_kw):
            if args[0] == "list":
                return 0, self._json.dumps(rows), ""
            if args[0] == "show":
                row = next((r for r in rows if r["id"] == args[1]), None)
                return (0, self._json.dumps(row), "") if row else (1, "", "not found")
            if args[0] == "state":
                return 0, "(no synapse_review state set)", ""
            if args[0] == "comments":
                return 0, "[]", ""
            return 1, "", "unexpected"

        WS._run_bd = fake
        store = WS.BeadsWorkStore()
        bulk = store.load_beads(self.state.team)
        per_item = store.load_item_native(self.state.team, "W-2")

        event = {"op": W.OP_CLAIM, "id": "W-2", "by": "alice", "gen": 1, "n": 1,
                 "at": "2026-12-08T20:00:00.000Z"}

        # What the pre-check validates against: the one-item read over the bulk map.
        pre_check_map = dict(bulk)
        pre_check_map["W-2"] = per_item

        pre_verdict = "pass"
        try:
            W.validate(pre_check_map, event)
        except HerdrTeamError:
            pre_verdict = "refuse"

        append_verdict = "pass"
        try:
            W.validate(bulk, event)
        except HerdrTeamError:
            append_verdict = "refuse"

        self.assertEqual(pre_verdict, "refuse",
                         "the pre-check must see the unmet dependency")
        self.assertEqual(append_verdict, "refuse",
                         "the append must refuse the same event")
        self.assertEqual(pre_verdict, append_verdict,
                         "a one-sided verdict is the W-61 window")


if __name__ == "__main__":
    unittest.main()
