"""The prompt queue's public API, over the JSONL store (amendment A-1).

A prompt is an instruction that has to reach one member, in order, exactly once,
and must not be reported done until the daemon has seen it land. This module is
the synchronous object the CLI, the daemon's delivery step and the supervisor
gate all call; it owns the queue's *semantics* - ordering, the per-member
in-flight cap, the idempotency key, the transition rules - and delegates all
durability to :mod:`herdr_team.prompt_queue_jsonl`, which is the only writer.

The design it implements is ``design/InterfaceSpec.md`` §2-§4 with the typed
amendments:

* A-1 - one JSONL store, in-memory index; no beads backend, no subprocess.
* A-3 - echo rejection reuses :func:`herdr_team.sanitize.echo_rejected` (the
  board's own predicate); completion is an *observed* event, never assumed.

State-changing methods return the item as it now stands (a plain ``dict``, the
store's record), so the CLI and daemon read one representation. Every method
that mutates writes exactly one event through the store; nothing here writes the
log directly.
"""
from __future__ import annotations

import secrets
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from herdr_team import prompt_queue_jsonl as S
from herdr_team import sanitize
from herdr_team import store
from herdr_team.errors import EXIT_REFUSED, HerdrTeamError
from herdr_team.paths import TeamPaths

#: Defaults; the supervisor's ``[queue]`` section overrides them per team.
DEFAULT_LEASE_S = 300
DEFAULT_TTL_S = 86400
DEFAULT_MAX_RETRIES = 3
#: Priority is 0 (least urgent) .. 9 (most urgent); aging raises toward 9.
PRIORITY_MIN = 0
PRIORITY_MAX = 9
DEFAULT_PRIORITY = 5

KIND_PROMPT = "prompt"
KIND_INSTRUCTION = "instruction"
KIND_QUESTION = "question"
KINDS = (KIND_PROMPT, KIND_INSTRUCTION, KIND_QUESTION)

#: C-AUTH-04: these seats are never a queue target.
RESERVED_MEMBERS = ("human", "system")

#: The recorded ``last_error`` for the two expiry paths, verbatim from the design
#: (seed.md:155/#17 "ttl expired"; seed.md:309 "lease expired"), so status output
#: and the acceptance sheet read the same string the design names.
REASON_TTL_EXPIRED = "ttl expired"
REASON_LEASE_EXPIRED = "lease expired"


def _iso(epoch: float) -> str:
    """Millisecond ISO-8601 UTC, the same shape as :func:`herdr_team.store.now_iso`."""
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + "{:03d}Z".format(dt.microsecond // 1000)


def _parse(iso_value: Optional[str]) -> Optional[float]:
    """Parse either ``...:SS.mmmZ`` (the store's shape) or ``...:SSZ``; ``None`` if unparseable."""
    if not iso_value:
        return None
    text = str(iso_value).strip()
    try:
        return datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text).timestamp()
    except ValueError:
        return None


def _refuse(code: str, message: str, **details: Any) -> HerdrTeamError:
    return HerdrTeamError(code, message, EXIT_REFUSED, details)


class PromptQueue:
    """A team's prompt queue. Construct per operation; it holds no state but the team."""

    def __init__(self, team: TeamPaths, *, lease_s: int = DEFAULT_LEASE_S,
                 ttl_s: int = DEFAULT_TTL_S, max_retries: int = DEFAULT_MAX_RETRIES,
                 session: Optional[str] = None, now: Optional[float] = None) -> None:
        self.team = team
        self.team_name = team.name
        self.lease_s = int(lease_s)
        self.ttl_s = int(ttl_s)
        self.max_retries = int(max_retries)
        self.session = session or S.DEFAULT_SESSION
        #: Injected in tests; ``None`` means the wall clock.
        self._now = now

    # -- time ------------------------------------------------------------

    def _now_ts(self) -> float:
        if self._now is None:
            return time.time()
        # Tests inject either a fixed epoch or a callable, so a clock can advance
        # between calls without rebuilding the queue.
        return float(self._now()) if callable(self._now) else float(self._now)

    def _now_iso(self) -> str:
        return store.now_iso() if self._now is None else _iso(self._now_ts())

    def _state(self) -> S.QueueState:
        return S.load(self.team)

    # -- submit ----------------------------------------------------------

    def enqueue(self, prompt: str, *, priority: int = DEFAULT_PRIORITY,
                target_member: Optional[str] = None, session: Optional[str] = None,
                interrupt: bool = False, requires_ack: bool = True,
                ttl_s: Optional[int] = None, metadata: Optional[Dict[str, Any]] = None,
                correlation_id: Optional[str] = None, batch_id: Optional[str] = None,
                kind: str = KIND_PROMPT, origin: Optional[str] = None,
                max_retries: Optional[int] = None) -> Dict[str, Any]:
        """Accept a prompt; returns the (new or existing) item.

        Idempotent on ``(session, correlation_id)``: a second submit with the
        same key returns the item already queued, unchanged (INV-10).
        """
        if not isinstance(prompt, str) or not prompt.strip():
            raise _refuse("prompt_empty", "a queued prompt must say something")
        if sanitize.echo_rejected(prompt):
            raise _refuse("echo_rejected",
                          "prompt carries a nudge marker ([herdr-team prefix or [n<digits>] nonce); "
                          "that is an echo, not a prompt")
        priority = int(priority)
        if not PRIORITY_MIN <= priority <= PRIORITY_MAX:
            raise _refuse("invalid_priority",
                          "priority must be {}..{}, got {}".format(PRIORITY_MIN, PRIORITY_MAX, priority))
        if target_member in (RESERVED_MEMBERS):
            raise _refuse("reserved_member",
                          "cannot target the {!r} seat".format(target_member))
        ttl = self.ttl_s if ttl_s is None else int(ttl_s)
        if ttl <= 0:
            raise _refuse("invalid_ttl", "ttl_s must be positive")
        if kind not in KINDS:
            raise _refuse("invalid_kind", "kind must be one of {}".format(", ".join(KINDS)))
        sess = session or self.session

        event = {
            "op": S.OP_ENQUEUE, "team": self.team_name, "member": target_member,
            "session": sess, "priority": priority, "original_priority": priority,
            "kind": kind, "interrupt": bool(interrupt), "requires_ack": bool(requires_ack),
            "ttl_s": ttl, "prompt": prompt, "metadata": dict(metadata or {}),
            "correlation_id": correlation_id, "batch_id": batch_id,
            "origin": origin, "at": self._now_iso(),
            "max_retries": self.max_retries if max_retries is None else int(max_retries),
        }
        # The dedupe predicate runs inside the store's lock, so the check and the
        # append are one critical section: two racing submits of one key produce
        # one item, not two live copies (INV-10).
        dedupe = None
        if correlation_id is not None:
            def dedupe(state: S.QueueState) -> Optional[Dict[str, Any]]:
                return self._find_by_correlation(state, sess, correlation_id)
        new_state, stored = S.append(self.team, event, dedupe=dedupe)
        return dict(new_state.items[stored["id"]])

    def _find_by_correlation(self, state: S.QueueState, session: str,
                             correlation_id: str) -> Optional[Dict[str, Any]]:
        """An outstanding item with this key, or ``None``.

        Only a live (pending/in_flight/delivered) item blocks a resubmit: once an
        item is terminal, the same correlation id may start fresh work.
        """
        for item in state.items.values():
            if (item.get("correlation_id") == correlation_id
                    and item.get("session") == session
                    and item["status"] in (S.STATUS_PENDING, S.STATUS_IN_FLIGHT, S.STATUS_DELIVERED)):
                return item
        return None

    # -- selection -------------------------------------------------------

    def _eligible(self, item: Dict[str, Any], member: str, session: str) -> bool:
        return (
            item["status"] == S.STATUS_PENDING
            and item.get("session") == session
            and (item.get("member") in (None, member))
        )

    def _order_key(self, item: Dict[str, Any]):
        # C-ORD-01: priority desc (9 is most urgent, seed.md:109), then submitted_at
        # asc, then id asc. The key negates priority so ``min`` picks 9 first; the
        # id is the final tiebreak, so two items submitted in the same millisecond
        # stay FIFO rather than depending on dict insertion order.
        submitted = _parse(item.get("submitted_at")) or 0.0
        return (-item.get("priority", DEFAULT_PRIORITY), submitted, item["id"])

    def next_for_member(self, member: str) -> Optional[Dict[str, Any]]:
        """Claim the member's next eligible item; ``None`` if paused or none.

        Atomically moves PENDING -> IN_FLIGHT (attempts++, lease set) in one
        ``claim`` event. TTL-expired candidates are dead-lettered before
        selection so they can never be handed out (INV-05). Per-member cap = 1:
        a member already holding an in-flight item gets ``None`` (INV-02).
        """
        state = self._state()
        if state.paused:
            return None
        # Expiry first: a member stuck behind an expired lease must be able to make
        # progress, so stale items are swept before the cap is consulted.
        if self.sweep_expired(state):
            state = self._state()
            if state.paused:
                return None
        for item in state.items.values():
            if item["status"] in S.OUTSTANDING and item.get("member") == member:
                return None   # cap = 1

        candidates = [i for i in state.items.values()
                      if self._eligible(i, member, self.session)]
        if not candidates:
            return None
        chosen = min(candidates, key=self._order_key)
        event = {"op": S.OP_CLAIM, "id": chosen["id"], "member": member,
                 "lease_expires": _iso(self._now_ts() + self.lease_s), "at": self._now_iso()}
        new_state, _ = S.append(self.team, event)
        return dict(new_state.items[chosen["id"]])

    # -- transitions -----------------------------------------------------

    def get(self, item_id: int) -> Optional[Dict[str, Any]]:
        return self._state().items.get(int(item_id))

    def mark_delivered(self, item_id: int, evidence: Dict[str, Any],
                       assigned_pane: Optional[str] = None,
                       lease_s: Optional[int] = None) -> Dict[str, Any]:
        """IN_FLIGHT -> DELIVERED: the daemon accepted the prompt into the pane.

        Delivered is *not* completed (C-DEL-04); it only records that the text
        reached the member. Completion is a separate, evidence-bearing step.

        The delivery event also carries a fresh lease, so a delivered-but-unacked
        item expires on its own (F-01) instead of holding the member forever.
        """
        event = {"op": S.OP_DELIVER, "id": int(item_id), "evidence": dict(evidence or {}),
                 "at": self._now_iso(),
                 "lease_expires": _iso(self._now_ts() + (self.lease_s if lease_s is None else int(lease_s)))}
        if assigned_pane:
            event["assigned_pane"] = assigned_pane
        state, _ = S.append(self.team, event)
        return dict(state.items[int(item_id)])

    def mark_completed(self, item_id: int, response: Optional[str] = None) -> Dict[str, Any]:
        """DELIVERED (push) or IN_FLIGHT (pull) -> COMPLETED, with the observed response.

        A-3/H-02: the caller supplies the evidence it observed (a state-change
        sequence advanced, a board answer). This method does not invent a
        completion; it records one (INV-06).
        """
        state, _ = S.append(self.team, {"op": S.OP_COMPLETE, "id": int(item_id),
                                        "response": response, "at": self._now_iso()})
        return dict(state.items[int(item_id)])

    def fail(self, item_id: int, error: str, retry: bool = True) -> Dict[str, Any]:
        """IN_FLIGHT/DELIVERED -> PENDING (retry) or DEAD_LETTER, keeping the error."""
        state, _ = S.append(self.team, {"op": S.OP_FAIL, "id": int(item_id),
                                        "error": str(error), "retry": bool(retry),
                                        "at": self._now_iso()})
        return dict(state.items[int(item_id)])

    def reassign(self, item_id: int, from_member: Optional[str], to_member: str) -> Dict[str, Any]:
        """Move a PENDING item to another member; its place in order is unchanged."""
        item = self.get(item_id)
        if item is None:
            raise _refuse("queue_item_unknown", "no queue item with id {}".format(item_id))
        if item.get("member") != from_member:
            raise _refuse("member_mismatch",
                          "item {} targets {!r}, not {!r}".format(item_id, item.get("member"), from_member))
        state, _ = S.append(self.team, {"op": S.OP_REASSIGN, "id": int(item_id),
                                        "to": to_member, "at": self._now_iso()})
        return dict(state.items[int(item_id)])

    def cancel(self, item_id: int, reason: str) -> Dict[str, Any]:
        """Cancel a non-terminal item into the dead-letter state with a reason."""
        state, _ = S.append(self.team, {"op": S.OP_CANCEL, "id": int(item_id),
                                        "reason": str(reason), "at": self._now_iso()})
        return dict(state.items[int(item_id)])

    def dead_letter(self, item_id: int, reason: str) -> Dict[str, Any]:
        """Move a stuck item to the dead-letter state (TTL/lease expiry)."""
        state, _ = S.append(self.team, {"op": S.OP_DEAD_LETTER, "id": int(item_id),
                                        "reason": str(reason), "at": self._now_iso()})
        return dict(state.items[int(item_id)])

    def extend_lease(self, item_id: int, additional_s: int) -> Dict[str, Any]:
        item = self.get(item_id)
        if item is None:
            raise _refuse("queue_item_unknown", "no queue item with id {}".format(item_id))
        current = _parse(item.get("lease_expires")) or self._now_ts()
        state, _ = S.append(self.team, {"op": S.OP_EXTEND_LEASE, "id": int(item_id),
                                        "lease_expires": _iso(current + int(additional_s)),
                                        "at": self._now_iso()})
        return dict(state.items[int(item_id)])

    def promote(self, item_id: int, priority: int) -> Dict[str, Any]:
        """Raise a PENDING item's current priority (an explicit operator promotion).

        ``original_priority`` never changes (C-ORD-05), so the status output still
        shows what the caller asked for. Promotion only moves a pending item: an
        in-flight one is already being worked and re-ordering it would rewrite
        INV-04's "no reordering" for a live delivery.
        """
        priority = int(priority)
        if not PRIORITY_MIN <= priority <= PRIORITY_MAX:
            raise _refuse("invalid_priority",
                          "priority must be {}..{}, got {}".format(PRIORITY_MIN, PRIORITY_MAX, priority))
        state, _ = S.append(self.team, {"op": S.OP_AGE, "id": int(item_id),
                                        "priority": priority, "at": self._now_iso()})
        return dict(state.items[int(item_id)])

    def retry(self, item_id: int) -> Dict[str, Any]:
        """Return a DEAD_LETTER item to PENDING for one more attempt (manual retry).

        The dead-letter state is terminal for *automatic* retries; this is the
        operator's explicit decision to give the item another go. ``attempts`` is
        reset so the automatic budget starts fresh, and the last error is kept.
        """
        item = self.get(item_id)
        if item is None:
            raise _refuse("queue_item_unknown", "no queue item with id {}".format(item_id))
        if item["status"] != S.STATUS_DEAD_LETTER:
            raise _refuse("queue_not_dead",
                          "item {} is {}, not dead_letter".format(item_id, item["status"]))
        state, _ = S.append(self.team, {"op": S.OP_REOPEN, "id": int(item_id),
                                        "at": self._now_iso()})
        return dict(state.items[int(item_id)])

    def pause(self) -> None:
        S.append(self.team, {"op": S.OP_PAUSE, "at": self._now_iso()})

    def resume(self) -> None:
        S.append(self.team, {"op": S.OP_RESUME, "at": self._now_iso()})

    # -- expiry sweeps ---------------------------------------------------

    def sweep_expired(self, state: Optional[S.QueueState] = None) -> List[Dict[str, Any]]:
        """Dead-letter TTL-expired pending items and lease-expired in-flight items.

        TTL: a pending item older than its ``ttl_s`` is dead-lettered (INV-05).
        Lease: an IN_FLIGHT or DELIVERED item whose ``lease_expires`` has passed
        is failed through ``fail()`` - symmetrically for both states, which is
        PRF F-01: a delivered-but-unacked item must requeue like an in-flight one.
        Returns the items that moved.
        """
        state = state if state is not None else self._state()
        now = self._now_ts()
        moved: List[Dict[str, Any]] = []
        for item in list(state.items.values()):
            if item["status"] == S.STATUS_PENDING:
                submitted = _parse(item.get("submitted_at"))
                if submitted is not None and now - submitted > int(item.get("ttl_s", self.ttl_s)):
                    moved.append(self.dead_letter(item["id"], REASON_TTL_EXPIRED))
            elif item["status"] in S.OUTSTANDING:
                lease = _parse(item.get("lease_expires"))
                if lease is not None and now > lease:
                    # F-01: DELIVERED expires exactly like IN_FLIGHT, via fail().
                    moved.append(self.fail(item["id"], REASON_LEASE_EXPIRED,
                                           retry=item.get("attempts", 0) < item.get("max_retries", self.max_retries)))
        return moved

    def stale_outstanding(self, grace_s: int = 0) -> List[Dict[str, Any]]:
        """In-flight/delivered items whose lease has passed (for QueueHealth)."""
        now = self._now_ts()
        out = []
        for item in self._state().items.values():
            if item["status"] not in S.OUTSTANDING:
                continue
            lease = _parse(item.get("lease_expires"))
            if lease is not None and now > lease + grace_s:
                out.append(dict(item))
        return out

    # -- archive ---------------------------------------------------------

    def archive(self, older_than_days: int = 30) -> int:
        """Move COMPLETED items older than ``older_than_days`` to ARCHIVED; returns the count."""
        cutoff = self._now_ts() - int(older_than_days) * 86400
        count = 0
        for item in list(self._state().items.values()):
            if item["status"] != S.STATUS_COMPLETED:
                continue
            completed = _parse(item.get("completed_at"))
            if completed is not None and completed < cutoff:
                S.append(self.team, {"op": S.OP_ARCHIVE, "id": item["id"], "at": self._now_iso()})
                count += 1
        return count

    # -- reads -----------------------------------------------------------

    def list(self, status: Optional[str] = None, member: Optional[str] = None,
             session: Optional[str] = None, batch_id: Optional[str] = None,
             include_archived: bool = False, limit: int = 100) -> List[Dict[str, Any]]:
        """Items matching the filters, in dispatch order; ARCHIVED excluded unless asked."""
        sess = session or self.session
        if status is not None and status not in S.STATUSES:
            raise _refuse("invalid_status", "unknown status {!r}".format(status))
        items = []
        for item in self._state().items.values():
            if item.get("session") != sess:
                continue
            if status is not None and item["status"] != status:
                continue
            if status is None and not include_archived and item["status"] == S.STATUS_ARCHIVED:
                continue
            if member is not None and item.get("member") != member:
                continue
            if batch_id is not None and item.get("batch_id") != batch_id:
                continue
            items.append(item)
        items.sort(key=self._order_key)
        return [dict(i) for i in items[: max(0, int(limit))]]

    def status(self, member: Optional[str] = None) -> Dict[str, Any]:
        """Aggregate counts and ages for ``queue status`` / the supervisor gate.

        ``by_priority`` is over outstanding (pending/in-flight/delivered) items;
        ``by_original_priority`` counts every item, so aging is visible against
        what each caller actually asked for (INV-11). ``depth`` is the pending
        count - the metric the supervisor gate compares to ``high_water_mark``
        (InterfaceSpec §3, QueueHealth).
        """
        state = self._state()
        now = self._now_ts()
        sess = self.session
        items = [i for i in state.items.values() if i.get("session") == sess]
        if member is not None:
            items = [i for i in items if i.get("member") == member]

        counts = {s: 0 for s in S.STATUSES}
        by_priority: Dict[int, int] = {}
        by_original: Dict[int, int] = {}
        completed_24h = 0
        oldest_pending_age = 0.0
        stale_in_flight = 0
        stale_delivered = 0
        ack_latencies: List[float] = []
        for item in items:
            counts[item["status"]] = counts.get(item["status"], 0) + 1
            by_original[item.get("original_priority", DEFAULT_PRIORITY)] = \
                by_original.get(item.get("original_priority", DEFAULT_PRIORITY), 0) + 1
            if item["status"] in (S.STATUS_PENDING, S.STATUS_IN_FLIGHT, S.STATUS_DELIVERED):
                by_priority[item.get("priority", DEFAULT_PRIORITY)] = \
                    by_priority.get(item.get("priority", DEFAULT_PRIORITY), 0) + 1
            if item["status"] == S.STATUS_PENDING:
                submitted = _parse(item.get("submitted_at"))
                if submitted is not None:
                    oldest_pending_age = max(oldest_pending_age, now - submitted)
            if item["status"] in S.OUTSTANDING:
                lease = _parse(item.get("lease_expires"))
                if lease is not None and now > lease:
                    # PRF F-01: a delivered-but-unacked item is as stale as an
                    # in-flight one, and reported separately so an operator can
                    # tell "never typed" from "typed, never acked".
                    if item["status"] == S.STATUS_DELIVERED:
                        stale_delivered += 1
                    else:
                        stale_in_flight += 1
            if item["status"] == S.STATUS_COMPLETED:
                completed = _parse(item.get("completed_at"))
                if completed is not None and now - completed <= 86400:
                    completed_24h += 1
                delivered = _parse(item.get("delivered_at"))
                if completed is not None and delivered is not None and completed >= delivered:
                    ack_latencies.append(completed - delivered)

        ack_latencies.sort()
        median = ack_latencies[len(ack_latencies) // 2] if ack_latencies else 0.0
        return {
            "team": self.team_name,
            "session": sess,
            "counts": counts,
            "depth": counts.get(S.STATUS_PENDING, 0),
            "pending": counts.get(S.STATUS_PENDING, 0),
            "in_flight": counts.get(S.STATUS_IN_FLIGHT, 0),
            "delivered": counts.get(S.STATUS_DELIVERED, 0),
            "completed_24h": completed_24h,
            "dead_letter": counts.get(S.STATUS_DEAD_LETTER, 0),
            "archived": counts.get(S.STATUS_ARCHIVED, 0),
            "oldest_pending_age_s": int(oldest_pending_age),
            "stale_in_flight": stale_in_flight,
            "stale_delivered": stale_delivered,
            "median_delivery_to_ack_s": round(median, 3),
            "by_priority": {str(k): by_priority[k] for k in sorted(by_priority)},
            "by_original_priority": {str(k): by_original[k] for k in sorted(by_original)},
            "paused": state.paused,
        }


def new_batch_id() -> str:
    """A short opaque batch id (metadata only; never an idempotency key)."""
    return "b-" + secrets.token_hex(6)


__all__ = [
    "PromptQueue", "new_batch_id",
    "DEFAULT_LEASE_S", "DEFAULT_TTL_S", "DEFAULT_MAX_RETRIES", "DEFAULT_PRIORITY",
    "PRIORITY_MIN", "PRIORITY_MAX", "KIND_PROMPT", "KIND_INSTRUCTION", "KIND_QUESTION", "KINDS",
]
