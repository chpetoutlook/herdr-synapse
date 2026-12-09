"""W-72 — the bead/cache window must self-heal on the next cold read.

The defect (W-61): ``cmd_work._native_append`` writes the authoritative bead and
then appends the derived ``work.jsonl`` event as a *separate* unlocked call.
``W.append`` re-validates inside ``team.lock``, so it can refuse AFTER the bead
already carries the mutation; a crash between the two calls leaves the identical
shape. Either way the bead says one thing and the cache says another, and nothing
repairs it — ``work verify`` only *reports* it.

The repair (W-72, per the lead's design ruling): adopt reconcile-on-read as the
primary, plus the ruling's narrowed lock discipline. Ordering only matters at the
cache boundary, so the guarantee is recorded there rather than by holding
``team.lock`` across the ``bd`` subprocess:

1. before the bead write, the event is recorded as *pending* in
   ``work.pending.jsonl``;
2. after ``native_write`` returns, the record is marked *committed*;
3. after ``W.append`` succeeds, the record is deleted;
4. any read that finds a record resolves it against the bead and applies what
   the bead already carries.

The record is never trusted on its own. ``native_write`` is not one instruction —
it issues several ``bd`` mutations and writes the lifecycle comment LAST — so a
``pending`` record does not mean "the bead never moved". Classification always
comes from the bead.

Proving it
----------
Each behaviour is asserted twice: once with the repair exercised, and once with
the record absent, which is what today's code does. The negative cases must go
red on unmodified code, so these tests cannot pass by inspecting their own setup.
"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from herdr_team import work as W
from herdr_team import work_pending as PEND
from herdr_team import work_store as WS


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


def _cache_events(team):
    """The cache read the way a cold process reads it."""
    path = W.work_jsonl(team)
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def _cache_has(team, op, wid="W-1"):
    return any(e.get("op") == op and e.get("id") == wid for e in _cache_events(team))


def _pending_records(team):
    return PEND._read_records(PEND.pending_path(team))


class _SidecarTest(unittest.TestCase):
    """Shared plumbing: a real team dir and a bead that can be answered for."""

    def state(self):
        from tests.support import TempState
        state = TempState()
        self.addCleanup(state.cleanup)
        return state

    def patch_bead(self, carries: bool):
        """Make the bead answer 'do you carry this event?' without a live bd."""
        return mock.patch.object(PEND, "_bead_carries", return_value=carries)


class PendingRecordLifecycleTests(_SidecarTest):
    """The sidecar records intent before the bead and is cleared after the cache."""

    def test_the_record_exists_between_the_bead_write_and_the_cache_append(self):
        """Step 2 of the protocol: the record is committed while the cache is behind."""
        team = _team(self.state())
        _create(team)

        event = {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                 "at": "2026-12-08T16:00:00.000Z"}

        token = PEND.record_pending(team, event, "alice")
        self.assertIsNotNone(token)
        records = _pending_records(team)
        self.assertEqual(len(records), 1, "the intent must be durable before the bead write")
        self.assertEqual(records[0]["state"], PEND.STATE_PENDING)

        PEND.mark_committed(team, token)
        records = _pending_records(team)
        self.assertEqual(records[0]["state"], PEND.STATE_COMMITTED,
                         "the bead accepted it; the record must say so")

    def test_a_successful_write_leaves_no_record(self):
        """Step 3: once the cache has it, nothing is left behind."""
        team = _team(self.state())
        _create(team)
        event = {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                 "at": "2026-12-08T16:00:01.000Z"}
        token = PEND.record_pending(team, event, "alice")
        PEND.mark_committed(team, token)
        W.append(team, event)
        PEND.discard_pending(team, token)

        self.assertEqual(_pending_records(team), [],
                         "a stale record would make every later read re-examine a landed write")

    def test_a_torn_sidecar_line_does_not_break_reads(self):
        """A crash mid-append must not make the whole sidecar unreadable."""
        team = _team(self.state())
        _create(team)
        event = {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                 "at": "2026-12-08T16:00:02.000Z"}
        token = PEND.record_pending(team, event, "alice")
        PEND.mark_committed(team, token)

        path = PEND.pending_path(team)
        path.write_text(path.read_text(encoding="utf-8") + '{"token": "torn", "sta',
                        encoding="utf-8")

        records = _pending_records(team)
        self.assertEqual(len(records), 1, "the well-formed record must still be readable")


class RefusedCacheAppendHealsTests(_SidecarTest):
    """The reachable window: bead written, cache refuses, read repairs it."""

    def _refuse_cache(self, event_op):
        original = W.validate

        def refuse(before, event):
            if event.get("op") == event_op:
                raise W.HerdrTeamError("work_state_moved", "state moved", 1)
            return original(before, event)

        return mock.patch.object(W, "validate", side_effect=refuse)

    def test_a_refused_cache_append_is_repaired_by_the_next_read(self):
        """THE acceptance test: force W.append to refuse after a successful bead write.

        On unmodified code the cache keeps no claim and nothing repairs it: the
        two sides stay disagreed forever. With reconcile-on-read the record is
        applied on the next read and the disagreement is gone.
        """
        team = _team(self.state())
        _create(team)

        event = {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                 "at": "2026-12-08T16:10:00.000Z"}
        token = PEND.record_pending(team, event, "alice")
        PEND.mark_committed(team, token)

        # The bead accepted it; the cache append refuses (the window).
        with self._refuse_cache(W.OP_CLAIM):
            with self.assertRaises(Exception):
                W.append(team, event)

        self.assertFalse(_cache_has(team, W.OP_CLAIM),
                         "precondition: the cache refused the claim")
        self.assertEqual(len(_pending_records(team)), 1,
                         "the record must survive the refusal, or the divergence is permanent")

        # Now the cold read: the bead carries it, so the read must apply it.
        with self.patch_bead(True):
            outcome = PEND.resolve(team)

        self.assertEqual(len(outcome["applied"]), 1,
                         "the read must apply the bead-accepted event")
        self.assertTrue(_cache_has(team, W.OP_CLAIM),
                        "the cache must now agree with the bead")
        self.assertEqual(_pending_records(team), [], "the applied record must be cleared")

    def test_the_repair_is_idempotent(self):
        """A second read must not append the same claim twice."""
        team = _team(self.state())
        _create(team)
        event = {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                 "at": "2026-12-08T16:11:00.000Z"}
        token = PEND.record_pending(team, event, "alice")
        PEND.mark_committed(team, token)

        with self.patch_bead(True):
            PEND.resolve(team)
            second = PEND.resolve(team)

        self.assertEqual(len(second["applied"]), 0, "nothing left to apply")
        claims = [e for e in _cache_events(team) if e.get("op") == W.OP_CLAIM]
        self.assertEqual(len(claims), 1, "idempotent: exactly one claim in the cache")

    def test_without_the_record_the_divergence_is_permanent(self):
        """Negative control: today's behaviour. No record means no repair."""
        team = _team(self.state())
        _create(team)
        event = {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                 "at": "2026-12-08T16:12:00.000Z"}

        with self._refuse_cache(W.OP_CLAIM):
            with self.assertRaises(Exception):
                W.append(team, event)

        # No record was taken, so reconcile has nothing to work with -- this is
        # exactly the pre-W-72 state and the reason the repair is needed.
        outcome = PEND.resolve(team)
        self.assertEqual(outcome["applied"], [])
        self.assertFalse(_cache_has(team, W.OP_CLAIM),
                         "control broken: without a record the claim must stay missing")


class CrashSimulationTests(_SidecarTest):
    """Kill between the two calls; a cold read must reach a single answer.

    The ruling makes this a separate requirement: the refusal case can be
    retried by a human, but a crash cannot, so it needs its own proof.
    """

    def test_a_crash_after_the_bead_write_is_resolved_on_read(self):
        """The process dies after the bead write, before the cache append."""
        team = _team(self.state())
        _create(team)
        event = {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                 "at": "2026-12-08T16:20:00.000Z"}

        # Simulate the crash: record + bead landed, cache never appended, and
        # the process never reached mark_committed. This is the state a killed
        # process actually leaves -- the record is still `pending`.
        PEND.record_pending(team, event, "alice")
        self.assertFalse(_cache_has(team, W.OP_CLAIM), "precondition: cache never saw it")

        # The lifecycle comment is written LAST by native_write, so its presence
        # proves the bead completed even though our record still says pending.
        # That is why classification must read the bead, not the record state.
        with self.patch_bead(True):
            outcome = PEND.resolve(team)

        self.assertEqual(len(outcome["applied"]), 1,
                         "a pending record the bead DOES carry must be applied, not discarded")
        self.assertTrue(_cache_has(team, W.OP_CLAIM), "the cold read reached a single answer")

    def test_a_crash_before_the_bead_write_is_discarded(self):
        """The other half: the bead provably never moved, so nothing is applied."""
        team = _team(self.state())
        _create(team)
        event = {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                 "at": "2026-12-08T16:21:00.000Z"}
        PEND.record_pending(team, event, "alice")

        with self.patch_bead(False):
            outcome = PEND.resolve(team)

        self.assertEqual(len(outcome["discarded"]), 1)
        self.assertEqual(outcome["applied"], [], "nothing to apply: the bead never moved")
        self.assertFalse(_cache_has(team, W.OP_CLAIM), "the cache must stay untouched")

    def test_an_unreadable_bead_is_never_guessed_at(self):
        """Fail closed: a bead we cannot read is unresolved, not 'nothing happened'.

        Treating an unreadable bead as 'discard' would throw away a real mutation
        -- the silent half-write the ruling explicitly forbids.
        """
        team = _team(self.state())
        _create(team)
        event = {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                 "at": "2026-12-08T16:22:00.000Z"}
        token = PEND.record_pending(team, event, "alice")

        with self.patch_bead(None):
            outcome = PEND.resolve(team)

        self.assertEqual(len(outcome["unresolved"]), 1, "must be reported, not decided")
        self.assertEqual(outcome["discarded"], [], "must NOT be discarded on a failed read")
        self.assertEqual(len(_pending_records(team)), 1,
                         "the record must be kept so a later read can resolve it")
        self.assertFalse(_cache_has(team, W.OP_CLAIM))

    def test_the_record_state_alone_never_decides(self):
        """A `pending` record the bead carries must be applied.

        This is the specific trap: `pending` looks like 'never reached the bead',
        but native_write is multi-step, so a crash inside it leaves `pending`
        with the bead already moved.
        """
        team = _team(self.state())
        _create(team)
        event = {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                 "at": "2026-12-08T16:23:00.000Z"}
        PEND.record_pending(team, event, "alice")
        self.assertEqual(_pending_records(team)[0]["state"], PEND.STATE_PENDING)

        with self.patch_bead(True):
            outcome = PEND.resolve(team)

        self.assertEqual(len(outcome["applied"]), 1,
                         "classification must come from the bead, not from our own state field")
        self.assertTrue(_cache_has(team, W.OP_CLAIM))


class FailClosedTests(_SidecarTest):
    """The ruling's hard limit: copy the bead's truth, never choose it."""

    def test_an_unappliable_record_is_reported_not_silently_dropped(self):
        """Refusing to pick between two states means REPORTING the conflict.

        The record must survive and be named in ``conflicts``, so the divergence
        stays visible. It must never be discarded as though the write had not
        happened -- that would silently choose the cache over the bead.
        """
        team = _team(self.state())
        _create(team)
        # A far-future stamp makes this deterministically "not superseded": no
        # cache event can be later than it, so the classifier must say False and
        # the conflict path is what gets exercised.
        event = {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                 "at": "2099-01-01T00:00:00.000Z"}
        token = PEND.record_pending(team, event, "alice")
        PEND.mark_committed(team, token)

        with self.patch_bead(True), \
                mock.patch.object(W, "append", side_effect=W.HerdrTeamError("nope", "x", 1)):
            outcome = PEND.resolve(team)

        self.assertEqual(len(outcome["conflicts"]), 1,
                         "an unappliable record must be reported as a conflict")
        self.assertIn("nope", str(outcome["conflicts"][0].get("error")),
                      "the conflict must carry the reason the cache refused")
        self.assertEqual(outcome["discarded"], [],
                         "a bead-carried record must never be discarded as absent")
        self.assertEqual(len(_pending_records(team)), 1,
                         "the record must survive so the conflict stays visible")

    def test_one_unappliable_record_does_not_stop_the_others(self):
        """Live regression (2026-12-08): a stale record aborted the whole pass.

        A superseded W-74 review raised out of ``resolve`` and took the W-56
        claim behind it with it, so ``work verify`` kept reporting a divergence
        that no read could repair. Every record must be classified independently.
        """
        team = _team(self.state())
        _create(team, wid="W-1")
        _create(team, wid="W-2")

        stale = {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                 "at": "2099-01-01T00:00:00.000Z"}
        good = {"op": W.OP_CLAIM, "id": "W-2", "by": "alice", "gen": 1, "n": 1,
                "at": "2099-01-01T00:00:01.000Z"}
        PEND.record_pending(team, stale, "alice")
        PEND.record_pending(team, good, "alice")

        real_append = W.append

        def append(before, event, *a, **k):
            if str(event.get("id")) == "W-1":
                raise W.HerdrTeamError("nope", "superseded", 1)
            return real_append(before, event, *a, **k)

        with self.patch_bead(True), mock.patch.object(W, "append", side_effect=append):
            outcome = PEND.resolve(team)

        self.assertEqual(len(outcome["conflicts"]), 1, "the stale record is reported")
        self.assertEqual(len(outcome["applied"]), 1,
                         "the healthy record behind it must still be applied")
        self.assertTrue(_cache_has(team, W.OP_CLAIM, "W-2"),
                        "one poisoned hint must not disable the self-heal")

    def test_a_superseded_record_is_dropped_not_replayed_out_of_order(self):
        """W-73's lesson: an older event must not be replayed over a newer one.

        A record can outlive its usefulness -- the cache already replayed a
        LATER event for the same item. Replaying the old one would apply history
        out of order and corrupt the status, so the hint is dropped and the bead
        stays authoritative.

        The classifier is reached only when the replay is REFUSED, so the test
        forces the refusal: this is the exact live shape (a superseded W-74
        review refused with "W-74 is done, not waiting for review").
        """
        team = _team(self.state())
        _create(team)
        # The cache has moved past the recorded event.
        W.append(team, {"op": W.OP_UPDATE, "id": "W-1", "title": "moved on",
                        "by": "alice", "at": "2026-12-08T16:34:30.000Z"})

        event = {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                 "at": "2026-12-08T16:34:00.000Z"}
        PEND.record_pending(team, event, "alice")

        with self.patch_bead(True), \
                mock.patch.object(W, "append",
                                  side_effect=W.HerdrTeamError("nope", "too late", 1)):
            outcome = PEND.resolve(team)

        self.assertEqual(len(outcome["superseded"]), 1,
                         "an event older than what the cache already replayed is superseded")
        self.assertEqual(outcome["conflicts"], [], "supersession is not a conflict")
        claims = [e for e in _cache_events(team) if e.get("op") == W.OP_CLAIM]
        self.assertEqual(claims, [], "the stale claim must not be appended out of order")
        self.assertEqual(_pending_records(team), [],
                         "a superseded hint is spent and must not linger")

    def test_seam_write_is_not_attempted_when_the_cache_refuses_on_read(self):
        """Reconcile replays; it must never write the bead as a side effect."""
        team = _team(self.state())
        _create(team)
        event = {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1, "n": 1,
                 "at": "2026-12-08T16:31:00.000Z"}
        token = PEND.record_pending(team, event, "alice")
        PEND.mark_committed(team, token)

        calls = []
        with self.patch_bead(True), \
                mock.patch.object(WS, "native_write", side_effect=lambda *a, **k: calls.append(a)):
            PEND.resolve(team)

        self.assertEqual(calls, [], "reconcile may copy the bead into the cache, never write the bead")


class SidecarIsNotInTheEventStreamTests(_SidecarTest):
    """The sidecar must be a sidecar: it can never become work.jsonl truth."""

    def test_the_pending_file_is_not_the_cache_file(self):
        team = _team(self.state())
        self.assertNotEqual(PEND.pending_path(team), W.work_jsonl(team))
        self.assertEqual(PEND.pending_path(team).name, "work.pending.jsonl")

    def test_sidecar_records_never_appear_in_the_cache(self):
        team = _team(self.state())
        _create(team)
        before = len(_cache_events(team))
        PEND.record_pending(team, {"op": W.OP_CLAIM, "id": "W-1", "by": "a",
                                   "gen": 1, "n": 1, "at": "2026-12-08T16:40:00.000Z"}, "a")
        self.assertEqual(len(_cache_events(team)), before,
                         "recording intent must not touch the event stream")


if __name__ == "__main__":
    unittest.main()
