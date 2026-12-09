"""W-72 — end-to-end proof on the REAL write seam, not just the sidecar module.

`tests/test_pending_reconcile.py` exercises the sidecar in isolation. That is not
enough on its own: a module can be perfect and never be called. These tests drive
``cmd_work._native_append`` — the seam itself — and then take a cold read, which
is the only way to prove the repair is actually wired in.

Both acceptance tests required by the design ruling live here:

1. **Refusal**: force ``W.append`` to refuse after a successful ``native_write``,
   then assert a cold read leaves the bead and the cache agreeing.
2. **Crash**: kill between the two calls, then assert a cold read reconciles to a
   single answer.

Each is paired with a negative that reproduces the divergence, so the suite
cannot pass against unmodified code by only checking its own assumptions.
"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from herdr_team import work as W
from herdr_team import work_pending as PEND
from herdr_team import work_store as WS
from herdr_team.errors import HerdrTeamError


def _team(state):
    team = state.team
    path = W.work_jsonl(team)
    if path.exists():
        path.write_text("", encoding="utf-8")
    return team


def _create(team, wid="W-1", owner="alice"):
    _before, after, _ev = W.append(team, {
        "op": W.OP_CREATE, "id": wid, "title": "t", "requester": "human",
        "owner": owner, "by": "human", "review_by": [],
    })
    return after


def _cache_has(team, op, wid="W-1"):
    for line in W.work_jsonl(team).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if event.get("op") == op and event.get("id") == wid:
            return True
    return False


class _SeamTest(unittest.TestCase):
    def state(self):
        from tests.support import TempState
        state = TempState()
        self.addCleanup(state.cleanup)
        return state

    def author(self, name="alice"):
        from types import SimpleNamespace
        return SimpleNamespace(name=name)


class SeamHealsOnReadTests(_SeamTest):
    """Acceptance 1 — a cache refusal after a bead write is repaired on read."""

    def test_a_refused_cache_append_heals_end_to_end_through_the_seam(self):
        """Drive _native_append; force the cache to refuse; a cold read must agree.

        On unmodified code this leaves the bead carrying the claim while the
        cache never records it, and nothing repairs it -- permanently, which is
        W-61's live shape on W-58.

        The refusal is forced on ``W.append`` itself, which is precisely the
        window: the seam's *pre-check* already refuses a bad transition before
        the bead is touched (and correctly leaves no record when it does). This
        test is about the other gate -- ``W.append`` re-validating inside the lock
        after the bead write has already landed.
        """
        from herdr_team import cmd_work as C

        team = _team(self.state())
        _create(team)

        real_append = W.append

        def refuse_in_the_lock(team_, event, *a, **k):
            if event.get("op") == W.OP_CLAIM:
                # The race: another writer moved the item between the seam's
                # pre-check and this append's own read under the lock.
                raise HerdrTeamError("work_already_claimed", "state moved", 1)
            return real_append(team_, event, *a, **k)

        with mock.patch.object(WS, "native_enabled", return_value=True), \
                mock.patch.object(W, "load", return_value=W.load(team)), \
                mock.patch.object(WS, "native_write", return_value="bd-1"), \
                mock.patch.object(WS, "clear_native_fault"), \
                mock.patch.object(PEND, "_bead_carries", return_value=True), \
                mock.patch.object(W, "append", side_effect=refuse_in_the_lock):
            with self.assertRaises(Exception):
                C._native_append(team, self.author(), {}, {
                    "op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                    "at": "2026-12-08T17:00:00.000Z",
                })

        self.assertFalse(_cache_has(team, W.OP_CLAIM),
                         "precondition: the cache refused the claim")
        self.assertEqual(len(PEND._read_records(PEND.pending_path(team))), 1,
                         "the seam must leave a record when the cache refuses")

        # Cold read through the seam's own reconcile hook.
        with mock.patch.object(WS, "native_enabled", return_value=True), \
                mock.patch.object(PEND, "_bead_carries", return_value=True):
            outcome = C._reconcile_pending(team)

        self.assertEqual(len(outcome.get("applied") or []), 1,
                         "the read must repair the bead-accepted claim")
        self.assertTrue(_cache_has(team, W.OP_CLAIM),
                        "the cache must now agree with the bead")

    def test_a_successful_seam_write_leaves_no_record(self):
        """The ordinary path must not accumulate sidecar records."""
        from herdr_team import cmd_work as C

        team = _team(self.state())
        _create(team)

        with mock.patch.object(WS, "native_enabled", return_value=True), \
                mock.patch.object(W, "load", return_value=W.load(team)), \
                mock.patch.object(WS, "native_write", return_value="bd-1"), \
                mock.patch.object(WS, "clear_native_fault"):
            C._native_append(team, self.author(), {}, {
                "op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                "at": "2026-12-08T17:01:00.000Z",
            })

        self.assertTrue(_cache_has(team, W.OP_CLAIM), "the cache landed normally")
        self.assertEqual(PEND._read_records(PEND.pending_path(team)), [],
                         "a landed write must clear its record")

    def test_non_native_writes_are_untouched(self):
        """The cache-only path must behave exactly as before: no sidecar at all."""
        from herdr_team import cmd_work as C

        team = _team(self.state())
        _create(team)

        with mock.patch.object(WS, "native_enabled", return_value=False):
            C._native_append(team, self.author(), {}, {
                "op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                "at": "2026-12-08T17:02:00.000Z",
            })

        self.assertTrue(_cache_has(team, W.OP_CLAIM))
        self.assertFalse(PEND.pending_path(team).exists(),
                         "non-native mode must not create a sidecar")


class SeamCrashTests(_SeamTest):
    """Acceptance 2 — the crash case, which nobody can retry."""

    def test_a_crash_inside_the_bead_write_keeps_the_record_for_the_read(self):
        """native_write is multi-step: its failure may still have moved the bead.

        The seam must NOT drop the record on a NativeWriteError, because the
        lifecycle comment is written last and the bead may already carry the
        mutation. Dropping it would discard a real change.
        """
        from herdr_team import cmd_work as C

        team = _team(self.state())
        _create(team)

        def fail_bead(*_a, **_k):
            raise WS.NativeWriteError("comment failed after mutation")

        with mock.patch.object(WS, "native_enabled", return_value=True), \
                mock.patch.object(W, "load", return_value=W.load(team)), \
                mock.patch.object(WS, "native_write", side_effect=fail_bead), \
                mock.patch.object(WS, "mark_native_fault"):
            with self.assertRaises(Exception):
                C._native_append(team, self.author(), {}, {
                    "op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                    "at": "2026-12-08T17:10:00.000Z",
                })

        self.assertEqual(len(PEND._read_records(PEND.pending_path(team))), 1,
                         "a failed bead write must keep its record: the bead may have moved")

    def test_a_crash_after_the_bead_write_is_repaired_on_the_next_read(self):
        """The unavoidable case: process dies between the two calls."""
        from herdr_team import cmd_work as C

        team = _team(self.state())
        _create(team)
        event = {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                 "at": "2026-12-08T17:11:00.000Z"}

        # The crash leaves: record present (still `pending`), bead moved, cache cold.
        PEND.record_pending(team, event, "alice")

        with mock.patch.object(WS, "native_enabled", return_value=True), \
                mock.patch.object(PEND, "_bead_carries", return_value=True):
            C._reconcile_pending(team)

        self.assertTrue(_cache_has(team, W.OP_CLAIM),
                        "a cold read must reconcile the crash to a single answer")

    def test_the_read_hook_is_a_no_op_outside_native_mode(self):
        """Reconcile-on-read must not touch a cache-only team."""
        from herdr_team import cmd_work as C

        team = _team(self.state())
        _create(team)
        PEND.record_pending(team, {"op": W.OP_CLAIM, "id": "W-1", "by": "a",
                                   "gen": 1, "n": 1, "at": "2026-12-08T17:12:00.000Z"}, "a")

        with mock.patch.object(WS, "native_enabled", return_value=False):
            outcome = C._reconcile_pending(team)

        self.assertEqual(outcome["applied"], [])
        self.assertFalse(_cache_has(team, W.OP_CLAIM), "cache-only mode is untouched")


if __name__ == "__main__":
    unittest.main()
