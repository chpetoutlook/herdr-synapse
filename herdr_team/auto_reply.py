"""Automated reply to a message addressed to the operator (extracted from daemon.py)."""
from __future__ import annotations

from typing import Dict, Any, Optional
import os


def post_auto_reply(team, rec: Dict[str, Any], layout, now: float,
                    lead: str = "team-lead") -> bool:
    """
    Post the automated reply to the sender of an operator-addressed message.

    It is written AS THE OPERATOR, on their explicit instruction (2026-12-10):
    the author is ``human`` with the ``schedule`` record-only origin -- the
    category the product already uses for machine-written operator records --
    and the origin names this automation (``schedule: auto-reply``,
    ``scheduled_by: synapse-daemon``) so the provenance stays discoverable.

    ``lead`` is the seat the sender is told to converge with.

    Returns True if successful, False otherwise.
    """
    seq = rec.get("seq")
    if not isinstance(seq, int):
        return False

    try:
        from herdr_team import identity as _identity
        from herdr_team import operator_unblock as _operator_unblock
        from herdr_team.cmd_board import board_append, build_record

        author = _identity.Author(
            _identity.AUTHOR_HUMAN, "human", _identity.VIA_SCHEDULE, True,
            origin={"via": _identity.VIA_SCHEDULE, "verified": True,
                    "schedule": "auto-reply", "scheduled_by": "synapse-daemon"})

        # Case-aware, item-specific, and never an approval it cannot give: a
        # reversible ask gets the delegation path, an irreversible one gets the
        # evidence required and says only the operator rules. See
        # ``operator_unblock.answer_text``.
        text = _operator_unblock.answer_text(rec, lead)

        record = build_record(
            author,
            [rec.get("from")],
            "answer",
            text,
            reply_to=seq,
            socket_path=os.fspath(
                getattr(layout, "socket_file", None)
                or getattr(layout, "socket", None)
            ),
        )
        board_append(team.paths, record)
        return True
    except Exception as err:
        return False


def log_auto_reply(team, seq: int, success: bool, err: Exception = None) -> None:
    """Log the auto-reply attempt."""
    if success:
        from herdr_team import daemon as _daemon
        _daemon._log("{}: auto-reply posted for #{}".format(
            team.name, seq))
    else:
        from herdr_team import daemon as _daemon
        _daemon._log("{}: auto-reply failed for #{}: {}".format(
            team.name, seq, err))
