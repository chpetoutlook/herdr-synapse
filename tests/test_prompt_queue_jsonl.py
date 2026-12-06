"""PromptQueueJsonlStore (A-1): WAL + atomic snapshot + replay.

These tests drive the store directly, without the queue core, so the durability
contract is proven on its own: every transition is one fsynced append; the
snapshot is an atomically-renamed convenience that is trusted only while it is
exactly current; a log replayed with no snapshot yields the same state; and the
structural transition guards refuse impossible log lines.
"""
from __future__ import annotations

import json
import unittest

from support import TempState

from herdr_team import prompt_queue_jsonl as S
from herdr_team.errors import HerdrTeamError


class Rig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.team = self.ts.team

    def enqueue(self, **fields):
        event = {"op": S.OP_ENQUEUE, "team": self.ts.team_name, "prompt": "do the thing"}
        event.update(fields)
        state, stored = S.append(self.team, event)
        return state, stored

    def events(self):
        return S.read_events(self.team)


class AppendAndReplay(Rig):
    def test_enqueue_allocates_sequential_ids(self):
        _, a = self.enqueue()
        _, b = self.enqueue()
        self.assertEqual((a["id"], b["id"]), (1, 2))
        self.assertEqual(S.load(self.team).next_id, 3)

    def test_every_transition_is_one_append(self):
        self.enqueue()
        S.append(self.team, {"op": S.OP_CLAIM, "id": 1, "member": "alpha-worker"})
        S.append(self.team, {"op": S.OP_DELIVER, "id": 1, "evidence": {"result": "landed"}})
        S.append(self.team, {"op": S.OP_COMPLETE, "id": 1, "response": "done"})
        self.assertEqual([e["op"] for e in self.events()],
                         ["enqueue", "claim", "deliver", "complete"])

    def test_state_replays_to_the_log(self):
        self.enqueue(priority=2)
        S.append(self.team, {"op": S.OP_CLAIM, "id": 1, "member": "alpha-worker"})
        S.append(self.team, {"op": S.OP_DELIVER, "id": 1, "evidence": {"result": "landed_working"}})
        replayed = S.replay(self.team)
        loaded = S.load(self.team)
        self.assertEqual(replayed.items, loaded.items)
        self.assertEqual(replayed.items[1]["status"], S.STATUS_DELIVERED)

    def test_defaults_are_filled_on_enqueue(self):
        _, stored = self.enqueue()
        item = S.load(self.team).items[1]
        self.assertEqual(item["status"], S.STATUS_PENDING)
        self.assertEqual(item["session"], S.DEFAULT_SESSION)
        self.assertEqual(item["original_priority"], 5)
        self.assertEqual(item["attempts"], 0)
        self.assertIsNotNone(item["submitted_at"])


class SnapshotTrust(Rig):
    def test_snapshot_written_and_current(self):
        self.enqueue()
        snapshot = json.loads(open(S.state_path(self.team), "rb").read())
        self.assertEqual(snapshot["seq"], 1)
        self.assertEqual(snapshot["v"], S.QUEUE_VERSION)

    def test_stale_snapshot_is_discarded(self):
        # A snapshot claiming seq 1 while the log has two events is not trusted.
        self.enqueue()
        self.enqueue()
        snap = json.loads(open(S.state_path(self.team), "rb").read())
        snap["seq"] = 1
        open(S.state_path(self.team), "w", encoding="utf-8").write(json.dumps(snap))
        self.assertEqual(len(S.load(self.team).items), 2)

    def test_corrupt_snapshot_falls_back_to_replay(self):
        self.enqueue()
        open(S.state_path(self.team), "w", encoding="utf-8").write("{not json")
        self.assertEqual(len(S.load(self.team).items), 1)

    def test_missing_snapshot_falls_back_to_replay(self):
        self.enqueue()
        S.state_path(self.team).unlink()
        self.assertEqual(len(S.load(self.team).items), 1)

    def test_snapshot_with_string_keys_is_rekeyed(self):
        self.enqueue()
        state = S.load(self.team)   # via snapshot: items keyed by "1" in the file
        self.assertIn(1, state.items)
        self.assertNotIn("1", state.items)


class TornLog(Rig):
    def test_torn_final_line_is_skipped(self):
        self.enqueue()
        with open(S.wal_path(self.team), "ab") as fh:
            fh.write(b'{"op": "enqueue", "id": 2, "prom')  # no newline, truncated
        self.assertEqual(len(S.read_events(self.team)), 1)   # the torn line is gone
        self.assertEqual(len(S.load(self.team).items), 1)

    def test_foreign_line_is_skipped(self):
        self.enqueue()
        with open(S.wal_path(self.team), "ab") as fh:
            fh.write(b'{"op": "not_a_queue_op"}\n')
            fh.write(b'[1,2,3]\n')
        self.assertEqual(len(S.read_events(self.team)), 1)


class CrashMidTransition(Rig):
    """A crash after the append but before the snapshot leaves a replayable log."""

    def test_append_survives_snapshot_loss(self):
        self.enqueue()
        S.append(self.team, {"op": S.OP_CLAIM, "id": 1, "member": "alpha-worker"})
        S.append(self.team, {"op": S.OP_DELIVER, "id": 1, "evidence": {"r": 1}})
        S.state_path(self.team).unlink()   # simulate the snapshot never landing
        item = S.load(self.team).items[1]
        self.assertEqual(item["status"], S.STATUS_DELIVERED)


class TransitionGuards(Rig):
    def test_deliver_requires_in_flight(self):
        self.enqueue()
        with self.assertRaises(HerdrTeamError) as ctx:
            S.append(self.team, {"op": S.OP_DELIVER, "id": 1, "evidence": {}})
        self.assertEqual(ctx.exception.code, "queue_bad_transition")

    def test_unknown_id_is_refused(self):
        with self.assertRaises(HerdrTeamError) as ctx:
            S.append(self.team, {"op": S.OP_CANCEL, "id": 99, "reason": "x"})
        self.assertEqual(ctx.exception.code, "queue_item_unknown")

    def test_unknown_op_is_refused(self):
        with self.assertRaises(HerdrTeamError) as ctx:
            S.append(self.team, {"op": "frobnicate", "id": 1})
        self.assertEqual(ctx.exception.code, "queue_op_unknown")

    def test_priority_out_of_range_refused(self):
        with self.assertRaises(HerdrTeamError) as ctx:
            self.enqueue(priority=10)
        self.assertEqual(ctx.exception.code, "invalid_priority")

    def test_zero_ttl_refused(self):
        with self.assertRaises(HerdrTeamError) as ctx:
            self.enqueue(ttl_s=0)
        self.assertEqual(ctx.exception.code, "invalid_ttl")

    def test_duplicate_id_refused(self):
        self.enqueue()
        with self.assertRaises(HerdrTeamError) as ctx:
            self.enqueue(id=1)
        self.assertEqual(ctx.exception.code, "queue_id_taken")

    def test_archive_requires_completed(self):
        self.enqueue()
        with self.assertRaises(HerdrTeamError):
            S.append(self.team, {"op": S.OP_ARCHIVE, "id": 1})


class FailAndRetry(Rig):
    def test_fail_with_retry_returns_to_pending_once_attempts_allow(self):
        self.enqueue(max_retries=2)
        # simulate a claim: attempts are set by the core; drive deliver/fail directly
        S.append(self.team, {"op": S.OP_CLAIM, "id": 1, "member": "alpha-worker"})
        S.append(self.team, {"op": S.OP_DELIVER, "id": 1, "evidence": {}})
        state = S.append(self.team, {"op": S.OP_FAIL, "id": 1, "error": "transient", "retry": True})[0]
        self.assertEqual(state.items[1]["status"], S.STATUS_PENDING)
        self.assertEqual(state.items[1]["last_error"], "transient")
        self.assertIsNone(state.items[1]["lease_expires"])

    def test_fail_exhausted_dead_letters(self):
        self.enqueue(max_retries=0)
        S.append(self.team, {"op": S.OP_CLAIM, "id": 1, "member": "alpha-worker"})
        S.append(self.team, {"op": S.OP_DELIVER, "id": 1, "evidence": {}})
        state = S.append(self.team, {"op": S.OP_FAIL, "id": 1, "error": "boom", "retry": True})[0]
        self.assertEqual(state.items[1]["status"], S.STATUS_DEAD_LETTER)

    def test_fail_without_retry_dead_letters(self):
        self.enqueue(max_retries=5)
        S.append(self.team, {"op": S.OP_CLAIM, "id": 1, "member": "alpha-worker"})
        S.append(self.team, {"op": S.OP_DELIVER, "id": 1, "evidence": {}})
        state = S.append(self.team, {"op": S.OP_FAIL, "id": 1, "error": "wrong occupant", "retry": False})[0]
        self.assertEqual(state.items[1]["status"], S.STATUS_DEAD_LETTER)


class PauseResume(Rig):
    def test_pause_and_resume_are_team_level(self):
        S.append(self.team, {"op": S.OP_PAUSE})
        self.assertTrue(S.load(self.team).paused)
        S.append(self.team, {"op": S.OP_RESUME})
        self.assertFalse(S.load(self.team).paused)


if __name__ == "__main__":
    unittest.main()
