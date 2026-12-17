"""MCD L2 - verification with typed evidence (W-296).

The rule MCD-INV-13 states: *evidence before closure; error is not pass; review
and approval are independent of authorship where policy says so.*

So a verdict is one of three - ``PASS``, ``FAIL`` or ``ERROR`` - and only
``PASS`` closes a node. ``ERROR`` means "the check could not decide" and is
never a pass. A ``PASS`` needs at least one piece of evidence, each typed by
its method (instrument, command, review, human) and attributed. A review is
independent when the reviewer is not the same principal as the author.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from herdr_team.mcd.events import MCDError

PASS, FAIL, ERROR = "PASS", "FAIL", "ERROR"
VERDICTS = (PASS, FAIL, ERROR)
EVIDENCE_KINDS = ("instrument", "command", "review", "human")


@dataclass
class Evidence:
    kind: str
    detail: str
    by: str
    digest: Optional[str] = None

    def __post_init__(self) -> None:
        if self.kind not in EVIDENCE_KINDS:
            raise MCDError("mcd_bad_evidence", "{} is not an evidence kind".format(self.kind),
                           {"kind": self.kind, "known": list(EVIDENCE_KINDS)})
        if not str(self.detail or "").strip():
            raise MCDError("mcd_bad_evidence", "evidence says what it measured")


@dataclass
class Verdict:
    node: str
    verdict: str
    by: str
    evidence: List[Evidence] = field(default_factory=list)
    reason: str = ""
    independent_of: Optional[str] = None

    def __post_init__(self) -> None:
        if self.verdict not in VERDICTS:
            raise MCDError("mcd_bad_verdict", "{} is not a verdict".format(self.verdict))
        if self.verdict == PASS and not self.evidence:
            raise MCDError("mcd_no_evidence", "a PASS needs evidence", {"node": self.node})
        if self.verdict == FAIL and not str(self.reason or "").strip():
            raise MCDError("mcd_no_reason", "a FAIL says why", {"node": self.node})

    @property
    def closes(self) -> bool:
        """Only PASS closes; ERROR never does (error is not pass)."""
        return self.verdict == PASS


def require_independent_review(verdict: Verdict, author: str) -> Verdict:
    """A review verdict must come from a principal other than the author.

    Uses the principal rule (same terminal/principal or rename history = the
    same seat), not a name compare.
    """
    from herdr_team.operator_unblock import same_principal

    if any(e.kind == "review" for e in verdict.evidence):
        reviewer = {"name": verdict.by}
        writer = {"name": author}
        if verdict.by == author or same_principal(reviewer, writer):
            raise MCDError("mcd_self_review",
                           "{} reviewed its own work".format(verdict.by),
                           {"node": verdict.node, "author": author, "reviewer": verdict.by})
    return verdict


def summarize(verdicts: List[Verdict]) -> Dict[str, Any]:
    """The counts of a verdict set, so an ERROR cannot hide inside a total."""
    out: Dict[str, Any] = {v: 0 for v in VERDICTS}
    for verdict in verdicts:
        out[verdict.verdict] += 1
    out["closing"] = sum(1 for v in verdicts if v.closes)
    return out
