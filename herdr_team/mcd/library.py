"""MCD L2 - the component library and its lifecycle (W-297).

A component is a reusable, versioned, parameterized subgraph. Its lifecycle:

    draft -> validated -> approved -> released -> deprecated

* ``check`` proves the definition: every placeholder has a declared parameter
  and every parameter is used, ports point at body nodes, the body is acyclic,
  the version is semver.
* ``sign`` is an approval with an attributed signature.
* ``release`` needs a signature, and a released component is **immutable** -
  compositions pin exact versions (MCD-INV-19).
* ``instantiate`` is namespaced and typed: a missing, unknown or mistyped
  parameter is refused, and every node is stamped with its source.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from herdr_team.mcd.events import MCDError

SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}")
STATES = ("draft", "validated", "approved", "released", "deprecated")
PARAM_KINDS = ("string", "string[]", "number", "integer", "boolean", "enum")


def _refuse(code: str, message: str, **details: Any) -> None:
    raise MCDError(code, message, details)


@dataclass
class Component:
    id: str
    version: str
    params: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    ports: Dict[str, List[str]] = field(default_factory=lambda: {"entries": [], "exits": []})
    requires: List[str] = field(default_factory=list)
    provides: List[str] = field(default_factory=list)
    body: Dict[str, Any] = field(default_factory=lambda: {"nodes": [], "edges": []})
    invariants: List[str] = field(default_factory=list)
    state: str = "draft"
    signature: Optional[Dict[str, str]] = None

    def __post_init__(self) -> None:
        if not SEMVER_RE.match(str(self.version)):
            _refuse("mcd_bad_version", "a component version is semver", version=self.version)
        if self.state not in STATES:
            _refuse("mcd_bad_state", "unknown component state", state=self.state)
        for name, spec in self.params.items():
            if spec.get("kind") not in PARAM_KINDS:
                _refuse("mcd_bad_param", "{} has an unknown kind".format(name), kind=spec.get("kind"))


def check(component: Component) -> Component:
    """Validate the definition; moves draft -> validated. A released one is never edited."""
    if component.state in ("released", "deprecated"):
        _refuse("mcd_component_immutable", "{}@{} is {}".format(component.id, component.version, component.state))
    nodes = [str(n.get("id")) for n in component.body.get("nodes") or []]
    used: set = set()
    for node in component.body.get("nodes") or []:
        for placeholder in PLACEHOLDER_RE.findall(str(node)):
            used.add(placeholder)
            if placeholder not in component.params:
                _refuse("mcd_undeclared_placeholder",
                        "{} uses {{{{}}}} but declares no parameter".format(component.id, placeholder),
                        placeholder=placeholder)
    unused = sorted(set(component.params) - used)
    if unused:
        _refuse("mcd_unused_param", "{} declares unused {}".format(component.id, ", ".join(unused)), unused=unused)
    for port in (component.ports.get("entries") or []) + (component.ports.get("exits") or []):
        if str(port) not in nodes:
            _refuse("mcd_bad_port", "{} port {} is not a body node".format(component.id, port), port=port)
    if _body_cycle(component.body.get("edges") or []):
        _refuse("mcd_component_cycle", "{} body is cyclic".format(component.id))
    component.state = "validated"
    return component


def _body_cycle(edges: List[Dict[str, Any]]) -> bool:
    adj: Dict[str, List[str]] = {}
    for edge in edges:
        adj.setdefault(str(edge.get("from")), []).append(str(edge.get("to")))
    colour: Dict[str, int] = {}

    def visit(node: str) -> bool:
        colour[node] = 1
        for nxt in adj.get(node, []):
            if colour.get(nxt) == 1 or (nxt not in colour and visit(nxt)):
                return True
        colour[node] = 2
        return False

    return any(start not in colour and visit(start) for start in list(adj))


def sign(component: Component, by: str, digest: Optional[str] = None) -> Component:
    """Approve with an attributed signature; validated -> approved."""
    if component.state != "validated":
        _refuse("mcd_bad_transition", "{} is {}; sign a validated component".format(component.id, component.state))
    if not str(by or "").strip():
        _refuse("mcd_no_signer", "a signature names its signer")
    component.signature = {"by": str(by), "digest": digest or ""}
    component.state = "approved"
    return component


def release(component: Component) -> Component:
    """Approved + signed -> released (immutable)."""
    if component.state != "approved" or not component.signature:
        _refuse("mcd_not_signed", "{} needs a signature before release".format(component.id),
                state=component.state)
    component.state = "released"
    return component


def deprecate(component: Component, reason: str) -> Component:
    if component.state != "released":
        _refuse("mcd_bad_transition", "only a released component is deprecated")
    if not str(reason or "").strip():
        _refuse("mcd_no_reason", "a deprecation says why")
    component.state = "deprecated"
    return component


def _typed(name: str, spec: Dict[str, Any], value: Any) -> Any:
    kind = spec.get("kind")
    ok = {"string": lambda v: isinstance(v, str),
          "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
          "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
          "boolean": lambda v: isinstance(v, bool),
          "string[]": lambda v: isinstance(v, list) and all(isinstance(x, str) for x in v),
          "enum": lambda v: v in (spec.get("values") or [])}[kind]
    if not ok(value):
        _refuse("mcd_bad_param_value", "{} is not a {}".format(name, kind), param=name, value=value, kind=kind)
    return value


def instantiate(component: Component, name: str, params: Dict[str, Any]) -> Dict[str, Any]:
    """A namespaced copy: typed params, stamped source, composable fragment."""
    if component.state not in ("approved", "released"):
        _refuse("mcd_component_unusable", "{} is {}".format(component.id, component.state))
    missing = sorted(set(component.params) - set(params))
    unknown = sorted(set(params) - set(component.params))
    if missing:
        _refuse("mcd_missing_param", "{} needs {}".format(component.id, ", ".join(missing)), missing=missing)
    if unknown:
        _refuse("mcd_unknown_param", "{} has no {}".format(component.id, ", ".join(unknown)), unknown=unknown)
    values = {key: _typed(key, component.params[key], params[key]) for key in component.params}
    nodes = []
    for node in component.body.get("nodes") or []:
        node_id = "{}.{}".format(name, node.get("id"))
        nodes.append(dict(node, id=node_id,
                          source={"component": "{}@{}".format(component.id, component.version), "instance": name},
                          params=values))
    edges = [{"from": "{}.{}".format(name, e.get("from")), "to": "{}.{}".format(name, e.get("to")),
              "type": e.get("type", "needs")} for e in component.body.get("edges") or []]
    return {"nodes": nodes, "edges": edges,
            "entries": ["{}.{}".format(name, p) for p in component.ports.get("entries") or []],
            "exits": ["{}.{}".format(name, p) for p in component.ports.get("exits") or []],
            "instance": name, "source": "{}@{}".format(component.id, component.version)}


def pin(composition: Dict[str, Any], component: Component) -> Dict[str, Any]:
    """A composition pins an EXACT version; a released one is immutable."""
    composition.setdefault("pins", {})[component.id] = component.version
    return composition
