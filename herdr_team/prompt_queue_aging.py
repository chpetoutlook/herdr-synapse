"""``QueueAging``: the anti-starvation background task (P3, C-AGE-01..04).

A pending prompt that waits long enough gets its *current* priority raised one
step per aging interval until it reaches ``aging_max_priority``.  Only
``priority`` (the dispatched order key) moves: ``original_priority`` is written
once at submit and never touched (INV-11), so ``queue status
--show-original-priority`` still shows what each caller actually asked for.

The task is deliberately separate from the delivery tick (C-AGE-01): aging is a
background re-key, not a delivery decision, and folding it into the tick would
let delivery cadence decide how fast items age.  It touches only PENDING items
(C-AGE-02) - an in-flight or delivered item is already being worked, and the
store's own transition table refuses ``age`` from either state anyway.

Aging is the single permitted exception to "no reordering" (INV-04, F-02): a
starved item may move ahead of a later arrival of lower priority, but aging
never reorders items of equal priority - ``_order_key`` still breaks ties by
``submitted_at`` then ``id``, and every aged item goes through the same
one-step-at-a-time rule.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from herdr_team import prompt_queue_jsonl as S
from herdr_team.prompt_queue import PRIORITY_MAX, PromptQueue
from herdr_team.queue_delivery import queue_for, queued_sessions

#: Defaults from InterfaceSpec §9; a team's ``config.queue`` may override each.
AGING_DEFAULTS = {
    "aging_enabled": True,
    "aging_interval_min": 5,
    "aging_threshold_min": 10,
    "aging_max_priority": 9,
}


@dataclass
class AgingResult:
    """One pending item whose current priority the sweep raised."""

    item_id: int
    member: Optional[str]
    before: int
    after: int

    def as_dict(self) -> Dict[str, Any]:
        return {"id": self.item_id, "member": self.member, "before": self.before, "after": self.after}


def aging_config(doc: Dict[str, Any]) -> Dict[str, Any]:
    """The team's aging knobs, defaults filled in and values made safe."""
    config = doc.get("config") if isinstance(doc.get("config"), dict) else {}
    queue_cfg = config.get("queue") if isinstance(config.get("queue"), dict) else {}
    merged = dict(AGING_DEFAULTS)
    for key in AGING_DEFAULTS:
        if key in queue_cfg:
            merged[key] = queue_cfg[key]
    merged["aging_enabled"] = bool(merged["aging_enabled"])
    # A zero/negative interval would age on every daemon tick: that is not a
    # background cadence, it is a different policy. Keep the default instead.
    merged["aging_interval_min"] = max(1, int(merged["aging_interval_min"]))
    merged["aging_threshold_min"] = max(0, int(merged["aging_threshold_min"]))
    merged["aging_max_priority"] = min(PRIORITY_MAX, max(0, int(merged["aging_max_priority"])))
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


class QueueAging:
    """Raises starved pending items' current priority, on its own cadence."""

    def __init__(self, now: Optional[Callable[[], float]] = None,
                 last_run: Optional[Dict[Any, float]] = None) -> None:
        self._now = now or time.time
        #: When each (team, session) was last swept, so a restarted process does
        #: not age by the daemon's tick rate. None means "no sweep yet".
        self.last_run: Dict[Any, float] = dict(last_run or {})
        self._team_paths: Dict[Any, Any] = {}

    def due(self, team: Any, doc: Optional[Dict[str, Any]] = None,
            session: Optional[str] = None) -> bool:
        cfg = aging_config(doc if doc is not None else (team.roster or {}))
        if not cfg["aging_enabled"]:
            return False
        key = (getattr(team, "name", None), session)
        last = self.last_run.get(key)
        return last is None or self._now() - last >= cfg["aging_interval_min"] * 60

    def aging_tick(self, team: Any, doc: Optional[Dict[str, Any]] = None) -> List[AgingResult]:
        """One sweep for every queue session with pending items; returns what moved."""
        doc = doc if doc is not None else (team.roster or {})
        cfg = aging_config(doc)
        out: List[AgingResult] = []
        if not cfg["aging_enabled"]:
            return out
        now = self._now()
        for session in queued_sessions(team.paths):
            if not self.due(team, doc, session):
                continue
            q = queue_for(team.paths, doc, session=session, now=lambda: now)
            out.extend(self._sweep(q, cfg, now))
            self.last_run[(getattr(team, "name", None), session)] = now
        return out

    def _sweep(self, q: PromptQueue, cfg: Dict[str, Any], now: float) -> List[AgingResult]:
        threshold_s = cfg["aging_threshold_min"] * 60
        cap = cfg["aging_max_priority"]
        moved: List[AgingResult] = []
        for item in q.list(status=S.STATUS_PENDING, limit=1_000_000):
            if item.get("priority", 0) >= cap:
                continue
            submitted = _parse_iso(item.get("submitted_at"))
            if submitted is None or now - submitted < threshold_s:
                continue
            before = int(item.get("priority", 0))
            aged = q.promote(int(item["id"]), before + 1)
            moved.append(AgingResult(int(item["id"]), item.get("member"),
                                     before, int(aged.get("priority", before + 1))))
        return moved


__all__ = ["QueueAging", "AgingResult", "aging_config", "AGING_DEFAULTS"]
