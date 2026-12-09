"""Auto-reply logic for superuser - extracted to avoid string escaping issues in daemon.py"""
from __future__ import annotations

from typing import Dict, Any, Optional
import os
import dataclasses


def post_auto_reply(team, rec: Dict[str, Any], target: str, layout, now: float) -> bool:
    """
    Post an auto-reply from the superuser to the sender of a human-addressed message.
    
    Returns True if successful, False otherwise.
    """
    seq = rec.get("seq")
    if not isinstance(seq, int):
        return False
    
    try:
        from herdr_team.cmd_board import board_append, build_record, system_author
        
        author = system_author(layout)
        author = dataclasses.replace(author, name=target)  # post as the superuser
        
        text = (
            "AUTO-REPLY (superuser): your message #{} to the operator received.\n\n"
            "Per standing order, this matter must be resolved through "
            "**adversarial collaborative dialogue** between you and the team lead.\n\n"
            "NEXT STEP: you and the lead will run:\n"
            "  /process:adversarial-collaborative-dialogue \\\n"
            "    --target {} \\\n"
            "    --revision <current> \\\n"
            "    --mode targeted \\\n"
            "    --scope design \\\n"
            "    --participants synapse-leader,superuser \\\n"
            "    --evidence <locator-of-relevant-artifacts>\n\n"
            "The dialogue will produce a FINAL_DISPOSITION with explicit "
            "dissent preserved. If a material dispute remains after probes, "
            "it routes to /process:solution-path; if operator escalation is "
            "required, it routes to /process:adjudicate.\n\n"
            "Do not wait for the operator -- the operator is the escalator, "
            "not the queue. Converge with the lead and post the disposition "
            "back here."
        ).format(seq, rec.get("seq", "this-issue"))
        
        record = build_record(
            author, 
            [rec.get("from")], 
            "answer", 
            text,
            reply_to=seq, 
            socket_path=os.fspath(layout.socket)
        )
        board_append(team.paths, record)
        return True
    except Exception as err:
        return False


def log_auto_reply(team, seq: int, target: str, success: bool, err: Exception = None) -> None:
    """Log the auto-reply attempt."""
    if success:
        from herdr_team import daemon as _daemon
        _daemon._log("{}: auto-reply posted for #{} from superuser {}".format(
            team.name, seq, target))
    else:
        from herdr_team import daemon as _daemon
        _daemon._log("{}: auto-reply failed for #{}: {}".format(
            team.name, seq, err))
