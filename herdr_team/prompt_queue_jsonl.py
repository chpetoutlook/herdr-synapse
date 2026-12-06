"""Prompt queue storage: an append-only event log, replayed into an in-memory index.

One store, one durability path (amendment A-1). It mirrors ``herdr_team.work``
exactly: ``teams/<team>/prompt_queue.jsonl`` is a write-ahead log of one JSON
event per line, written under ``team.lock`` and fsynced; the current state is
derived by replaying it. Nothing in the log is ever rewritten, so the whole
history of an item - submitted, delivered, retried, dead-lettered - is the file.

Beside the log sits ``prompt_queue_state.json``, an atomically-renamed snapshot
of the derived index. It is a convenience for read-only observers (the
supervisor gate, ``queue status`` from a separate process) and a fast open
path: on load the snapshot is trusted only when its recorded sequence number
still equals the number of well-formed log lines. A snapshot that is missing,
corrupt, or behind the log is discarded and the state is replayed from the log.
The log is always the truth; the snapshot never is.

Design contracts this file implements: ``design/InterfaceSpec.md`` §4.2
(PromptQueueJsonlStore) and ``design/ConstraintDoc.md`` §1, §6 (C-STOR-*,
C-MLT-*). The queue semantics built on top - selection, delivery, ack - live in
``prompt_queue``; this module only stores and replays events.

Event vocabulary (each ``op`` is one transition; ``seq`` is its 1-based line):

    enqueue       create an item (id allocated here when absent)
    claim         PENDING -> IN_FLIGHT (selection bumps attempts, sets the lease)
    deliver       IN_FLIGHT -> DELIVERED with evidence
    complete      -> COMPLETED with the observed response
    fail          -> PENDING (retry) or DEAD_LETTER
    reassign      move an item to another member
    cancel        -> DEAD_LETTER with the reason
    dead_letter   TTL/lease expiry with the reason (no owner action)
    pause/resume  team-level drain switch
    archive       COMPLETED -> ARCHIVED
    age           current priority raised (original never changes)
    extend_lease  push lease_expires forward
    reopen        DEAD_LETTER -> PENDING at an operator's explicit request
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from herdr_team import store
from herdr_team.errors import EXIT_REFUSED, HerdrTeamError
from herdr_team.paths import TeamPaths

QUEUE_VERSION = 1

#: Item statuses. ``ARCHIVED`` is terminal and excluded from default queries.
STATUS_PENDING = "pending"
STATUS_IN_FLIGHT = "in_flight"
STATUS_DELIVERED = "delivered"
STATUS_COMPLETED = "completed"
STATUS_DEAD_LETTER = "dead_letter"
STATUS_ARCHIVED = "archived"
STATUSES = (
    STATUS_PENDING, STATUS_IN_FLIGHT, STATUS_DELIVERED,
    STATUS_COMPLETED, STATUS_DEAD_LETTER, STATUS_ARCHIVED,
)
#: Nothing more happens to these.
TERMINAL = (STATUS_COMPLETED, STATUS_DEAD_LETTER, STATUS_ARCHIVED)
#: Where a delivery may still be outstanding.
OUTSTANDING = (STATUS_IN_FLIGHT, STATUS_DELIVERED)

OP_ENQUEUE = "enqueue"
OP_CLAIM = "claim"
OP_DELIVER = "deliver"
OP_COMPLETE = "complete"
OP_FAIL = "fail"
OP_REASSIGN = "reassign"
OP_CANCEL = "cancel"
OP_DEAD_LETTER = "dead_letter"
OP_PAUSE = "pause"
OP_RESUME = "resume"
OP_ARCHIVE = "archive"
OP_AGE = "age"
OP_EXTEND_LEASE = "extend_lease"
OP_REOPEN = "reopen"
OPS = (
    OP_ENQUEUE, OP_CLAIM, OP_DELIVER, OP_COMPLETE, OP_FAIL, OP_REASSIGN, OP_CANCEL,
    OP_DEAD_LETTER, OP_PAUSE, OP_RESUME, OP_ARCHIVE, OP_AGE, OP_EXTEND_LEASE, OP_REOPEN,
)

DEFAULT_SESSION = "default"


def wal_path(team: TeamPaths) -> Path:
    """The append-only event log."""
    return team.root / "prompt_queue.jsonl"


def state_path(team: TeamPaths) -> Path:
    """The atomically-renamed index snapshot."""
    return team.root / "prompt_queue_state.json"


@dataclass
class QueueState:
    """The derived queue: items by id, the team pause flag, the next id."""

    items: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    paused: bool = False
    next_id: int = 1

    def counts(self) -> Dict[str, int]:
        out = {status: 0 for status in STATUSES}
        for item in self.items.values():
            out[item["status"]] = out.get(item["status"], 0) + 1
        return out


# --------------------------------------------------------------------------
# applying one event


def _apply(state: QueueState, event: Dict[str, Any]) -> None:
    """Fold one event into ``state``. An event that names no live item is ignored.

    The replay must be total: a log written by a newer version, or a torn line,
    must never make an older reader crash. Unknown ``op`` values never reach
    here (``read_events`` filters them); an op whose target has vanished is
    skipped rather than raising.
    """
    op = event.get("op")
    if op == OP_ENQUEUE:
        item_id = int(event["id"])
        state.items[item_id] = {
            "id": item_id,
            "team": event.get("team"),
            "member": event.get("member"),
            "session": event.get("session") or DEFAULT_SESSION,
            "priority": int(event.get("priority", 5)),
            "original_priority": int(event.get("original_priority", event.get("priority", 5))),
            "status": STATUS_PENDING,
            "kind": event.get("kind") or "prompt",
            "interrupt": bool(event.get("interrupt", False)),
            "requires_ack": bool(event.get("requires_ack", True)),
            "ttl_s": int(event.get("ttl_s", 86400)),
            "prompt": event.get("prompt") or "",
            "metadata": dict(event.get("metadata") or {}),
            "response": None,
            "delivery_evidence": None,
            "attempts": int(event.get("attempts", 0)),
            "max_retries": int(event.get("max_retries", 3)),
            "last_error": None,
            "assigned_pane": None,
            "worker_id": None,
            "origin": event.get("origin"),
            "submitted_at": event.get("at"),
            "started_at": None,
            "delivered_at": None,
            "lease_expires": None,
            "completed_at": None,
            "archived_at": None,
            "correlation_id": event.get("correlation_id"),
            "batch_id": event.get("batch_id"),
        }
        state.next_id = max(state.next_id, item_id + 1)
        return
    if op == OP_PAUSE:
        state.paused = True
        return
    if op == OP_RESUME:
        state.paused = False
        return

    item = state.items.get(int(event.get("id", 0)))
    if item is None:
        return

    if op == OP_CLAIM:
        item["status"] = STATUS_IN_FLIGHT
        item["started_at"] = event.get("at")
        item["attempts"] = int(item.get("attempts", 0)) + 1
        if event.get("member"):
            item["member"] = event["member"]
        if event.get("assigned_pane"):
            item["assigned_pane"] = event["assigned_pane"]
        if event.get("lease_expires"):
            item["lease_expires"] = event["lease_expires"]
        if event.get("worker_id"):
            item["worker_id"] = event["worker_id"]
    elif op == OP_DELIVER:
        item["status"] = STATUS_DELIVERED
        item["delivered_at"] = event.get("at")
        item["delivery_evidence"] = event.get("evidence")
        if event.get("lease_expires"):
            item["lease_expires"] = event["lease_expires"]
        if event.get("assigned_pane"):
            item["assigned_pane"] = event["assigned_pane"]
    elif op == OP_COMPLETE:
        item["status"] = STATUS_COMPLETED
        item["completed_at"] = event.get("at")
        item["response"] = event.get("response")
        item["lease_expires"] = None
    elif op == OP_FAIL:
        item["last_error"] = event.get("error")
        if event.get("retry") and item["attempts"] < item["max_retries"]:
            item["status"] = STATUS_PENDING
            item["assigned_pane"] = None
            item["lease_expires"] = None
        else:
            item["status"] = STATUS_DEAD_LETTER
    elif op == OP_CANCEL:
        item["status"] = STATUS_DEAD_LETTER
        item["last_error"] = event.get("reason")
        item["lease_expires"] = None
    elif op == OP_DEAD_LETTER:
        item["status"] = STATUS_DEAD_LETTER
        item["last_error"] = event.get("reason")
        item["lease_expires"] = None
    elif op == OP_REASSIGN:
        item["member"] = event.get("to")
        item["assigned_pane"] = None
        item["lease_expires"] = None
    elif op == OP_ARCHIVE:
        item["status"] = STATUS_ARCHIVED
        item["archived_at"] = event.get("at")
    elif op == OP_AGE:
        item["priority"] = int(event.get("priority", item["priority"]))
    elif op == OP_EXTEND_LEASE:
        item["lease_expires"] = event.get("lease_expires")
    elif op == OP_REOPEN:
        # An operator's explicit second chance after the automatic retry budget
        # ran out. The attempt budget starts over; the last error stays visible.
        item["status"] = STATUS_PENDING
        item["attempts"] = 0
        item["assigned_pane"] = None
        item["lease_expires"] = None
        item["started_at"] = None
    # An op this reader does not know is a no-op on the item, never a crash.


# --------------------------------------------------------------------------
# reading the log


def read_events(team: TeamPaths) -> List[Dict[str, Any]]:
    """Every well-formed event line, in order. A torn or foreign line is skipped."""
    raw = store.read_bytes(wal_path(team))
    if not raw:
        return []
    out: List[Dict[str, Any]] = []
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("op") in OPS:
            out.append(event)
    return out


def replay(team: TeamPaths) -> QueueState:
    """Rebuild the state from the write-ahead log. This is the authoritative read."""
    state = QueueState()
    for event in read_events(team):
        _apply(state, event)
    return state


def _snapshot_is_current(team: TeamPaths, snapshot: Any, lines: int) -> bool:
    if not isinstance(snapshot, dict):
        return False
    if snapshot.get("v") != QUEUE_VERSION:
        return False
    if int(snapshot.get("seq", -1)) != lines:
        return False
    return isinstance(snapshot.get("items"), dict)


def load(team: TeamPaths) -> QueueState:
    """The derived state: from the snapshot when it is exactly current, else by replay.

    ``items`` in a snapshot are JSON, so their integer ids come back as strings;
    they are re-keyed here.
    """
    events = read_events(team)
    snapshot = store.read_json(state_path(team), default=None)
    if _snapshot_is_current(team, snapshot, len(events)):
        items: Dict[int, Dict[str, Any]] = {}
        for key, value in snapshot["items"].items():
            if isinstance(value, dict):
                items[int(key)] = value
        state = QueueState(items=items, paused=bool(snapshot.get("paused", False)),
                          next_id=int(snapshot.get("next_id", 1)))
        return state
    return replay(team)


# --------------------------------------------------------------------------
# writing the log


def _snapshot(team: TeamPaths, state: QueueState, seq: int) -> None:
    """Write the index snapshot atomically. Observers only; the log is the truth."""
    payload = {
        "v": QUEUE_VERSION,
        "seq": seq,
        "paused": state.paused,
        "next_id": state.next_id,
        "items": {str(k): v for k, v in state.items.items()},
    }
    store.write_json(state_path(team), payload)


def append(team: TeamPaths, event: Dict[str, Any],
           lock_timeout: float = store.TEAM_LOCK_TIMEOUT_S,
           dedupe: Optional[Callable[[QueueState], Optional[Dict[str, Any]]]] = None
           ) -> Tuple[QueueState, Dict[str, Any]]:
    """Validate ``event`` against the current state, append it, refresh the snapshot.

    ``event["op"]`` must be one this module knows. ``event["id"]`` may be absent
    for an ``enqueue``: the next id is allocated inside the lock. Returns
    ``(state_after, stored_event)``.

    ``dedupe`` is an optional predicate evaluated *inside* the lock: if it
    returns an existing item, that item is returned unchanged and nothing is
    appended. This is what makes ``enqueue`` idempotent on
    ``(session, correlation_id)`` (INV-10) even when two callers race - the
    check and the append are one critical section, so the log can never hold
    two live items for one key.
    """
    op = event.get("op")
    if op not in OPS:
        raise HerdrTeamError("queue_op_unknown", "unknown queue op {!r}".format(op), EXIT_REFUSED)
    with store.team_lock(team, lock_timeout):
        state = load(team)
        if dedupe is not None:
            existing = dedupe(state)
            if existing is not None:
                return state, existing
        stored = dict(event)
        if op == OP_ENQUEUE and not stored.get("id"):
            stored["id"] = state.next_id
        stored["v"] = QUEUE_VERSION
        stored.setdefault("at", store.now_iso())
        _check(stored, state)
        line = json.dumps(stored, ensure_ascii=False, sort_keys=False, separators=(",", ":")).encode("utf-8")
        store.append_line(wal_path(team), line)
        state = replay(team)
        _snapshot(team, state, len(read_events(team)))
    return state, stored


def _check(event: Dict[str, Any], state: QueueState) -> None:
    """The transitions the store will not let the log record, in one place.

    These are the structural rules every caller obeys; the semantic rules
    (authority, ordering, echo) live in ``prompt_queue``. Refusing here means a
    hand-written log line cannot put the queue into an impossible state.
    """
    op = event.get("op")
    if op in (OP_PAUSE, OP_RESUME):
        return
    if op == OP_ENQUEUE:
        item_id = int(event["id"])
        if item_id in state.items:
            raise HerdrTeamError("queue_id_taken", "item {} already exists".format(item_id), EXIT_REFUSED)
        priority = int(event.get("priority", 5))
        if not 0 <= priority <= 9:
            raise HerdrTeamError("invalid_priority", "priority must be 0..9, got {}".format(priority), EXIT_REFUSED)
        if int(event.get("ttl_s", 86400)) <= 0:
            raise HerdrTeamError("invalid_ttl", "ttl_s must be positive", EXIT_REFUSED)
        return

    item = state.items.get(int(event.get("id", 0)))
    if item is None:
        raise HerdrTeamError("queue_item_unknown", "no queue item with id {}".format(event.get("id")), EXIT_REFUSED)

    def status_in(*allowed: str) -> None:
        if item["status"] not in allowed:
            raise HerdrTeamError(
                "queue_bad_transition",
                "{} from status {}".format(op, item["status"]),
                EXIT_REFUSED,
                {"id": item["id"], "status": item["status"], "expected": list(allowed)},
            )

    if op == OP_CLAIM:
        status_in(STATUS_PENDING)
    elif op == OP_DELIVER:
        status_in(STATUS_IN_FLIGHT)
    elif op == OP_COMPLETE:
        status_in(STATUS_DELIVERED, STATUS_IN_FLIGHT)
    elif op == OP_FAIL:
        status_in(STATUS_IN_FLIGHT, STATUS_DELIVERED)
    elif op == OP_CANCEL:
        status_in(STATUS_PENDING, STATUS_IN_FLIGHT, STATUS_DELIVERED)
    elif op == OP_DEAD_LETTER:
        status_in(STATUS_PENDING, STATUS_IN_FLIGHT, STATUS_DELIVERED)
    elif op == OP_REASSIGN:
        status_in(STATUS_PENDING)
    elif op == OP_ARCHIVE:
        status_in(STATUS_COMPLETED)
    elif op == OP_AGE:
        status_in(STATUS_PENDING)
    elif op == OP_EXTEND_LEASE:
        status_in(STATUS_IN_FLIGHT, STATUS_DELIVERED)
    elif op == OP_REOPEN:
        status_in(STATUS_DEAD_LETTER)


def open_store(team: TeamPaths) -> QueueState:
    """Convenience: ensure the team dirs exist, then load. Used by the core on open."""
    return load(team)


__all__ = [
    "QUEUE_VERSION", "QueueState",
    "STATUS_PENDING", "STATUS_IN_FLIGHT", "STATUS_DELIVERED", "STATUS_COMPLETED",
    "STATUS_DEAD_LETTER", "STATUS_ARCHIVED", "STATUSES", "TERMINAL", "OUTSTANDING",
    "OPS", "DEFAULT_SESSION",
    "OP_ENQUEUE", "OP_CLAIM", "OP_DELIVER", "OP_COMPLETE", "OP_FAIL", "OP_REASSIGN",
    "OP_CANCEL", "OP_DEAD_LETTER", "OP_PAUSE", "OP_RESUME", "OP_ARCHIVE", "OP_AGE",
    "OP_EXTEND_LEASE", "OP_REOPEN",
    "wal_path", "state_path", "read_events", "replay", "load", "append", "open_store",
]
