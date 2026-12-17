"""MCD L1 - the type registry, built from the types our systems actually have.

Every node and edge has a type, and an unknown type is rejected (MCD-INV-03).
The node types are the MCD primitives; the Beads issue types are the MEASURED
ones (`bd types`, bd 1.4.0-rc.4): task, bug, feature, chore, epic, decision,
spike, story, milestone (plus bd's system types, mapped to `task`).

The registry is versioned: adding a type is a registry change (class C).
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

from herdr_team.mcd.events import MCDError

REGISTRY_VERSION = "1.0.0"

#: The MCD node primitives (seed section 4.1) with the properties they carry.
NODE_TYPES: Dict[str, Dict[str, Any]] = {
    "task": {"owns_work": True, "has_loop": True, "needs_scope": True, "needs_verification": True},
    "milestone": {"owns_work": True, "seam": True, "human_gated_when_depended": True},
    "apex_gate": {"owns_work": True, "human_gated": True},
    "join": {"owns_work": True, "join_policy": ("all", "any", "quorum")},
    "gate": {"owns_work": True, "external_wait": ("human", "timer", "gh:run", "gh:pr", "bead")},
    "decision": {"owns_work": True},
    "container": {"owns_work": True},
    "fact": {"owns_work": False, "versioned": True},
    "artifact": {"owns_work": False, "content_addressed": True},
    "ref": {"owns_work": False, "non_owning": True},
    "mount": {"owns_work": False, "non_owning": True, "exports": True},
}

#: Plane -> the edges that live there. Direction: an edge from X to Y means X
#: depends on / refers to Y (the bundle's registry rule).
EDGE_TYPES: Dict[str, str] = {
    "needs": "prec", "serializes_after": "prec", "waits_for": "prec", "on_failure": "prec",
    "child_of": "cont",
    "produces": "data", "consumes": "data",
    "depends_on_fact": "know",
    "related": "annot", "discovered_from": "annot", "caused_by": "annot",
    "validates": "annot", "supersedes": "annot", "tracks": "annot",
}

#: The measured Beads issue types -> the MCD node type.
BD_TYPE_MAP: Dict[str, str] = {
    "task": "task", "bug": "task", "feature": "task", "chore": "task",
    "spike": "task", "story": "task",
    "epic": "container",
    "decision": "decision",
    "milestone": "milestone",
    # bd's system types carry no work of their own
    "gate": "gate", "message": "artifact", "wisp": "task", "molecule": "container",
}


def node_type_for(bd_type: Optional[str]) -> str:
    """The MCD node type for a Beads issue type; an unknown one is ``task``.

    Beads types are an open vocabulary (bd's system types vary by version), so
    a bead never fails to register - but an MCD type written by hand must.
    """
    return BD_TYPE_MAP.get(str(bd_type or ""), "task")


def validate_node_type(name: str) -> str:
    value = str(name or "")
    if value not in NODE_TYPES:
        raise MCDError("mcd_unknown_type", "{} is not an MCD node type".format(value or "(empty)"),
                       {"type": value, "known": sorted(NODE_TYPES), "registry": REGISTRY_VERSION})
    return value


def validate_edge_type(name: str) -> str:
    value = str(name or "")
    if value not in EDGE_TYPES:
        raise MCDError("mcd_unknown_type", "{} is not an MCD edge type".format(value or "(empty)"),
                       {"type": value, "known": sorted(EDGE_TYPES), "registry": REGISTRY_VERSION})
    return value


def plane_of(edge_type: str) -> str:
    """The plane an edge belongs to; only ``prec`` gates execution."""
    return EDGE_TYPES[validate_edge_type(edge_type)]


def is_precedence(edge_type: str) -> bool:
    return plane_of(edge_type) == "prec"


def registry_document() -> Dict[str, Any]:
    """The registry as data (for the macro overlay and the graph schema)."""
    return {"version": REGISTRY_VERSION,
            "node_types": NODE_TYPES,
            "edge_types": {name: {"plane": plane} for name, plane in EDGE_TYPES.items()},
            "bd_type_map": BD_TYPE_MAP}
