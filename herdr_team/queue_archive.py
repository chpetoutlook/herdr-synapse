"""Retention, dead-letter inspection and the transition stream (P4).

Three read/retention surfaces the operator needs and one sweep:

* ``QueueArchive`` - the auto-archive task behind ``completed_ttl_days`` (OI-02):
  COMPLETED items older than the team's retention window move to ARCHIVED,
  which is terminal and invisible to default ``status``/``list`` queries.  A
  TTL of ``0`` means "keep completed items forever" and the sweep does nothing.
  Archive is team-level, not session-level: sessions scope *delivery*, not the
  team's retention policy, and the store's ``archive`` has no session filter.
* :func:`inspect_dlq` - what is dead-lettered, why (the last error), and how it
  breaks down by reason, so an operator can decide retry vs. drain without
  reading the raw log.
* :func:`transition_stream` - every event in ``prompt_queue.jsonl`` is one
  state transition with its ``op`` and timestamp (C-OBS-03); this returns them
  as a numbered stream so an audit can page through them.

The sweep mirrors ``QueueAging``: it is a separate background task with its own
cadence, so retention never depends on how often the delivery tick runs.  The
daemon wires both in at construction time (bead .16); nothing here touches
delivery state.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from herdr_team import prompt_queue_jsonl as S
from herdr_team.queue_delivery import queue_for

#: Retention defaults from InterfaceSpec §9; a team's ``config.queue`` may override.
QUEUE_ARCHIVE_DEFAULTS = {"completed_ttl_days": 30}

#: How often the sweep rescans when the daemon calls it on every tick.
ARCHIVE_INTERVAL_S = 3600


@dataclass
class ArchiveResult:
    """One COMPLETED item the sweep moved to ARCHIVED."""

    item_id: int
    member: Optional[str]
    session: str
    completed_at: Optional[str]

    def as_dict(self) -> Dict[str, Any]:
        return {"id": self.item_id, "member": self.member, "session": self.session,
                "completed_at": self.completed_at}


def archive_config(doc: Dict[str, Any]) -> Dict[str, Any]:
    """The team's retention knobs, defaults filled in and values made safe.

    ``completed_ttl_days <= 0`` is "keep forever" (InterfaceSpec §9: ``0 = forever``);
    a non-numeric or negative value is treated as that safe no-op rather than
    guessed at.
    """
    config = doc.get("config") if isinstance(doc.get("config"), dict) else {}
    queue_cfg = config.get("queue") if isinstance(config.get("queue"), dict) else {}
    merged = dict(QUEUE_ARCHIVE_DEFAULTS)
    for key in QUEUE_ARCHIVE_DEFAULTS:
        if key in queue_cfg:
            merged[key] = queue_cfg[key]
    try:
        merged["completed_ttl_days"] = max(0, int(merged["completed_ttl_days"]))
    except (TypeError, ValueError):
        merged["completed_ttl_days"] = QUEUE_ARCHIVE_DEFAULTS["completed_ttl_days"]
    return merged


def _parse_iso(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


class QueueArchive:
    """Moves COMPLETED items past the team's retention window to ARCHIVED."""

    def __init__(self, now: Optional[Callable[[], float]] = None,
                 last_run: Optional[Dict[Any, float]] = None,
                 interval_s: int = ARCHIVE_INTERVAL_S) -> None:
        self._now = now or time.time
        #: When each team was last swept; None means "not yet in this process".
        self.last_run: Dict[Any, float] = dict(last_run or {})
        #: The sweep is cheap (one replay) but there is no reason to rescan on
        #: every daemon tick; an hour is far finer than a day-granularity TTL.
        self.interval_s = max(1, int(interval_s))

    def due(self, team: Any) -> bool:
        last = self.last_run.get(getattr(team, "name", None))
        return last is None or self._now() - last >= self.interval_s

    def archive_tick(self, team: Any, doc: Optional[Dict[str, Any]] = None) -> List[ArchiveResult]:
        """One retention sweep for the team; returns the items it archived."""
        doc = doc if doc is not None else (team.roster or {})
        ttl_days = archive_config(doc)["completed_ttl_days"]
        if ttl_days <= 0 or not self.due(team):
            return []
        now = self._now()
        cutoff = now - ttl_days * 86400
        # The daemon's TeamState carries ``paths``; tests may hand us TeamPaths.
        team_paths = getattr(team, "paths", team)
        state = S.load(team_paths)
        due: List[Dict[str, Any]] = []
        for item in state.items.values():
            if item["status"] != S.STATUS_COMPLETED:
                continue
            completed = _parse_iso(item.get("completed_at"))
            if completed is not None and completed < cutoff:
                due.append(item)
        if due:
            q = queue_for(team_paths, doc, now=lambda: now)
            q.archive(older_than_days=ttl_days)
            due.sort(key=lambda i: (i.get("submitted_at") or "", int(i["id"])))
        self.last_run[getattr(team, "name", None)] = now
        return [
            ArchiveResult(int(i["id"]), i.get("member"),
                          i.get("session") or S.DEFAULT_SESSION, i.get("completed_at"))
            for i in due
        ]


def inspect_dlq(team_paths: Any, session: Optional[str] = None,
                limit: int = 100) -> Dict[str, Any]:
    """The dead-letter queue: the items, and how they break down by last error.

    ``session=None`` inspects every session's DLQ; a session name narrows it,
    matching the session scoping of ``list`` (INV-08).
    """
    items = [
        dict(item) for item in S.load(team_paths).items.values()
        if item["status"] == S.STATUS_DEAD_LETTER
        and (session is None or item.get("session") == session)
    ]
    by_reason: Dict[str, int] = {}
    for item in items:
        reason = item.get("last_error") or "unknown"
        by_reason[reason] = by_reason.get(reason, 0) + 1
    items.sort(key=lambda i: (i.get("submitted_at") or "", int(i["id"])))
    return {
        "total": len(items),
        "by_reason": {k: by_reason[k] for k in sorted(by_reason)},
        "items": items[: max(0, int(limit))],
    }


def transition_stream(team_paths: Any, since_seq: int = 0,
                      item_id: Optional[int] = None, op: Optional[str] = None,
                      limit: int = 100) -> List[Dict[str, Any]]:
    """The transition log after ``since_seq``, each event tagged with its line ``seq``.

    The log *is* the audit trail (C-OBS-03): every enqueue/claim/deliver/
    complete/fail/cancel/archive is one line.  Filters are applied before the
    limit so a paged reader sees the next matching transitions, not the next
    transitions that happen to match.
    """
    out: List[Dict[str, Any]] = []
    for seq, event in enumerate(S.read_events(team_paths), start=1):
        if seq <= int(since_seq):
            continue
        if item_id is not None and event.get("id") != int(item_id):
            continue
        if op is not None and event.get("op") != op:
            continue
        tagged = dict(event)
        tagged["seq"] = seq
        out.append(tagged)
        if len(out) >= max(0, int(limit)):
            break
    return out


__all__ = [
    "QueueArchive", "ArchiveResult", "archive_config", "QUEUE_ARCHIVE_DEFAULTS",
    "ARCHIVE_INTERVAL_S", "inspect_dlq", "transition_stream",
]
