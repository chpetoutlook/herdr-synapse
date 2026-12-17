"""MCD L4 - the scheduler: readiness, priority, conflict-aware batches, WIP (W-299).

Deterministic and explainable (MCD-INV-12: every state has a machine-readable
cause):

* **ready**: a node is ready when every ``needs`` target is closed and it is
  not closed itself;
* **load**: a node's blast radius - how many nodes transitively depend on it.
  It is the first sort key (load-bearing first), then the layer rank, then id;
* **batch**: ready nodes in priority order, skipping any whose live scope
  overlaps an already-batched node (conflict closure, MCD-INV-06), up to the
  WIP limit.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Set

CLOSED_STATUSES = ("done", "verified", "closed", "cancelled")


def _needs(state: Dict[str, Any]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for edge in state.get("edges") or []:
        if edge.get("type") == "needs":
            out.setdefault(str(edge["from"]), []).append(str(edge["to"]))
    return out


def _closed(state: Dict[str, Any]) -> Set[str]:
    return {str(k) for k, v in (state.get("status") or {}).items() if str(v) in CLOSED_STATUSES}


def ready_set(state: Dict[str, Any]) -> List[str]:
    closed = _closed(state)
    needs = _needs(state)
    return sorted(node for node in (state.get("nodes") or {})
                  if node not in closed and all(dep in closed for dep in needs.get(node, [])))


def load_scores(state: Dict[str, Any]) -> Dict[str, int]:
    """Blast radius: how many nodes transitively depend on each node."""
    needs = _needs(state)
    dependants: Dict[str, List[str]] = {}
    for dependent, targets in needs.items():
        for target in targets:
            dependants.setdefault(target, []).append(dependent)
    scores: Dict[str, int] = {}
    for node in (state.get("nodes") or {}):
        seen: Set[str] = set()
        stack = list(dependants.get(node, []))
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(dependants.get(cur, []))
        scores[node] = len(seen)
    return scores


def _layer_rank(state: Dict[str, Any], node: str) -> int:
    layer = str(((state.get("nodes") or {}).get(node) or {}).get("props", {}).get("layer") or "")
    return {"SUB": 0, "FND": 1, "EN": 2, "FU": 3, "APX": 4}.get(layer, 2)


def priority_order(state: Dict[str, Any], candidates: Optional[Iterable[str]] = None) -> List[str]:
    """Load-bearing first, then the lower layer (substrate before apex), then the id."""
    pool = list(candidates if candidates is not None else ready_set(state))
    loads = load_scores(state)
    return sorted(pool, key=lambda n: (-loads.get(n, 0), _layer_rank(state, n), n))


def scopes_overlap(a: Iterable[str], b: Iterable[str]) -> bool:
    """Two scopes overlap when one path is equal to, or a directory prefix of, the other."""
    for x in a or []:
        for y in b or []:
            x, y = str(x).rstrip("/"), str(y).rstrip("/")
            if x == y or x.startswith(y + "/") or y.startswith(x + "/"):
                return True
    return False


def dispatch_batch(state: Dict[str, Any], wip: int = 4) -> List[Dict[str, Any]]:
    """The next batch with its reason, conflict-aware and WIP-bounded."""
    ordered = priority_order(state)
    loads = load_scores(state)
    chosen: List[Dict[str, Any]] = []
    held: List[Dict[str, Any]] = []
    for node in ordered:
        if len(chosen) >= max(0, int(wip)):
            held.append({"id": node, "why": "wip limit {}".format(wip)})
            continue
        scope = list(((state.get("nodes") or {}).get(node) or {}).get("props", {}).get("scope") or [])
        clash = next((c["id"] for c in chosen if scopes_overlap(scope, c["scope"])), None)
        if clash:
            held.append({"id": node, "why": "scope overlaps {}".format(clash)})
            continue
        chosen.append({"id": node, "scope": scope, "load": loads.get(node, 0)})
    return [{"batch": chosen, "held": held,
             "summary": "{} dispatched (load-bearing first), {} held".format(len(chosen), len(held))}][0]
