"""W-72 — the pending-event sidecar that closes the bead/cache window.

The window
----------
CC-01 says the bead is authoritative and is written first. Nothing in that rule
says the *derived* cache append which follows it must succeed. ``_native_append``
does this in two separate calls with no shared lock::

    WS.native_write(team, event, ...)   # 1. BEAD (authoritative)
    return W.append(team, event)        # 2. CACHE (derived)

Between those two calls a racing writer can move the item, ``W.append`` re-reads
under ``team.lock``, refuses, and the bead keeps a claim the cache never records.
A crash in the same interval leaves exactly the same shape. That is W-61's
defect: ``work verify`` reports ``beads_status`` vs ``json_status``, severity
high, and nothing repairs it.

Why not the other three repairs
-------------------------------
The design ruling rejects cache-first (inverts CC-01), compensating rollback
(cannot be made atomic, so a silent half-write becomes the *expected* outcome of
a crash), and a lock held across the bead write (the bead write shells out to
``bd``, so a stall would freeze the board behind a 15-second timeout).

What this module does
---------------------
The ruling's narrow lock addition. Ordering only matters at the cache boundary,
so the guarantee is recorded there rather than by holding the lock across the
subprocess:

1. Before the bead is written, the event is recorded as *pending*.
2. After ``native_write`` returns, the record is marked *committed*.
3. After ``W.append`` succeeds, the record is deleted.
4. Any read that finds a record first *resolves* it against the bead, then
   applies it to the cache if the bead carries it.

Why a record must be resolved, not trusted
------------------------------------------
``native_write`` is not one instruction: it runs several ``bd`` mutations and
writes the lifecycle comment **last**, so the process can die part-way through
with the bead already moved. A ``pending`` record therefore does **not** mean
"the bead never moved" -- that assumption would silently discard a real bead
mutation, which is the very divergence this module exists to catch.

So a record is never classified from its own state. It is resolved from the
bead: the lifecycle comment (``_native_comment``) carries the event's own
``at`` stamp and is written last, so its presence proves the bead accepted the
event. :func:`resolve` reads the bead and returns one of:

* ``applied``   -- the bead carries it and the cache did not; now reconciled.
* ``settled``   -- both sides already agree; the record is dropped.
* ``discarded`` -- the bead provably never took it; the record is dropped.
* ``unresolved``-- the bead could not be read. Kept, never guessed at.

Fail closed
-----------
The ruling is explicit: if reconciling would need to *choose* between two bead
states, raise rather than pick. :func:`apply_pending` only ever replays an event
the bead already carries, and re-validates it against the cache first; a refusal
raises so a human sees it instead of a silently invented status. An unreadable
bead is never treated as "nothing to do".
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from herdr_team import store

#: States a pending record can move through. These describe *our* bookkeeping
#: only; what the bead actually holds is always read back from the bead.
STATE_PENDING = "pending"
STATE_COMMITTED = "committed"

#: ``<team>/work.pending.jsonl`` -- beside ``work.jsonl``, never inside it, so a
#: torn sidecar can never corrupt the event stream.
PENDING_FILENAME = "work.pending.jsonl"

#: Attempts before reconcile gives up rather than looping. Each pass applies at
#: least one record or returns, so this is a corruption guard, not scheduling.
MAX_PASSES = 10


def pending_path(team) -> Path:
    """The sidecar path, beside ``work.jsonl`` in the team directory."""
    return Path(team.root) / PENDING_FILENAME


def _read_records(path: Path) -> List[Dict[str, Any]]:
    """Every well-formed record. A torn line is skipped, never fatal.

    A crash while appending can leave a half-written line. Dropping it is safe
    because the bead remains the authority: a record is only ever the *hint*
    that makes reconcile exact, and an item whose hint is lost is still visible
    to ``work verify``, which compares the two sides directly.
    """
    if not path.exists():
        return []
    out: List[Dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and isinstance(record.get("event"), dict):
            out.append(record)
    return out


def _write_records(path: Path, records: List[Dict[str, Any]]) -> None:
    """Rewrite the sidecar atomically, or unlink it when empty.

    Small by construction: it holds only in-flight writes, which is almost
    always zero or one. Whole-file rewrite keeps the format trivially readable
    and avoids an append-only log that would need its own compaction.
    """
    if not records:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    data = "".join(json.dumps(r, ensure_ascii=False, sort_keys=False) + "\n"
                   for r in records).encode("utf-8")
    store.atomic_write(path, data)


def record_pending(team, event: Dict[str, Any], actor: Optional[str] = None) -> Optional[str]:
    """Record ``event`` as pending BEFORE the bead is written. Returns its token.

    The lock is taken and released immediately -- never held across the ``bd``
    subprocess, which is the whole point of the ruling's narrowed form. Returns
    ``None`` if the sidecar cannot be written, so a read-only or full disk
    degrades to the pre-W-72 behaviour instead of blocking every write.
    """
    token = "{}-{}".format(event.get("at") or store.now_iso(), os.getpid())
    record = {
        "token": token,
        "state": STATE_PENDING,
        "actor": actor,
        "recorded_at": store.now_iso(),
        "event": dict(event),
    }
    path = pending_path(team)
    try:
        with store.team_lock(team):
            records = _read_records(path)
            records.append(record)
            _write_records(path, records)
    except Exception:  # noqa: BLE001 - the window is a risk, not a reason to refuse work
        return None
    return token


def mark_committed(team, token: Optional[str]) -> None:
    """Mark the record committed: ``native_write`` returned, so the bead took it.

    Deliberately does not raise. The bead is authoritative and already moved; a
    failure to update our own hint must never turn a successful write into an
    error. The record stays ``pending`` and :func:`resolve` still reads the bead
    to decide, so nothing is lost.
    """
    if not token:
        return
    path = pending_path(team)
    try:
        with store.team_lock(team):
            records = _read_records(path)
            for record in records:
                if record.get("token") == token:
                    record["state"] = STATE_COMMITTED
                    record["committed_at"] = store.now_iso()
                    break
            _write_records(path, records)
    except Exception:  # noqa: BLE001 - see docstring
        return


def discard_pending(team, token: Optional[str]) -> None:
    """Drop the record: both sides now agree, or the bead provably never moved."""
    if not token:
        return
    path = pending_path(team)
    try:
        with store.team_lock(team):
            records = [r for r in _read_records(path) if r.get("token") != token]
            _write_records(path, records)
    except Exception:  # noqa: BLE001 - a stale record is re-resolved, not trusted
        return


# --------------------------------------------------------------------------
# resolving a record against the bead


def _bead_carries(team, event: Dict[str, Any]) -> Optional[bool]:
    """Does the bead already carry this event?

    ``True``  -- the lifecycle comment for this event is on the bead.
    ``False`` -- the bead was read successfully and does not carry it.
    ``None``  -- the bead could not be read; the caller must not guess.

    The lifecycle comment is written *last* by ``native_write`` (CC-01), so its
    presence is proof the whole bead mutation completed. It is matched on the
    event's own ``at`` stamp, which ``_native_append`` pins before the write so
    the comment and the cache event carry the identical value.
    """
    from herdr_team import work_store as WS

    wid = str(event.get("id") or "")
    at = str(event.get("at") or "")
    if not wid:
        return None
    try:
        bead_id = WS._native_bead_id(team, wid)
        if not bead_id:
            # A create that never reached the bead is genuinely absent; but an
            # unreadable DB is not the same as an empty one. `_native_bead_id`
            # cannot distinguish them, so leave it unresolved unless the event
            # is a create (where a missing bead is the honest answer).
            return False if event.get("op") == "create" else None
        rc, out, _err = WS._run_bd(["comments", bead_id, "--json"], db_path=WS.get_db_path(team))
        if rc != 0:
            return None
        try:
            rows = json.loads(out) if out else []
        except ValueError:
            return None
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            text = str(row.get("text") or "")
            first = text.splitlines()[0] if text.splitlines() else ""
            if at and ((" at={}".format(at)) in text or (" at={} ".format(at)) in text):
                return True
            # The comment renders `at` from the event; an event with no stamp
            # falls back to matching the op token so a missing stamp cannot make
            # a completed write look absent.
            if not at and _comment_matches_op(first, str(event.get("op") or "")):
                return True
        return False
    except Exception:  # noqa: BLE001 - unreadable bead is unresolved, never False
        return None


_OP_TOKENS = {
    "claim": "CLAIM:",
    "assign": "ASSIGN:",
    "settle": "ATTEMPT #",
    "review": "REVIEW ",
    "rule": "RULING:",
    "reopen": "REOPENED:",
    "close": "CLOSED:",
    "cancel": "CANCELLED:",
    "block": "BLOCKED:",
    "unblock": "UNBLOCKED:",
    "update": "UPDATE:",
    "brief_panel": "UPDATE:",
}


def _comment_matches_op(first_line: str, op: str) -> bool:
    token = _OP_TOKENS.get(op)
    return bool(token) and first_line.startswith(token)


def _cache_has(team, event: Dict[str, Any]) -> bool:
    """Is this exact event already in the cache event stream?

    Matched on the identity fields the writer pins: op, id and ``at``. A
    replay is therefore detectable, which is what makes reconcile idempotent.
    """
    from herdr_team import work as W

    ident = (str(event.get("op") or ""), str(event.get("id") or ""), str(event.get("at") or ""))
    for stored in W.read_events(team):
        if (str(stored.get("op") or ""), str(stored.get("id") or ""),
                str(stored.get("at") or "")) == ident:
            return True
    return False


def _superseded(team, event: Dict[str, Any]) -> bool:
    """Has the cache already replayed something LATER for this same item?

    A record can outlive its own usefulness: the write it describes landed in
    the cache, but a later event has since moved the item on (W-74: a `review`
    at 18:01, superseded by a `rule` at 18:02). ``_cache_has`` matches on the
    exact triple, so it reports "missing" for an event the cache has in fact
    moved past, and replaying it would apply history out of order.

    Detection is deliberately conservative: the event only counts as superseded
    when the cache provably holds a LATER event for the same id, compared on the
    same ``at`` stamps the writer pins. Anything else is not supersession and the
    caller must treat it as a conflict -- guessing here would discard real work.
    """
    from herdr_team import work as W

    wid = str(event.get("id") or "")
    at = str(event.get("at") or "")
    if not wid or not at:
        return False
    for stored in W.read_events(team):
        if str(stored.get("id") or "") != wid:
            continue
        # A create is the item's first event and cannot supersede a later
        # mutation. Counting it would make every backdated record look stale.
        if str(stored.get("op") or "") == W.OP_CREATE:
            continue
        stored_at = str(stored.get("at") or "")
        # ISO-8601 with a fixed width sorts chronologically as text; the writer
        # always emits this shape (store.now_iso).
        if stored_at and stored_at > at:
            return True
    return False


def resolve(team, records: Optional[List[Dict[str, Any]]] = None) -> Dict[str, List[Dict[str, Any]]]:
    """Resolve every pending record against the bead, applying what is missing.

    Returns ``{"applied": [...], "settled": [...], "discarded": [...],
    "unresolved": [...]}`` so a caller -- and a test -- can say exactly what the
    read repaired rather than merely that it succeeded.
    """
    from herdr_team import work as W

    outcome: Dict[str, List[Dict[str, Any]]] = {
        "applied": [], "settled": [], "discarded": [], "unresolved": [],
        "superseded": [], "conflicts": [],
    }
    for record in (records if records is not None else _read_records(pending_path(team))):
        event = record.get("event") or {}
        token = record.get("token")

        if _cache_has(team, event):
            # The cache landed; this record is finished regardless of the bead.
            outcome["settled"].append(record)
            discard_pending(team, token)
            continue

        carried = _bead_carries(team, event)
        if carried is None:
            # Cannot tell whether the bead moved. Keep the record and say so:
            # guessing here is exactly the silent half-write the ruling forbids.
            outcome["unresolved"].append(record)
            continue
        if not carried:
            # The bead provably never took this event. Nothing diverged.
            outcome["discarded"].append(record)
            discard_pending(team, token)
            continue

        # The bead carries it and the cache does not: replay the bead's truth.
        try:
            W.append(team, event)
        except Exception as exc:  # noqa: BLE001 - classified below
            # A record that can no longer be applied must NOT abort the pass.
            # One stale record used to raise here and take every later record
            # with it, so a single poisoned hint disabled the whole self-heal --
            # observed live 2026-12-08: a superseded W-74 review blocked the
            # reconcile of the W-56 claim sitting behind it, and `work verify`
            # kept reporting a divergence nothing could repair.
            if _superseded(team, event):
                # The cache has already replayed a LATER event for this item, so
                # applying this one now would replay history out of order -- the
                # W-73 defect. The bead still holds the truth and a rebuild
                # reproduces it chronologically, so nothing is lost by dropping
                # the hint; the projection already moved past it.
                outcome["superseded"].append(record)
                discard_pending(team, token)
                continue
            # Genuinely unexpected: keep the record so the conflict stays
            # visible, and report it instead of choosing between the two states.
            outcome["conflicts"].append(dict(record, error=str(exc)))
            continue
        outcome["applied"].append(record)
        discard_pending(team, token)
    return outcome


def reconcile(team) -> Dict[str, List[Dict[str, Any]]]:
    """Resolve with a bounded retry, for a caller that only wants the self-heal."""
    outcome: Dict[str, List[Dict[str, Any]]] = {
        "applied": [], "settled": [], "discarded": [], "unresolved": [],
        "superseded": [], "conflicts": [],
    }
    for _ in range(MAX_PASSES):
        pass_outcome = resolve(team)
        for key, records in pass_outcome.items():
            outcome[key].extend(records)
        if not pass_outcome["applied"]:
            break
    return outcome
