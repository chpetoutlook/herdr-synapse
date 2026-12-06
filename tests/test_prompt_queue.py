"""PromptQueue core semantics over the JSONL store.

The store's own durability is proven in ``test_prompt_queue_jsonl.py``; this suite
drives the public API and pins the *semantics* the design makes load-bearing:

* ordering - priority desc, then submitted_at asc, then id asc (C-ORD-01);
* per-member in-flight cap = 1 (INV-02, C-DEL-03);
* echo rejection through the shared predicate (A-3), so a nudge marker can never
  be queued as a prompt;
* idempotency on ``(session, correlation_id)`` including a raced submit (INV-10);
* ``delivered`` is not ``completed`` (C-DEL-04, INV-06);
* TTL and lease expiry both land in a terminal/visible place, never silently
  (INV-05), and a delivered-but-unacked item requeues like an in-flight one
  (PRF F-01).
"""
from __future__ import annotations

import threading
import unittest

from support import TempState

from herdr_team import prompt_queue_jsonl as S
from herdr_team.errors import HerdrTeamError
from herdr_team.prompt_queue import PromptQueue


# A fixed clock so lease/TTL arithmetic is exact; per-test offsets move it.
T0 = 1_800_000_000.0


class Rig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.team = self.ts.team
        self.clock = T0

    def q(self, **kw) -> PromptQueue:
        kw.setdefault("now", lambda: self.clock)
        return PromptQueue(self.team, **kw)

    def advance(self, seconds: float) -> None:
        self.clock += seconds


class Enqueue(Rig):
    def test_item_is_pending_with_defaults(self):
        item = self.q().enqueue("summarise the deadline list")
        self.assertEqual(item["status"], S.STATUS_PENDING)
        self.assertEqual(item["session"], S.DEFAULT_SESSION)
        self.assertEqual(item["priority"], 5)
        self.assertEqual(item["original_priority"], 5)
        self.assertEqual(item["attempts"], 0)
        self.assertEqual(item["prompt"], "summarise the deadline list")

    def test_empty_prompt_refused(self):
        with self.assertRaises(HerdrTeamError) as ctx:
            self.q().enqueue("   ")
        self.assertEqual(ctx.exception.code, "prompt_empty")

    def test_echo_marker_prefix_refused(self):
        with self.assertRaises(HerdrTeamError) as ctx:
            self.q().enqueue("[herdr-team alpha] nudge alpha to check the board")
        self.assertEqual(ctx.exception.code, "echo_rejected")

    def test_echo_nonce_refused(self):
        with self.assertRaises(HerdrTeamError) as ctx:
            self.q().enqueue("please re-read [n12] and continue")
        self.assertEqual(ctx.exception.code, "echo_rejected")

    def test_reserved_member_refused(self):
        for seat in ("human", "system"):
            with self.assertRaises(HerdrTeamError) as ctx:
                self.q().enqueue("say hi", target_member=seat)
            self.assertEqual(ctx.exception.code, "reserved_member")

    def test_priority_range_and_kind_checked(self):
        with self.assertRaises(HerdrTeamError) as ctx:
            self.q().enqueue("x", priority=42)
        self.assertEqual(ctx.exception.code, "invalid_priority")
        with self.assertRaises(HerdrTeamError) as ctx:
            self.q().enqueue("x", kind="gossip")
        self.assertEqual(ctx.exception.code, "invalid_kind")

    def test_correlation_id_is_idempotent(self):
        q = self.q()
        first = q.enqueue("do the audit", correlation_id="audit-1")
        again = q.enqueue("do the audit", correlation_id="audit-1")
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(len(S.read_events(self.team)), 1)   # no second append

    def test_idempotency_is_scoped_to_session(self):
        a = self.q(session="s1").enqueue("run", correlation_id="k")
        b = self.q(session="s2").enqueue("run", correlation_id="k")
        self.assertNotEqual(a["id"], b["id"])

    def test_terminal_item_does_not_block_same_key(self):
        q = self.q()
        first = q.enqueue("run", correlation_id="k")
        q.next_for_member("alpha-worker")
        q.mark_completed(first["id"], response="ok")
        second = q.enqueue("run again", correlation_id="k")
        self.assertNotEqual(first["id"], second["id"])

    def test_racing_submits_of_one_key_yield_one_item(self):
        results, errors = [], []

        def submit():
            try:
                results.append(self.q().enqueue("run", correlation_id="race"))
            except Exception as exc:   # pragma: no cover - only on a real bug
                errors.append(exc)

        threads = [threading.Thread(target=submit) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertFalse(errors, errors)
        self.assertEqual(len({r["id"] for r in results}), 1)
        live = [e for e in S.read_events(self.team) if e["op"] == S.OP_ENQUEUE]
        self.assertEqual(len(live), 1)


class Ordering(Rig):
    def test_priority_then_submitted_then_id(self):
        q = self.q()
        low = q.enqueue("low", priority=3)
        self.advance(1)
        urgent = q.enqueue("urgent", priority=9)
        self.advance(1)
        urgent2 = q.enqueue("urgent2", priority=9)

        chosen = q.next_for_member("alpha-worker")
        self.assertEqual(chosen["id"], urgent["id"])           # priority beats age
        q.mark_completed(chosen["id"])
        chosen = q.next_for_member("alpha-worker")
        self.assertEqual(chosen["id"], urgent2["id"])          # FIFO within priority
        q.mark_completed(chosen["id"])
        chosen = q.next_for_member("alpha-worker")
        self.assertEqual(chosen["id"], low["id"])

    def test_nine_is_served_before_five_even_when_submitted_later(self):
        """seed.md row 13: priority 9 submitted after priority 5 is delivered first."""
        q = self.q()
        routine = q.enqueue("routine", priority=5)
        self.advance(60)
        urgent = q.enqueue("urgent", priority=9)
        chosen = q.next_for_member("alpha-worker")
        self.assertEqual(chosen["id"], urgent["id"])
        q.mark_completed(chosen["id"])
        self.assertEqual(q.next_for_member("alpha-worker")["id"], routine["id"])

    def test_unset_member_is_eligible_for_anyone(self):
        item = self.q().enqueue("anyone")
        self.assertIsNone(item["member"])
        self.assertEqual(self.q().next_for_member("beta-worker")["id"], item["id"])

    def test_targeted_item_only_for_its_member(self):
        q = self.q()
        item = q.enqueue("alpha only", target_member="alpha-worker")
        self.assertIsNone(q.next_for_member("beta-worker"))
        self.assertEqual(q.next_for_member("alpha-worker")["id"], item["id"])

    def test_empty_queue_returns_none(self):
        self.assertIsNone(self.q().next_for_member("alpha-worker"))


class MemberCap(Rig):
    def test_member_holding_an_item_gets_none(self):
        q = self.q()
        q.enqueue("first")
        q.enqueue("second")
        first = q.next_for_member("alpha-worker")
        self.assertIsNotNone(first)
        self.assertIsNone(q.next_for_member("alpha-worker"))   # cap = 1

    def test_other_member_is_unaffected(self):
        q = self.q()
        q.enqueue("first")
        q.enqueue("second")
        q.next_for_member("alpha-worker")
        self.assertIsNotNone(q.next_for_member("beta-worker"))

    def test_completion_frees_the_slot(self):
        q = self.q()
        q.enqueue("first")
        q.enqueue("second")
        first = q.next_for_member("alpha-worker")
        q.mark_completed(first["id"], response="ok")
        self.assertIsNotNone(q.next_for_member("alpha-worker"))

    def test_paused_queue_serves_nothing(self):
        q = self.q()
        q.enqueue("first")
        q.pause()
        self.assertIsNone(q.next_for_member("alpha-worker"))
        q.resume()
        self.assertIsNotNone(q.next_for_member("alpha-worker"))


class DeliveredNotCompleted(Rig):
    def test_claim_then_deliver_then_complete(self):
        q = self.q()
        item = q.enqueue("check the build")
        claimed = q.next_for_member("alpha-worker")
        self.assertEqual(claimed["status"], S.STATUS_IN_FLIGHT)
        self.assertEqual(claimed["attempts"], 1)

        delivered = q.mark_delivered(item["id"], {"result": "landed_working"}, assigned_pane="pane-3")
        self.assertEqual(delivered["status"], S.STATUS_DELIVERED)
        self.assertEqual(delivered["assigned_pane"], "pane-3")
        self.assertIsNotNone(delivered["delivered_at"])

        done = q.mark_completed(item["id"], response="green")
        self.assertEqual(done["status"], S.STATUS_COMPLETED)
        self.assertEqual(done["response"], "green")

    def test_delivering_an_unclaimed_item_is_refused(self):
        q = self.q()
        item = q.enqueue("x")
        with self.assertRaises(HerdrTeamError) as ctx:
            q.mark_delivered(item["id"], {})
        self.assertEqual(ctx.exception.code, "queue_bad_transition")


class FailureAndRetry(Rig):
    def test_fail_with_retry_returns_to_pending(self):
        q = self.q()
        item = q.enqueue("x", max_retries=2)
        q.next_for_member("alpha-worker")
        q.mark_delivered(item["id"], {})
        failed = q.fail(item["id"], "transient", retry=True)
        self.assertEqual(failed["status"], S.STATUS_PENDING)
        self.assertEqual(failed["last_error"], "transient")

    def test_retry_keeps_its_place(self):
        q = self.q()
        first = q.enqueue("first")
        self.advance(1)
        q.enqueue("second")
        q.next_for_member("alpha-worker")
        q.fail(first["id"], "transient", retry=True)
        again = q.next_for_member("alpha-worker")
        self.assertEqual(again["id"], first["id"])   # no reordering on retry

    def test_exhausted_retries_dead_letter(self):
        q = self.q()
        item = q.enqueue("x", max_retries=0)
        q.next_for_member("alpha-worker")
        failed = q.fail(item["id"], "boom", retry=True)
        self.assertEqual(failed["status"], S.STATUS_DEAD_LETTER)

    def test_fail_without_retry_dead_letters(self):
        q = self.q()
        item = q.enqueue("x", max_retries=9)
        q.next_for_member("alpha-worker")
        failed = q.fail(item["id"], "wrong occupant", retry=False)
        self.assertEqual(failed["status"], S.STATUS_DEAD_LETTER)


class Expiry(Rig):
    def test_ttl_expired_pending_is_dead_lettered(self):
        q = self.q(ttl_s=10)
        item = q.enqueue("x")
        self.advance(11)
        self.assertIsNone(q.next_for_member("alpha-worker"))
        self.assertEqual(q.get(item["id"])["status"], S.STATUS_DEAD_LETTER)
        self.assertEqual(q.get(item["id"])["last_error"], "ttl expired")

    def test_lease_expired_in_flight_requeues(self):
        q = self.q(lease_s=10, max_retries=3)
        item = q.enqueue("x")
        q.next_for_member("alpha-worker")
        self.advance(11)
        # Cap must not keep the member stuck behind an expired lease.
        again = q.next_for_member("alpha-worker")
        self.assertEqual(again["id"], item["id"])
        self.assertEqual(again["status"], S.STATUS_IN_FLIGHT)
        self.assertEqual(again["attempts"], 2)

    def test_lease_expired_delivered_requeues_like_in_flight(self):
        # PRF F-01: a delivered-but-unacked item must not hold the member forever.
        q = self.q(lease_s=10, max_retries=3)
        item = q.enqueue("x")
        q.next_for_member("alpha-worker")
        q.mark_delivered(item["id"], {"result": "landed"})
        self.advance(11)
        again = q.next_for_member("alpha-worker")
        self.assertIsNotNone(again)
        self.assertEqual(again["id"], item["id"])
        self.assertEqual(q.get(item["id"])["last_error"], "lease expired")

    def test_lease_exhaustion_dead_letters(self):
        q = self.q(lease_s=10, max_retries=0)
        item = q.enqueue("x")
        q.next_for_member("alpha-worker")
        self.advance(11)
        self.assertEqual(q.sweep_expired()[0]["status"], S.STATUS_DEAD_LETTER)
        self.assertEqual(q.get(item["id"])["status"], S.STATUS_DEAD_LETTER)

    def test_extend_lease_keeps_it_alive(self):
        q = self.q(lease_s=10)
        item = q.enqueue("x")
        q.next_for_member("alpha-worker")
        self.advance(8)
        q.extend_lease(item["id"], 100)
        self.advance(8)
        self.assertEqual(q.sweep_expired(), [])                # not expired
        self.assertEqual(q.get(item["id"])["status"], S.STATUS_IN_FLIGHT)
        self.assertIsNone(q.next_for_member("alpha-worker"))   # cap still held


class ReassignCancel(Rig):
    def test_reassign_moves_pending_item(self):
        q = self.q()
        item = q.enqueue("x", target_member="alpha-worker")
        moved = q.reassign(item["id"], "alpha-worker", "beta-worker")
        self.assertEqual(moved["member"], "beta-worker")
        self.assertIsNone(q.next_for_member("alpha-worker"))
        self.assertEqual(q.next_for_member("beta-worker")["id"], item["id"])

    def test_reassign_wrong_source_refused(self):
        q = self.q()
        item = q.enqueue("x", target_member="alpha-worker")
        with self.assertRaises(HerdrTeamError) as ctx:
            q.reassign(item["id"], "beta-worker", "gamma-worker")
        self.assertEqual(ctx.exception.code, "member_mismatch")

    def test_cancel_dead_letters_with_reason(self):
        q = self.q()
        item = q.enqueue("x")
        out = q.cancel(item["id"], "operator withdrew it")
        self.assertEqual(out["status"], S.STATUS_DEAD_LETTER)
        self.assertEqual(out["last_error"], "operator withdrew it")


class AsyncComplete(Rig):
    def test_completing_a_delivered_item_without_response(self):
        # The daemon may observe completion after the fact; the API records it.
        q = self.q()
        item = q.enqueue("x")
        q.next_for_member("alpha-worker")
        q.mark_delivered(item["id"], {})
        done = q.mark_completed(item["id"])
        self.assertEqual(done["status"], S.STATUS_COMPLETED)
        self.assertIsNone(done["response"])

    def test_pull_path_may_complete_directly_from_in_flight(self):
        # A pull worker holds the item in IN_FLIGHT (it never went through the
        # daemon's push delivery), so completion from IN_FLIGHT is allowed.
        q = self.q()
        item = q.enqueue("x")
        q.next_for_member("alpha-worker")
        done = q.mark_completed(item["id"], response="pulled")
        self.assertEqual(done["status"], S.STATUS_COMPLETED)


class Archive(Rig):
    def test_old_completed_items_archive_and_leave_the_default_listing(self):
        q = self.q()
        item = q.enqueue("x")
        q.next_for_member("alpha-worker")
        q.mark_completed(item["id"])
        self.advance(31 * 86400)
        self.assertEqual(q.archive(older_than_days=30), 1)
        self.assertEqual(q.get(item["id"])["status"], S.STATUS_ARCHIVED)
        self.assertEqual(q.list(), [])
        self.assertEqual(len(q.list(include_archived=True)), 1)

    def test_young_completed_items_are_not_archived(self):
        q = self.q()
        item = q.enqueue("x")
        q.next_for_member("alpha-worker")
        q.mark_completed(item["id"])
        self.assertEqual(q.archive(older_than_days=30), 0)


class Reads(Rig):
    def test_list_filters_by_status_and_member(self):
        q = self.q()
        a = q.enqueue("a", target_member="alpha-worker")
        b = q.enqueue("b", target_member="beta-worker")
        q.next_for_member("alpha-worker")
        pending = q.list(status=S.STATUS_PENDING)
        self.assertEqual([i["id"] for i in pending], [b["id"]])
        self.assertEqual([i["id"] for i in q.list(member="alpha-worker")], [a["id"]])

    def test_list_rejects_unknown_status(self):
        with self.assertRaises(HerdrTeamError) as ctx:
            self.q().list(status="on_fire")
        self.assertEqual(ctx.exception.code, "invalid_status")

    def test_list_is_session_scoped(self):
        self.q(session="s1").enqueue("a")
        self.q(session="s2").enqueue("b")
        self.assertEqual(len(self.q(session="s1").list()), 1)

    def test_status_reports_counts_and_original_priority(self):
        q = self.q()
        first = q.enqueue("a", priority=3)
        q.enqueue("b", priority=3)
        q.enqueue("c", priority=1)
        claimed = q.next_for_member("alpha-worker")
        self.assertEqual(claimed["id"], first["id"])   # priority 3 beats 1, then FIFO
        q.mark_completed(first["id"])
        status = q.status()
        self.assertEqual(status["pending"], 2)
        self.assertEqual(status["in_flight"], 0)
        self.assertEqual(status["completed_24h"], 1)
        self.assertEqual(status["by_original_priority"]["3"], 2)
        self.assertEqual(status["by_original_priority"]["1"], 1)
        self.assertFalse(status["paused"])

    def test_status_median_delivery_to_ack(self):
        q = self.q()
        item = q.enqueue("x")
        q.next_for_member("alpha-worker")
        q.mark_delivered(item["id"], {})
        self.advance(5)
        q.mark_completed(item["id"])
        status = q.status()
        self.assertEqual(status["completed_24h"], 1)
        self.assertAlmostEqual(status["median_delivery_to_ack_s"], 5.0, places=2)

    def test_status_counts_stale_in_flight(self):
        q = self.q(lease_s=10)
        q.enqueue("x")
        q.next_for_member("alpha-worker")
        self.advance(11)
        self.assertEqual(q.status()["stale_in_flight"], 1)

    def test_batch_id_is_metadata_only(self):
        q = self.q()
        a = q.enqueue("a", batch_id="bt-1", correlation_id="a")
        b = q.enqueue("b", batch_id="bt-1", correlation_id="b")
        batch = q.list(batch_id="bt-1")
        self.assertEqual({i["id"] for i in batch}, {a["id"], b["id"]})
        # Each item keeps its own idempotency key.
        self.assertEqual(q.enqueue("a", batch_id="bt-1", correlation_id="a")["id"], a["id"])
        self.assertNotEqual(b["id"], a["id"])


class PromoteRetry(Rig):
    def test_promote_raises_current_but_not_original(self):
        q = self.q()
        item = q.enqueue("x", priority=3)
        promoted = q.promote(item["id"], 9)
        self.assertEqual(promoted["priority"], 9)
        self.assertEqual(promoted["original_priority"], 3)
        self.assertEqual(q.status()["by_original_priority"]["3"], 1)

    def test_promote_out_of_range_refused(self):
        q = self.q()
        item = q.enqueue("x")
        with self.assertRaises(HerdrTeamError) as ctx:
            q.promote(item["id"], 12)
        self.assertEqual(ctx.exception.code, "invalid_priority")

    def test_retry_reopens_a_dead_letter_item(self):
        q = self.q()
        item = q.enqueue("x", max_retries=0)
        q.next_for_member("alpha-worker")
        q.fail(item["id"], "boom", retry=True)
        self.assertEqual(q.get(item["id"])["status"], S.STATUS_DEAD_LETTER)
        reopened = q.retry(item["id"])
        self.assertEqual(reopened["status"], S.STATUS_PENDING)
        self.assertEqual(reopened["attempts"], 0)
        self.assertEqual(reopened["last_error"], "boom")
        self.assertIsNotNone(q.next_for_member("alpha-worker"))

    def test_retry_of_a_live_item_refused(self):
        q = self.q()
        item = q.enqueue("x")
        with self.assertRaises(HerdrTeamError) as ctx:
            q.retry(item["id"])
        self.assertEqual(ctx.exception.code, "queue_not_dead")


if __name__ == "__main__":
    unittest.main()
