"""MCD L0 - the event log: a hash chain with epochs and fenced writes.

Every mutation of the macro graph is one event in an append-only chain:

    {"v": 1, "epoch": n, "at": iso, "op": str, "payload": {...},
     "prev": "<hash of the previous event>|null", "hash": "<sha256>"}

``hash`` is the sha256 of the canonical JSON of the event WITHOUT its own
``hash`` key, so any edit to any field breaks the chain at that link. The
``epoch`` increases by one per accepted event; a writer that read an older
epoch is refused (``epoch_fenced``) - two writers cannot both extend one
epoch. This is MCD-INV-10.

Storage is a JSONL file under the team's MCD directory (the Beads-backed
writer service is a later layer; this log is its substrate).
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from herdr_team import store
from herdr_team.errors import EXIT_REFUSED, HerdrTeamError

EVENT_VERSION = 1


class MCDError(HerdrTeamError):
    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(code, message, EXIT_REFUSED, details or {})


def canonical(obj: Any) -> bytes:
    """The one serialization the hashes are computed over."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def event_hash(event: Dict[str, Any]) -> str:
    body = {k: v for k, v in event.items() if k != "hash"}
    return "sha256:" + hashlib.sha256(canonical(body)).hexdigest()


def mcd_dir(team_paths: Any) -> Path:
    return Path(team_paths.root) / "mcd"


def log_path(team_paths: Any) -> Path:
    return mcd_dir(team_paths) / "events.jsonl"


class EventLog:
    """The append-only chain. One instance per team directory; writes take its lock."""

    def __init__(self, team_paths: Any) -> None:
        self.team = team_paths
        self.path = log_path(team_paths)

    # -- reading ---------------------------------------------------------
    def read(self) -> List[Dict[str, Any]]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        out: List[Dict[str, Any]] = []
        for line in raw.splitlines():
            if line.strip():
                try:
                    out.append(json.loads(line))
                except ValueError as err:
                    raise MCDError("mcd_log_corrupt", "unreadable line in {}: {}".format(self.path, err))
        return out

    def head(self) -> Tuple[int, Optional[str]]:
        """(epoch, hash) of the last event; (0, None) for an empty log."""
        events = self.read()
        if not events:
            return 0, None
        last = events[-1]
        return int(last.get("epoch") or 0), last.get("hash")

    def verify_chain(self) -> None:
        """Raise ``mcd_chain_broken`` on the first tampered or unlinked event."""
        prev_hash: Optional[str] = None
        prev_epoch = 0
        for i, event in enumerate(self.read(), 1):
            if event.get("prev") != prev_hash:
                raise MCDError("mcd_chain_broken",
                               "event {} is not linked to its predecessor".format(i),
                               {"event": i, "expected_prev": prev_hash, "found": event.get("prev")})
            if event_hash(event) != event.get("hash"):
                raise MCDError("mcd_chain_broken",
                               "event {} was edited (its hash no longer matches)".format(i),
                               {"event": i})
            epoch = int(event.get("epoch") or 0)
            if epoch != prev_epoch + 1:
                raise MCDError("mcd_chain_broken",
                               "event {} has epoch {} after {}".format(i, epoch, prev_epoch),
                               {"event": i, "epoch": epoch})
            prev_hash, prev_epoch = event.get("hash"), epoch

    # -- writing ---------------------------------------------------------
    def append(self, op: str, payload: Optional[Dict[str, Any]] = None,
               expected_epoch: Optional[int] = None, at: Optional[str] = None) -> Dict[str, Any]:
        """Append one event; refuse when ``expected_epoch`` is not the current epoch.

        The read of the head and the write happen under the team lock, so the
        fence is checked against the authoritative chain, not a stale read.
        """
        mcd_dir(self.team).mkdir(parents=True, exist_ok=True)
        with store.team_lock(self.team):
            epoch, prev = self.head()
            if expected_epoch is not None and int(expected_epoch) != epoch:
                raise MCDError("epoch_fenced",
                               "the log is at epoch {}; this writer expected {}".format(epoch, expected_epoch),
                               {"current": epoch, "expected": expected_epoch})
            event = {
                "v": EVENT_VERSION,
                "epoch": epoch + 1,
                "at": at or store.now_iso(),
                "op": str(op),
                "payload": dict(payload or {}),
                "prev": prev,
            }
            event["hash"] = event_hash(event)
            store.append_line(self.path, canonical(event) + b"\n", fsync=False)
        return event


def replay(events: Iterable[Dict[str, Any]], fold: Callable[[Dict[str, Any], Dict[str, Any]], None],
           initial: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Fold the events into one state; the fold mutates the state in place."""
    state: Dict[str, Any] = dict(initial or {})
    for event in events:
        fold(state, event)
    return state
