"""MCD L2 - the node envelope, its lifecycle, action keys and the budget (W-295).

* **Envelope**: what a node is - id, type, scope, the verification spec, the
  declared action inputs, and the bounded budget of its micro-loop.
* **Lifecycle**: one small state machine with guards. An invalid transition is
  refused, never silently ignored.
* **Action key**: the content address of one action - node, operation, the
  DECLARED inputs and the component version. Reuse happens only on an identical
  key (MCD-INV-14), and an input that is not declared is a defect, not a
  variation.
* **Budget**: iterations, wall seconds and tokens; an exhausted budget refuses.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

from herdr_team.mcd import types as T
from herdr_team.mcd.events import MCDError, canonical

#: The lifecycle: state -> the states it may move to.
TRANSITIONS: Dict[str, Tuple[str, ...]] = {
    "queued": ("ready", "cancelled"),
    "ready": ("working", "queued", "blocked", "cancelled"),
    "working": ("verified", "failed", "blocked"),
    "blocked": ("ready", "failed", "cancelled"),
    "failed": ("ready", "cancelled"),          # retry re-arms
    "verified": (),
    "cancelled": (),
}

VERIFY_METHODS = ("instrument", "command", "review", "human")


@dataclass
class Budget:
    iterations: int = 20
    wall_s: float = 3600.0
    tokens: int = 200_000
    used_iterations: int = 0
    used_wall_s: float = 0.0
    used_tokens: int = 0

    def spend(self, iterations: int = 1, wall_s: float = 0.0, tokens: int = 0) -> None:
        if (self.used_iterations + iterations > self.iterations or self.used_wall_s + wall_s > self.wall_s
                or self.used_tokens + tokens > self.tokens):
            raise MCDError("mcd_budget_exhausted", "the node budget is spent",
                           {"used": {"iterations": self.used_iterations, "wall_s": self.used_wall_s,
                                     "tokens": self.used_tokens},
                            "limit": {"iterations": self.iterations, "wall_s": self.wall_s, "tokens": self.tokens}})
        self.used_iterations += iterations
        self.used_wall_s += wall_s
        self.used_tokens += tokens


@dataclass
class Envelope:
    id: str
    type: str = "task"
    scope: List[str] = field(default_factory=list)
    verify: Dict[str, Any] = field(default_factory=dict)
    declared_inputs: List[str] = field(default_factory=list)
    state: str = "queued"
    budget: Budget = field(default_factory=Budget)

    def __post_init__(self) -> None:
        T.validate_node_type(self.type)
        if self.state not in TRANSITIONS:
            raise MCDError("mcd_bad_state", "unknown lifecycle state {}".format(self.state))

    def advance(self, to: str, why: str = "") -> str:
        if to not in TRANSITIONS.get(self.state, ()):
            raise MCDError("mcd_bad_transition", "{} cannot move {} -> {}".format(self.id, self.state, to),
                           {"from": self.state, "to": to, "allowed": list(TRANSITIONS.get(self.state, ()))},)
        self.state = to
        return self.state

    def require_verification(self) -> Dict[str, Any]:
        if self.type in ("task", "milestone", "apex_gate"):
            if str((self.verify or {}).get("method")) not in VERIFY_METHODS:
                raise MCDError("mcd_no_verify", "{} needs a verify method".format(self.id),
                               {"allowed": list(VERIFY_METHODS)})
        return dict(self.verify)


def action_key(envelope: Envelope, operation: str, inputs: Dict[str, Any],
               component_version: Optional[str] = None) -> str:
    """The content address of one action; an undeclared input is refused.

    Two actions with the same key are the same action: identical node,
    operation, declared input values and component version.
    """
    undeclared = sorted(set(inputs) - set(envelope.declared_inputs))
    if undeclared:
        raise MCDError("mcd_undeclared_input",
                       "{} does not declare {}".format(envelope.id, ", ".join(undeclared)),
                       {"node": envelope.id, "undeclared": undeclared,
                        "declared": list(envelope.declared_inputs)})
    body = {"node": envelope.id, "type": envelope.type, "operation": str(operation),
            "inputs": {k: inputs[k] for k in sorted(inputs)},
            "component": component_version}
    return "sha256:" + hashlib.sha256(canonical(body)).hexdigest()


class ReuseCache:
    """action key -> artifact digest. Reuse only on an identical key."""

    def __init__(self) -> None:
        self._by_key: Dict[str, str] = {}

    def record(self, key: str, digest: str) -> None:
        self._by_key[str(key)] = str(digest)

    def lookup(self, key: str) -> Optional[str]:
        return self._by_key.get(str(key))
