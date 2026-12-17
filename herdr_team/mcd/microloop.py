"""MCD L3 - the micro-loop harness (W-298).

The bounded loop lives inside one node (MCD-INV-02: cycles inside a node, with
a bound). One run:

* takes the node's envelope and budget (``lifecycle.Budget``);
* calls the attempt function with the attempt number and the previous
  fingerprint;
* records every attempt (number, fingerprint, outcome, spent budget);
* stops on success, on an exhausted budget, on a repeated failure fingerprint
  (the doom-loop breaker: the same failure N times is not progress), or on a
  retry ceiling;
* never lets a failure escape as a success.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from herdr_team.mcd.events import MCDError
from herdr_team.mcd.lifecycle import Budget, Envelope

#: The same failure this many times in a row breaks the loop.
DOOM_REPEAT = 3


@dataclass
class Attempt:
    n: int
    fingerprint: str
    outcome: str          # ok | failed | error
    detail: str = ""
    spent: Dict[str, Any] = field(default_factory=dict)


@dataclass
class LoopResult:
    node: str
    outcome: str          # succeeded | failed | budget | doom | retries
    attempts: List[Attempt] = field(default_factory=list)

    @property
    def succeeded(self) -> bool:
        return self.outcome == "succeeded"


def run(envelope: Envelope, attempt_fn: Callable[[int, Optional[str]], Dict[str, Any]],
        max_retries: int = 6) -> LoopResult:
    """Drive the attempt function until a terminal outcome.

    ``attempt_fn(n, previous_fingerprint)`` returns one of:
    ``{"outcome": "ok", "digest": ...}``,
    ``{"outcome": "failed", "fingerprint": ..., "detail": ...}``,
    ``{"outcome": "error", "fingerprint": ..., "detail": ...}``;
    it may include ``{"spend": {"iterations", "wall_s", "tokens"}}``.
    """
    result = LoopResult(node=envelope.id, outcome="failed")
    repeats = 0
    previous_fp: Optional[str] = None
    for n in range(1, max_retries + 1):
        try:
            answer = attempt_fn(n, previous_fp) or {}
        except Exception as err:  # noqa: BLE001 - an attempt error is not a pass
            answer = {"outcome": "error", "fingerprint": type(err).__name__, "detail": str(err)[:300]}
        spend = answer.get("spend") if isinstance(answer.get("spend"), dict) else {}
        try:
            envelope.budget.spend(iterations=int(spend.get("iterations", 1)),
                                  wall_s=float(spend.get("wall_s", 0.0)),
                                  tokens=int(spend.get("tokens", 0)))
        except MCDError:
            result.attempts.append(Attempt(n=n, fingerprint=str(answer.get("fingerprint") or ""),
                                           outcome="budget", detail="the budget is spent"))
            result.outcome = "budget"
            return result
        outcome = str(answer.get("outcome") or "error")
        fingerprint = str(answer.get("fingerprint") or answer.get("digest") or outcome)
        result.attempts.append(Attempt(n=n, fingerprint=fingerprint, outcome=outcome,
                                       detail=str(answer.get("detail") or ""),
                                       spent={"iterations": envelope.budget.used_iterations,
                                              "wall_s": envelope.budget.used_wall_s,
                                              "tokens": envelope.budget.used_tokens}))
        if outcome == "ok":
            result.outcome = "succeeded"
            envelope.advance("working")
            envelope.advance("verified")
            return result
        if fingerprint == previous_fp:
            repeats += 1
        else:
            repeats = 1
        previous_fp = fingerprint
        if repeats >= DOOM_REPEAT:
            result.outcome = "doom"
            return result
    result.outcome = "retries"
    return result
