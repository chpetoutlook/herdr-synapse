"""MCD refresh: keep a team's macro graph current, on a schedule (the daemon).

The graph is the fold of the events; refreshing it means registering the current
read-only snapshots, resolving links, and applying only the DIFFERENCE as one
atomic batch. It is idempotent (the same stores give zero operations) and it
never writes into another team's system.

Enabled per team by ``config.mcd.enabled``; ``config.mcd.interval_s`` throttles
it (default 600 s). ``config.mcd.beads_dir`` optionally names a Beads attach dir
to compose in too.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from herdr_team.mcd import adapters as A, federation as F, graph as G, writer as WR

DEFAULT_INTERVAL_S = 600.0


def config_of(team: Any) -> Dict[str, Any]:
    doc = getattr(team, "roster", None) or {}
    cfg = (doc.get("config") or {}).get("mcd") or {}
    return cfg if isinstance(cfg, dict) else {}


def enabled(team: Any) -> bool:
    return bool(config_of(team).get("enabled"))


def interval_s(team: Any) -> float:
    try:
        return float(config_of(team).get("interval_s") or DEFAULT_INTERVAL_S)
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_S


def diff_ops(before: Dict[str, Any], after: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The operations that take ``before`` to ``after`` (nodes, then edges)."""
    ops: List[Dict[str, Any]] = []
    for node_id, node in (after.get("nodes") or {}).items():
        if node_id not in (before.get("nodes") or {}):
            ops.append({"op": "add_node", "id": node_id, "type": node.get("type") or "ref",
                        "props": {"target": node.get("target"), "aliases": node.get("aliases") or []}})
    known = {(e["from"], e["to"], e["type"]) for e in before.get("edges") or []}
    for edge in after.get("edges") or []:
        if (edge["from"], edge["to"], edge["type"]) not in known:
            ops.append({"op": "add_edge", "from": edge["from"], "to": edge["to"], "type": edge["type"]})
    return ops


def refresh_team(team_paths: Any, beads_dir: Optional[str] = None) -> Dict[str, Any]:
    """Register the team's snapshots and apply the difference; returns the report."""
    graph = G.GraphStore(team_paths)
    before = graph.state()
    import copy
    state = copy.deepcopy(before)  # register mutates nested maps: the diff needs the original
    state, report = F.register(state, A.synapse_snapshot(team_paths))
    if beads_dir:
        import pathlib
        rows = A.read_beads(beads_dir)
        instance = pathlib.Path(beads_dir).parent.name
        state, beads_report = F.register(state, A.beads_snapshot(rows, instance))
        report["beads"] = {"instance": instance, "items": len(rows)}
    state, unresolved = F.link_externals(state)
    ops = diff_ops(before, state)
    if ops:
        WR.Writer(team_paths).apply_batch(ops)
    return {"team": getattr(team_paths, "name", None) or getattr(team_paths, "team", None),
            "ops": len(ops), "unresolved": unresolved, **report}
