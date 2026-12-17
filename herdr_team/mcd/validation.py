"""MCD L1 - validation and the gap loop on the real graph (W-294).

The federation registers link nodes (``ref``, ``mount``) and raw home types; the
analyzer wants typed work nodes carrying a layer. The gap loop closes the
distance in three idempotent steps until nothing changes:

1. **normalize** every node and edge type into the registry (an unknown type is
   recorded and mapped, never silently kept);
2. **assign layers** by dependency depth - a leaf is SUB, each level up moves
   one layer toward APX, capped at APX (the layer is a property, not a gate);
3. **re-validate** (unknown types, dangling edges, needs cycles).

Measured finding it exists to fix: the bundle analyzer's own ``NODE_TYPES``
lacks ``ref`` and ``mount``, so every federated link node reads as
``E_UNKNOWN_TYPE`` there. The runtime registry has them.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

from herdr_team.mcd import types as T
from herdr_team.mcd.events import MCDError

LAYERS = ("SUB", "FND", "EN", "FU", "APX")


def normalize_types(state: Dict[str, Any]) -> Dict[str, int]:
    """Map every type into the registry; returns the mapping counts applied."""
    applied: Dict[str, int] = {}
    for node in (state.get("nodes") or {}).values():
        raw = str(node.get("type") or "")
        if raw not in T.NODE_TYPES:
            mapped = T.node_type_for(raw)
            node["type"] = mapped
            node.setdefault("props", {})["original_type"] = raw or None
            applied[raw or "(none)"] = applied.get(raw or "(none)", 0) + 1
    for edge in state.get("edges") or []:
        if str(edge.get("type")) not in T.EDGE_TYPES:
            applied[str(edge.get("type"))] = applied.get(str(edge.get("type")), 0) + 1
            edge["type"] = "related"
    return applied


def assign_layers(state: Dict[str, Any]) -> int:
    """Give every layer-needing node a layer from its dependency depth; returns the count.

    Depth is the longest ``needs`` chain below a node: a leaf is SUB, and the
    cap is APX. Deterministic and idempotent.
    """
    nodes = state.get("nodes") or {}
    needs: Dict[str, List[str]] = {}
    for edge in state.get("edges") or []:
        if edge.get("type") == "needs":
            needs.setdefault(str(edge["from"]), []).append(str(edge["to"]))
    depth: Dict[str, int] = {}

    def of(node: str, seen: frozenset) -> int:
        if node in depth:
            return depth[node]
        if node in seen:
            return 0  # a cycle is reported by the validator, not by depth
        below = [of(nxt, seen | {node}) for nxt in needs.get(node, []) if nxt in nodes]
        depth[node] = (max(below) + 1) if below else 0
        return depth[node]

    count = 0
    for node_id, node in nodes.items():
        node_type = str(node.get("type"))
        if node_type in ("ref", "mount", "fact", "artifact"):
            continue
        node.setdefault("props", {})["layer"] = LAYERS[min(4, of(str(node_id), frozenset()))]
        count += 1
    return count


def _needs_cycle(edges: Iterable[Dict[str, Any]]) -> Optional[List[str]]:
    from herdr_team.mcd.writer import _needs_cycle as check
    return check(edges)


def validate_state(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The violations the runtime can decide: unknown types, dangling edges, needs cycles."""
    out: List[Dict[str, Any]] = []
    nodes = state.get("nodes") or {}
    for node_id, node in nodes.items():
        if str(node.get("type")) not in T.NODE_TYPES:
            out.append({"code": "E_UNKNOWN_TYPE", "ids": [node_id], "detail": "node " + str(node.get("type"))})
    for edge in state.get("edges") or []:
        if str(edge.get("type")) not in T.EDGE_TYPES:
            out.append({"code": "E_UNKNOWN_TYPE", "ids": [edge.get("from"), edge.get("to")], "detail": "edge " + str(edge.get("type"))})
        for end in ("from", "to"):
            if str(edge.get(end)) not in nodes:
                out.append({"code": "E_DANGLING", "ids": [edge.get(end)], "detail": "edge endpoint"})
    cycle = _needs_cycle(state.get("edges") or [])
    if cycle:
        out.append({"code": "E_CYCLE", "ids": cycle, "detail": "needs cycle"})
    return out


def gap_loop(state: Dict[str, Any], max_passes: int = 5) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Normalize -> layer -> validate, repeating until nothing changes (bounded).

    Returns ``(state, report)`` with the pass count, the type mappings applied,
    the layers assigned and the final violations.
    """
    report: Dict[str, Any] = {"passes": 0, "mapped": {}, "layers_assigned": 0, "violations": []}
    previous = None
    for _ in range(max_passes):
        mapped = normalize_types(state)
        layers = assign_layers(state)
        violations = validate_state(state)
        report["passes"] += 1
        for key, value in mapped.items():
            report["mapped"][key] = report["mapped"].get(key, 0) + value
        report["layers_assigned"] += layers
        report["violations"] = violations
        fingerprint = (tuple(sorted(report["mapped"].items())), len(violations), layers)
        if fingerprint == previous:
            break
        previous = fingerprint
    return state, report
