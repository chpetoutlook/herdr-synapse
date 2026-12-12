"""A member's own scratchpad: the sequence of steps it is in the middle of.

Not work items. A todo is private to one member, is never assigned, reviewed,
verified or nudged, and expires on its own -- the moment it outlives the work it
served it is exactly the second ledger the work tracker exists to prevent. It
exists so an agent that loses its context (compaction, restart) can still see
the sequence it was in the middle of, and so the operator can read what a seat
thinks it is doing.

Storage: ``<team>/todos/<member>.json``, one small document per member, pruned
on every write: closed entries are kept a day, and the list is capped. Entries
the member wants out of the way but not gone go to
``<team>/todos/<member>.archive.json`` instead -- archived, not discarded.
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from herdr_team import store
from herdr_team.paths import TeamPaths

OPEN = ("todo", "doing")
CLOSED = ("done", "dropped")
KEEP_CLOSED_S = 24 * 3600
MAX_ENTRIES = 50
MAX_TEXT = 300
# The archive is a reservoir, not a pad: an order of magnitude larger, and never
# touched by the ordinary write path. Bounded so an unbounded append cannot grow
# a state file forever.
MAX_ARCHIVED = 500


def path(team: TeamPaths, member: str):
    return team.root / "todos" / (member + ".json")


def _entries(team: TeamPaths, member: str) -> List[Dict[str, Any]]:
    doc = store.read_json(path(team, member), default=None)
    entries = doc.get("entries") if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        return []
    return [e for e in entries if isinstance(e, dict) and isinstance(e.get("id"), int)]


def _ordered(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The pad in display order: by ``pos``, oldest first on a tie.

    Entries written before ``pos`` existed get one in the order they already
    sit, so an old file keeps the sequence it had and gains nothing else.
    """
    cursor = max([int(e["pos"]) for e in entries if isinstance(e.get("pos"), int)] or [-1]) + 1
    for entry in entries:
        if not isinstance(entry.get("pos"), int):
            entry["pos"] = cursor
            cursor += 1
    entries.sort(key=lambda e: (int(e.get("pos") or 0), int(e.get("id") or 0)))
    return entries


def _renumber(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Pack ``pos`` to 0..n-1 in the order given, so a move is a renumber."""
    for index, entry in enumerate(entries):
        entry["pos"] = index
    return entries


def _prune(entries: List[Dict[str, Any]], older_than_s: float = KEEP_CLOSED_S) -> List[Dict[str, Any]]:
    now = time.time()
    kept: List[Dict[str, Any]] = []
    for entry in entries:
        if entry.get("status") in CLOSED:
            stamp = entry.get("updated_at")
            if stamp is None:
                stamp = entry.get("created_at")
            if now - float(stamp or 0) > older_than_s:
                continue
        kept.append(entry)
    if len(kept) > MAX_ENTRIES:
        room = MAX_ENTRIES - sum(1 for e in kept if e.get("status") in OPEN)
        closed = [e for e in kept if e.get("status") not in OPEN]
        kept = [e for e in kept if e.get("status") in OPEN] + closed[-max(0, room):]
    kept.sort(key=lambda e: (int(e.get("pos") or 0), int(e.get("id") or 0)))
    return kept


def _spent(team: TeamPaths, member: str, entries: List[Dict[str, Any]]) -> int:
    """The largest id this pad has handed out, whether or not it still holds it.

    Without a high-water mark, removing the last entry restarts the counter and
    a reissued id silently points at a different step than it did before --
    which matters here, because the archive outlives the pad that issued it.
    """
    doc = store.read_json(path(team, member), default=None)
    spent = doc.get("next_id") if isinstance(doc, dict) else None
    used = [int(e["id"]) for e in entries if isinstance(e.get("id"), int)]
    return max([int(spent or 0)] + used)


def _save(team: TeamPaths, member: str, entries: List[Dict[str, Any]],
          older_than_s: float = KEEP_CLOSED_S) -> List[Dict[str, Any]]:
    entries = _renumber(_prune(_ordered(entries), older_than_s=older_than_s))
    store.write_json(path(team, member), {"v": 1, "member": member,
                                          "next_id": _spent(team, member, entries),
                                          "entries": entries})
    return entries


def load(team: TeamPaths, member: str, include_closed: bool = False) -> List[Dict[str, Any]]:
    entries = _ordered(_entries(team, member))
    if include_closed:
        return entries
    return [e for e in entries if e.get("status") in OPEN]


def add(team: TeamPaths, member: str, text: str, item: Optional[str] = None) -> Dict[str, Any]:
    text = " ".join(str(text).split())[:MAX_TEXT]
    entries = _ordered(_entries(team, member))
    entry = {
        "id": _spent(team, member, entries) + 1,
        "text": text, "status": "todo", "item": item,
        "pos": len(entries),
        "created_at": time.time(), "updated_at": time.time(),
    }
    _save(team, member, entries + [entry])
    return entry


def set_status(team: TeamPaths, member: str, entry_id: int, status: str) -> Optional[Dict[str, Any]]:
    entries = _ordered(_entries(team, member))
    for entry in entries:
        if int(entry.get("id") or 0) == int(entry_id):
            entry["status"] = status
            entry["updated_at"] = time.time()
            _save(team, member, entries)
            return entry
    return None


def clear(team: TeamPaths, member: str, closed_only: bool = False) -> int:
    entries = _ordered(_entries(team, member))
    kept = [e for e in entries if e.get("status") in OPEN] if closed_only else []
    _save(team, member, kept)
    return len(entries) - len(kept)


def edit(team: TeamPaths, member: str, entry_id: int,
         text: Optional[str] = None, item: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Rewrite one entry in place: same id, same place, same status.

    ``text`` and ``item`` are independent -- naming one leaves the other alone,
    naming neither is a read that writes nothing. Touching an entry refreshes
    its ``updated_at``, which is also what keeps it past the next age sweep.
    """
    entries = _ordered(_entries(team, member))
    for entry in entries:
        if int(entry.get("id") or 0) == int(entry_id):
            if text is None and item is None:
                return entry
            if text is not None:
                entry["text"] = " ".join(str(text).split())[:MAX_TEXT]
            if item is not None:
                entry["item"] = item
            entry["updated_at"] = time.time()
            _save(team, member, entries)
            return entry
    return None


def move(team: TeamPaths, member: str, entry_id: int,
         to: Optional[int] = None, up: bool = False, down: bool = False) -> Optional[Dict[str, Any]]:
    """Put one entry somewhere else in the sequence.

    ``to`` is 1-based and clamped to the ends, so "first" and "last" are always
    reachable however the list grows. ``up``/``down`` step a single place. A
    move that lands where the entry already sits changes nothing.
    """
    entries = _ordered(_entries(team, member))
    index = next((i for i, e in enumerate(entries)
                  if int(e.get("id") or 0) == int(entry_id)), None)
    if index is None:
        return None
    entry = entries[index]
    last = len(entries) - 1
    if to is not None:
        target = min(max(int(to), 1), len(entries)) - 1
    elif up:
        target = max(0, index - 1)
    elif down:
        target = min(last, index + 1)
    else:
        target = index
    if target != index:
        entries.pop(index)
        entries.insert(target, entry)
        # Stamp the new order on ``pos`` before saving. ``_save`` re-sorts by
        # ``pos`` on the way out, so leaving the old numbers on a moved list
        # sorts the move straight back to where it started.
        _save(team, member, _renumber(entries))
    return entry


def remove(team: TeamPaths, member: str, entry_ids: Any) -> List[Dict[str, Any]]:
    """Take entries out of the pad for good -- not archived, not recoverable."""
    wanted = {int(i) for i in entry_ids or []}
    entries = _ordered(_entries(team, member))
    doomed = [e for e in entries if int(e.get("id") or 0) in wanted]
    if doomed:
        _save(team, member, [e for e in entries if int(e.get("id") or 0) not in wanted])
    return doomed


def archive_path(team: TeamPaths, member: str):
    return path(team, member).with_name(member + ".archive.json")


def archive_entries(team: TeamPaths, member: str) -> List[Dict[str, Any]]:
    """What the member has archived, oldest first.

    Separate from the pad on purpose: this file is append-only, so what the age
    sweep would have destroyed stays readable as long as the reservoir holds it.
    """
    doc = store.read_json(archive_path(team, member), default=None)
    kept = doc.get("entries") if isinstance(doc, dict) else None
    if not isinstance(kept, list):
        return []
    return [e for e in kept if isinstance(e, dict) and isinstance(e.get("id"), int)]


def _append_archive(team: TeamPaths, member: str, entries: List[Dict[str, Any]]) -> None:
    kept = archive_entries(team, member)
    now = time.time()
    for entry in entries:
        kept.append(dict(entry, archived_at=now))
    if len(kept) > MAX_ARCHIVED:
        del kept[:-MAX_ARCHIVED]
    store.write_json(archive_path(team, member), {"v": 1, "member": member, "entries": kept})


def archive(team: TeamPaths, member: str, everything: bool = False,
            ids: Optional[Any] = None, dry_run: bool = False) -> List[Dict[str, Any]]:
    """Move entries out of the pad without losing them.

    With no selection this takes the closed ones -- exactly the entries the
    24-hour sweep deletes on the next write, so this is the same cut with the
    pieces kept. ``everything`` takes open entries too. ``ids`` takes exactly
    those, whatever their status, and is the only way to archive a chosen step
    that is still open. ``dry_run`` reports the move and performs none of it.
    """
    entries = _ordered(_entries(team, member))
    if ids is not None:
        wanted = {int(i) for i in ids}
        doomed = [e for e in entries if int(e.get("id") or 0) in wanted]
    else:
        doomed = [e for e in entries if everything or e.get("status") in CLOSED]
    if doomed and not dry_run:
        _append_archive(team, member, doomed)
        moved = {e["id"] for e in doomed}
        _save(team, member, [e for e in entries if e["id"] not in moved])
    return doomed


def prune(team: TeamPaths, member: str, older_than_s: float = KEEP_CLOSED_S,
          dry_run: bool = False) -> List[Dict[str, Any]]:
    """The age sweep, called on purpose: decide the cut instead of inheriting it.

    Every write already prunes silently; this performs the same cut visibly,
    with the age as a dial rather than the 24-hour constant, and ``dry_run``
    reports what a write would take without taking it.
    """
    entries = _ordered(_entries(team, member))
    kept = _prune(entries, older_than_s=older_than_s)
    keep_ids = {e["id"] for e in kept}
    doomed = [e for e in entries if e["id"] not in keep_ids]
    if doomed and not dry_run:
        _save(team, member, kept, older_than_s=older_than_s)
    return doomed


def parse_ids(spec: Any) -> List[int]:
    """``"1,3,5-8"`` -> ``[1, 3, 5, 6, 7, 8]``. Ranges are inclusive.

    ``ValueError`` on anything that is not an integer or a two-ended range, so
    a typo is refused rather than quietly read as a smaller set than was asked
    for. Repeats collapse; a reversed range is read the same as its mirror.
    """
    if spec is None:
        return []
    found: List[int] = []
    for part in str(spec).replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            edges = part.split("-")
            if len(edges) != 2:
                raise ValueError("bad range: {!r}".format(part))
            low, high = int(edges[0]), int(edges[1])
            found.extend(range(min(low, high), max(low, high) + 1))
        else:
            found.append(int(part))
    out: List[int] = []
    for value in found:
        if value not in out:
            out.append(value)
    return out


def summary(team: TeamPaths, member: str) -> Dict[str, int]:
    entries = _entries(team, member)
    doing = sum(1 for e in entries if e.get("status") == "doing")
    todo = sum(1 for e in entries if e.get("status") == "todo")
    return {"todo": todo, "doing": doing, "open": todo + doing}
