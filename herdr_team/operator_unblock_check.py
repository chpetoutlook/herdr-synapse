"""The daemon's no-silent-block check (W-121).

A blocked item that nobody is asking about is invisible: the same block is
re-affirmed forever. This check finds one - blocked for T, no ask to the
operator and no packet since the block - and reports it ONCE per item per UTC
day to the lead and the operator. It never acts on the item.

It is enabled per team by ``config.operator_unblock.enabled`` (default off, so
a team that has not adopted the protocol behaves exactly as before).
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional

STATE_NAME = "operator_unblock.json"
METRICS_NAME = "operator_unblock_metrics.json"
DEFAULT_T_S = 2 * 3600.0      # a block older than this with no ask is a fault
DISP_WINDOW_S = 48 * 3600.0   # disposition candidates: aged past T but within this window
#: Ops that move an item forward; a board record after the newest of them is
#: what counts as "since the block".
_ANCHOR_OPS = ("open", "ready", "assign", "claim", "block", "unblock", "rule",
               "settle", "reopen", "cancel", "close")


def enabled(team: Any) -> bool:
    doc = getattr(team, "roster", None) or {}
    cfg = (doc.get("config") or {}).get("operator_unblock") or {}
    return bool(cfg.get("enabled"))


_enabled = enabled  # the internal name used below


def state_path(team: Any):
    return team.paths.notifier_dir / STATE_NAME


def _load_state(path) -> Dict[str, str]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _save_state(path, state: Dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp-{}".format(os.getpid()))
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _epoch(rec: Dict[str, Any]) -> Optional[float]:
    ts = rec.get("ts")
    if not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def last_anchor(records: Iterable[Dict[str, Any]], item_id: str) -> Optional[float]:
    """The timestamp of the newest board record that moved ``item_id``."""
    best: Optional[float] = None
    for rec in records:
        work = rec.get("work") if isinstance(rec.get("work"), dict) else {}
        if work.get("id") != item_id or str(work.get("op")) not in _ANCHOR_OPS:
            continue
        ts = _epoch(rec)
        if ts is not None and (best is None or ts > best):
            best = ts
    return best


def has_ask_since(records: Iterable[Dict[str, Any]], item_id: str, since: float) -> bool:
    """True when an ask to the operator or a packet exists after ``since``."""
    for rec in records:
        ts = _epoch(rec)
        if ts is None or ts < since:
            continue
        to = rec.get("to") or []
        if isinstance(to, str):
            to = [to]
        if "human" in to and rec.get("from") != "human":
            return True
        work = rec.get("work") if isinstance(rec.get("work"), dict) else {}
        if work.get("id") == item_id and "packet" in str(work.get("op") or "").lower():
            return True
    return False


def metrics_path(team: Any):
    return team.paths.notifier_dir / METRICS_NAME


def compute_metrics(records: Iterable[Dict[str, Any]], blocked: Iterable[Any]) -> Dict[str, Any]:
    """The counters the audit reviews (W-128): what the circuit found and what is stuck.

    ``duplicate_block_rulings`` is the re-affirmation meter: block rulings on an
    item after its newest packet.
    """
    from herdr_team import operator_unblock as OU

    counts = {"blocked_items": 0, "with_ask": 0, "with_packet": 0, "duplicate_block_rulings": 0}
    for item in blocked:
        item_id = str(getattr(item, "id", item))
        counts["blocked_items"] += 1
        anchor = last_anchor(records, item_id)
        if anchor is not None and has_ask_since(records, item_id, anchor):
            counts["with_ask"] += 1
        packets = [n for n in (getattr(item, "notes", None) or [])
                   if isinstance(n, dict) and OU.parse_packet(n.get("text") or "") is not None]
        if packets:
            counts["with_packet"] += 1
            newest = max(str(n.get("at") or "") for n in packets)
            counts["duplicate_block_rulings"] += sum(
                1 for r in (getattr(item, "rulings", None) or [])
                if isinstance(r, dict) and str(r.get("status")) == "blocked"
                and str(r.get("at") or "") > newest)
    return counts


_ARCHIVE_CACHE: Dict[str, Any] = {}


def _archived_dispositions(team: Any):
    """(disposition records, human records) from rotated board segments.

    Segments are immutable once rotated, so the scan is cached per team keyed
    by the segment listing signature and rebuilt only when a segment appears.
    """
    root = getattr(team.paths, "root", None)
    if root is None:
        return [], None
    archive_dir = root / "archive"
    try:
        segs = sorted(archive_dir.glob("board.*.jsonl"))
        sig = tuple((p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in segs)
    except OSError:
        return [], None
    key = str(root)
    hit = _ARCHIVE_CACHE.get(key)
    if hit and hit[0] == sig:
        return hit[1], hit[2]
    disps: List[Dict[str, Any]] = []
    humans: List[Dict[str, Any]] = []
    for p in segs:
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("from") == "human":
                humans.append(rec)
            elif rec.get("from") not in (None, "system") and \
                    "FINAL_DISPOSITION" in str(rec.get("text") or ""):
                disps.append(rec)
    _ARCHIVE_CACHE[key] = (sig, disps, humans)
    return disps, humans


def _human_acted(humans: Iterable[Dict[str, Any]], disp_seq: Any, disp_ts: float) -> bool:
    """True when a real operator record answers this disposition.

    The automation's own AUTO-REPLY records are human-authored in shape and
    must never count: only schedule-origin-free human records that reply to
    the disposition or reference its seq are action on it. An unrelated
    human post elsewhere in the team is not an answer to it.
    """
    for r in humans:
        origin = r.get("origin") if isinstance(r.get("origin"), dict) else {}
        if origin.get("schedule") == "auto-reply":
            continue
        rts = _epoch(r)
        if rts is None or rts <= disp_ts:
            continue
        if r.get("reply_to") == disp_seq:
            return True
        if "#{}".format(disp_seq) in str(r.get("text") or ""):
            return True
    return False


def compute_item_type_metrics(items: Iterable[Any], members: Iterable[Dict[str, Any]],
                              now: float) -> Dict[str, Any]:
    """The item_type counters (W-227): formulas from design 02, never guesses.

    * ``unclaimed_age_by_type[t]`` - median seconds from creation to now for items
      of type ``t`` with no attempt (the queue you cannot see);
    * ``role_match_claims`` - claims whose owner's role was in the item's fill,
      over all claims on role-filled items (the fit that held);
    * ``reopens_per_claimer[c]`` - attempts numbered > 1, by owner (a re-claim
      after changes is a reopen in this ledger);
    * ``starvation_by_type[t]`` - items of ``t`` older than 7 days with no attempt.
    """
    roles = {str(m.get("name")): str(m.get("role") or "") for m in members}
    unclaimed: Dict[str, List[float]] = {}
    starved: Dict[str, int] = {}
    matched = total = 0
    reopens: Dict[str, int] = {}
    for item in items:
        t = str(getattr(item, "task_type", None) or "untyped")
        created = getattr(item, "created_at", None)
        try:
            age = now - datetime.fromisoformat(str(created).replace("Z", "+00:00")).timestamp()
        except (ValueError, TypeError):
            age = None
        attempts = list(getattr(item, "attempts", None) or [])
        if not attempts and age is not None:
            unclaimed.setdefault(t, []).append(age)
            if age > 7 * 86400:
                starved[t] = starved.get(t, 0) + 1
        fill = item.fill if isinstance(getattr(item, "fill", None), dict) else {}
        if str(fill.get("by") or "") == "role":
            for attempt in attempts:
                total += 1
                if roles.get(str(attempt.owner)) in [str(r) for r in fill.get("roles") or []]:
                    matched += 1
        for attempt in attempts:
            if int(getattr(attempt, "n", 1) or 1) > 1:
                o = str(attempt.owner)
                reopens[o] = reopens.get(o, 0) + 1
    medians = {t: sorted(v)[len(v) // 2] for t, v in unclaimed.items() if v}
    return {"unclaimed_age_by_type": medians, "starvation_by_type": starved,
            "role_match_claims": (matched / total) if total else None,
            "reopens_per_claimer": reopens}


def check_team(team: Any, *, append_system: Callable[..., Any], now: Optional[float] = None,
               records: Optional[List[Dict[str, Any]]] = None,
               blocked: Optional[Iterable[Any]] = None) -> List[str]:
    """Report each blocked item that has sat T with no ask; return the ids.

    ``records`` and ``blocked`` are the test seams: production reads the
    board and the work store itself.
    """
    if not _enabled(team):
        return []
    now = time.time() if now is None else float(now)
    today = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
    production = records is None
    if production:
        from herdr_team import store as _store
        records = _store.BoardStore(team.paths).read()
    if blocked is None:
        from herdr_team import work_store as _WS
        try:
            blocked = _WS.get_store(team).blocked(team.paths)
        except Exception:  # noqa: BLE001 - a broken store must not stop the tick
            blocked = []
    blocked = list(blocked)
    path = state_path(team)
    state = _load_state(path)
    managers = []
    try:
        managers = list(team.manager_names())
    except Exception:  # noqa: BLE001
        pass
    reported: List[str] = []
    for item in blocked:
        item_id = str(getattr(item, "id", item))
        anchor = last_anchor(records, item_id)
        if anchor is None or now - anchor < DEFAULT_T_S:
            continue
        if has_ask_since(records, item_id, anchor):
            continue
        if state.get(item_id) == today:
            continue
        append_system(
            team, "operator_ask_missing",
            "{} is blocked with no operator ask or packet since its block; "
            "its owner should post an Unblock Packet".format(item_id),
            ["human"] + managers)
        state[item_id] = today
        reported.append(item_id)
    # A FINAL_DISPOSITION waiting on the operator is the other silent stall:
    # it is an answer, not an ask, so nothing downstream re-notifies when the
    # operator never acts (the held-job expiry only tracks dispositions posted
    # through --disposition). Report it once a day until a human record follows.
    disp_reported = 0
    humans = [r for r in records if r.get("from") == "human"]
    disp_records = records
    if production:
        arch_disps, arch_humans = _archived_dispositions(team)
        disp_records = list(arch_disps) + list(records)
        humans = list(arch_humans) + humans
    for rec in disp_records:
        if rec.get("from") in (None, "human", "system"):
            continue
        if "FINAL_DISPOSITION" not in str(rec.get("text") or ""):
            continue
        tos = rec.get("to") or []
        if isinstance(tos, str):
            tos = [tos]
        if "human" not in [t for t in tos if isinstance(t, str)]:
            continue
        ts = _epoch(rec)
        if ts is None or now - ts < DEFAULT_T_S or now - ts > DISP_WINDOW_S:
            continue
        if _human_acted(humans, rec.get("seq"), ts):
            continue
        key = "disp:{}".format(rec.get("seq"))
        if state.get(key) == today:
            continue
        append_system(
            team, "disposition_unanswered",
            "FINAL_DISPOSITION #{} to the operator has had no human action for over {}h; "
            "re-notifying for an operator decision".format(
                rec.get("seq"), int(DEFAULT_T_S // 3600)),
            ["human"] + managers)
        state[key] = today
        disp_reported += 1
    if reported or disp_reported:
        _save_state(path, state)
    # Metrics every pass (W-128): the fields must exist and move even when
    # nothing is reported, so the audit reads a number, not a guess.
    metrics = compute_metrics(records, blocked)
    metrics["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    metrics["reported_this_pass"] = len(reported)
    # item_type metrics (W-227): one read of the ledger per pass, only for a
    # team that adopted types (it has a registry).
    try:
        from herdr_team import task_types as _tt
        if _tt.load_registry(team.paths):
            from herdr_team import work_store as _WS2
            all_items = list(_WS2.get_store(team).load(team).values())
            metrics["item_type"] = compute_item_type_metrics(all_items, team.members(), now)
    except Exception:  # noqa: BLE001 - metrics are a report, never a fault
        metrics.setdefault("item_type", {"error": "unavailable"})
    try:
        from herdr_team import cross_team as _cross
        metrics["cross_team"] = _cross.count_actions(team.paths)
    except Exception:  # noqa: BLE001
        pass  # cross_team metrics are a report, never a fault (disp_reported is consumed at 324)
    try:
        mpath = metrics_path(team)
        mpath.parent.mkdir(parents=True, exist_ok=True)
        mpath.write_text(json.dumps(metrics, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except OSError:
        pass
    return reported
