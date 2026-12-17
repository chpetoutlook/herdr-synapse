"""``queue``: the per-team prompt queue's command surface (Prompt Queue P0-P4).

The queue itself - ordering, the per-member in-flight cap, idempotency, expiry -
lives in :mod:`herdr_team.prompt_queue` over the JSONL store
(:mod:`herdr_team.prompt_queue_jsonl`). This module is the thin, audited edge:
it resolves the team and the calling member, applies the authority rules the
board already uses, and prints one JSON object per verb.

Who may do what (C-AUTH-05, mirroring ``board``):

* any member may ``submit`` a prompt (for itself or a teammate) and read
  ``status`` / ``list``;
* the item's own member may ``cancel`` it, and may ``promote``/``reassign`` an
  item aimed at itself;
* a manager (or the operator, an operator delegation, a superuser) may
  ``cancel``/``promote``/``reassign``/``retry`` any item, and may
  ``pause``/``resume``/``drain``/``archive`` the queue.

``submit --member team:<other>`` (C-AUTH-03) requires an active link and the
same authority a linked board post needs - the sending team's manager, the
operator, a delegation, or a superuser. The prompt is then written into the
*other* team's queue, aimed at that team's manager; it is never stored in this
team's queue under a foreign member name.

Every verb honours the global ``--json`` flag and the queue's own exit codes:
0 ok, 1 refused, 2 usage, 3 not a member / no authority.
"""
from __future__ import annotations

import argparse
import json
from typing import Any, Dict, List, Optional, Tuple

from herdr_team import links as _links
from herdr_team import prompt_queue_jsonl as S
from herdr_team.cli import Command, add_global_arguments, emit
from herdr_team.cmd_board import _open_team, agent_members, load_doc, member_or_raise
from herdr_team.errors import EXIT_REFUSED, HerdrTeamError, UsageError
from herdr_team.identity import Author, audit
from herdr_team.prompt_queue import KINDS, PromptQueue, new_batch_id
from herdr_team.queue_archive import archive_config, inspect_dlq, transition_stream
from herdr_team.queue_delivery import queue_for
from herdr_team.queue_webhook import QueueWebhook, webhook_config

MAX_PROMPT_CHARS = 8000


# --------------------------------------------------------------------------
# helpers


def _queue_for(team_paths: Any, doc: Dict[str, Any]) -> PromptQueue:
    """A team's queue with its own ``[queue]`` supervisor config applied.

    One definition of "the team's queue config" - the daemon's
    :func:`herdr_team.queue_delivery.queue_for` - so a prompt submitted here is
    delivered under the same lease/TTL/retry values.
    """
    return queue_for(team_paths, doc)


def _queue(args: argparse.Namespace, doc: Dict[str, Any]) -> PromptQueue:
    """The calling team's queue."""
    return _queue_for(args._queue_team, doc)


def _is_manager(doc: Dict[str, Any], author: Author) -> bool:
    """The operator, an operator delegate and a superuser always manage; an agent manages when it holds the flag."""
    if author.is_human:
        return True
    if author.operator or author.superuser:
        return True
    if not author.is_member:
        return False
    for member in agent_members(doc):
        if member.get("name") == author.name:
            return bool(member.get("manager"))
    return False


def _require_owner_or_manager(doc: Dict[str, Any], author: Author, item: Dict[str, Any], verb: str) -> None:
    if _is_manager(doc, author):
        return
    # A member may act on an item aimed at it, or one it submitted (origin == name).
    if author.is_member and (item.get("member") == author.name or item.get("origin") == author.name):
        return
    raise HerdrTeamError(
        "queue_not_authorized",
        "{} on item {} needs its member, a manager, or the operator".format(verb, item["id"]),
        EXIT_REFUSED,
        {"item": item["id"], "member": item.get("member"), "author": author.name},
    )


def _prompt_text(args: argparse.Namespace) -> str:
    if getattr(args, "prompt_file", None):
        try:
            with open(args.prompt_file, "rb") as fh:
                text = fh.read().decode("utf-8")
        except OSError as exc:
            raise HerdrTeamError("prompt_file_unreadable", "cannot read {}: {}".format(args.prompt_file, exc), EXIT_REFUSED)
        except UnicodeDecodeError as exc:
            raise HerdrTeamError("prompt_file_encoding", "{} is not UTF-8: {}".format(args.prompt_file, exc), EXIT_REFUSED)
    else:
        text = getattr(args, "prompt", None) or ""
    text = text.strip()
    if not text:
        raise UsageError("a prompt is required (pass it on the command line or with --prompt-file)")
    if len(text) > MAX_PROMPT_CHARS:
        raise HerdrTeamError("text_too_long", "prompt is {} characters; keep it under {}".format(len(text), MAX_PROMPT_CHARS), EXIT_REFUSED)
    return text


def _target(args: argparse.Namespace, author: Author, doc: Dict[str, Any], team_name: str,
            layout: Any = None) -> Tuple[Optional[str], Optional[str]]:
    """Resolve ``--member`` to ``(member, other_team)``.

    ``member`` is a seat in this team (``None`` means open to any member, or the
    caller's own seat when it is a member). ``other_team`` is set only for a
    ``team:<name>`` target, and only after the link and its authority are
    checked: the prompt then goes into *that* team's queue, never into this one
    under a foreign member name (C-AUTH-03 - no silent cross-team routing).
    """
    name = getattr(args, "member", None)
    if not name:
        return (author.name if author.is_member else None), None
    if _links.is_team_recipient(name):
        other = _links.team_of_recipient(name)
        if other == team_name:
            raise HerdrTeamError("team_self_target", "team:{} is this team; name a member instead".format(other), EXIT_REFUSED)
        if layout is None:
            raise HerdrTeamError("cross_team_not_linked", "prompting team:{} needs an active link".format(other), EXIT_REFUSED, {"teams": [team_name, other]})
        _link, mine, _theirs = _links.require_endpoint(layout.session, team_name, other)
        # Same rule as a board post across a link: every verified member may
        # speak across an active link by default (operator decision 2026-12-11);
        # the prompt lands in the other team's queue aimed at its manager. The
        # operator, an operator delegation and a superuser always may.
        privileged = author.is_human or author.operator or author.superuser
        if not (privileged or author.is_member):
            raise HerdrTeamError("queue_not_authorized",
                                 "only a member of {} speaks for it across a link; ask one to relay".format(team_name),
                                 EXIT_REFUSED, {"managers": mine, "other": other, "author": author.name})
        return None, other
    member_or_raise(doc, name, team_name)
    return name, None


def _item_or_404(q: PromptQueue, args: argparse.Namespace) -> Dict[str, Any]:
    item = q.get(int(args.id))
    if item is None:
        from herdr_team.errors import EXIT_UNREACHABLE
        raise HerdrTeamError("queue_item_unknown", "no queue item with id {}".format(args.id), EXIT_UNREACHABLE, {"id": args.id})
    return item


# --------------------------------------------------------------------------
# verbs


def _submit(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    args._queue_team = team
    member, other = _target(args, author, doc, team_name, layout)
    if other is not None:
        return _submit_across_link(args, layout, author, team_name, other)
    q = _queue(args, doc)
    item = q.enqueue(
        _prompt_text(args),
        priority=args.priority,
        target_member=member,
        session=getattr(args, "queue_session", None) or None,
        interrupt=getattr(args, "interrupt", False),
        requires_ack=not getattr(args, "no_ack", False),
        ttl_s=getattr(args, "ttl", None),
        correlation_id=getattr(args, "correlation", None),
        batch_id=getattr(args, "batch_id", None),
        kind=getattr(args, "kind", "prompt"),
        origin=author.name,
        metadata={"tags": list(getattr(args, "tag", []) or [])},
    )
    audit(layout, team_name, "queue_submit", author, {"id": item["id"], "member": item.get("member"), "priority": item.get("priority")})
    return emit(args, item, "#{} queued for {} (priority {})".format(item["id"], item.get("member") or "anyone", item["priority"]))


def _submit_across_link(args: argparse.Namespace, layout: Any, author: Author, team_name: str, other: str) -> int:
    """Put the prompt in the *linked* team's queue, aimed at that team's manager.

    The link is already checked by ``_target``. The item's ``origin`` is
    ``team:<this team>``, so the remote queue's status shows who spoke, and the
    audit line lands on both the requesting team and the receiving one.
    """
    other_paths = layout.team(other)
    other_doc = load_doc(other_paths)
    manager = _links.manager_of(layout.session, other)
    if manager is None:
        raise HerdrTeamError("link_no_manager", "{} has no manager, so the link is paused".format(other), EXIT_REFUSED, {"team": other})
    item = _queue_for(other_paths, other_doc).enqueue(
        _prompt_text(args),
        priority=args.priority,
        target_member=manager,
        session=getattr(args, "queue_session", None) or None,
        interrupt=getattr(args, "interrupt", False),
        requires_ack=not getattr(args, "no_ack", False),
        ttl_s=getattr(args, "ttl", None),
        correlation_id=getattr(args, "correlation", None),
        batch_id=getattr(args, "batch_id", None),
        kind=getattr(args, "kind", "prompt"),
        origin=_links.TEAM_PREFIX + team_name,
        metadata={"tags": list(getattr(args, "tag", []) or []), "link_from": team_name},
    )
    audit(layout, team_name, "queue_submit_link", author, {"id": item["id"], "other": other, "manager": manager})
    audit(layout, other, "queue_submit_link", author, {"id": item["id"], "from_team": team_name, "manager": manager})
    return emit(args, item, "#{} queued in {} for {} (linked)".format(item["id"], other, manager))


def _submit_batch(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    args._queue_team = team
    q = _queue(args, doc)
    try:
        with open(args.prompts_file, "rb") as fh:
            raw = fh.read().decode("utf-8")
    except OSError as exc:
        raise HerdrTeamError("prompt_file_unreadable", "cannot read {}: {}".format(args.prompts_file, exc), EXIT_REFUSED)
    try:
        prompts = json.loads(raw)
    except ValueError as exc:
        raise HerdrTeamError("prompts_file_invalid", "--prompts-file must be a JSON array of strings: {}".format(exc), EXIT_REFUSED)
    if not isinstance(prompts, list) or not all(isinstance(p, str) for p in prompts):
        raise HerdrTeamError("prompts_file_invalid", "--prompts-file must be a JSON array of strings", EXIT_REFUSED)

    batch_id = getattr(args, "batch_id", None) or new_batch_id()
    target, other = _target(args, author, doc, team_name, layout)
    if other is not None:
        raise HerdrTeamError("batch_across_link_unsupported",
                             "submit-batch to another team is not supported; submit the prompts to {} one at a time".format(other),
                             EXIT_REFUSED, {"other": other})
    out: List[Dict[str, Any]] = []
    for index, prompt in enumerate(prompts):
        out.append(q.enqueue(
            prompt.strip(),
            priority=args.priority,
            target_member=target,
            session=getattr(args, "queue_session", None) or None,
            interrupt=getattr(args, "interrupt", False),
            requires_ack=not getattr(args, "no_ack", False),
            ttl_s=getattr(args, "ttl", None),
            correlation_id="{}:{}".format(batch_id, index),
            batch_id=batch_id,
            origin=author.name,
        ))
    audit(layout, team_name, "queue_submit_batch", author, {"batch_id": batch_id, "count": len(out)})
    return emit(args, {"batch_id": batch_id, "items": out}, "{} prompts queued in batch {}".format(len(out), batch_id))


def _test_webhook(args: argparse.Namespace) -> int:
    """Deliver one synthetic event to the team's webhook endpoint (manager/operator).

    Synchronous by design: the verb exists to tell the operator whether the
    endpoint answers, which the background delivery path cannot report.
    """
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    if not _is_manager(doc, author):
        raise HerdrTeamError("queue_not_authorized", "test-webhook needs a manager or the operator", EXIT_REFUSED)
    result = QueueWebhook().send_test(team_name, doc)
    audit(layout, team_name, "queue_test_webhook", author, {"sent": result.get("sent", False)})
    if not result.get("sent"):
        raise HerdrTeamError("webhook_failed", "webhook not delivered: {}".format(result.get("error")), EXIT_REFUSED,
                             {"webhook_url": webhook_config(doc)["webhook_url"]})
    return emit(args, result, "webhook delivered")


def _status(args: argparse.Namespace) -> int:
    _layout, _api, author, team_name, team, doc = _open_team(args, require_server=False)
    args._queue_team = team
    q = _queue(args, doc)
    session = getattr(args, "queue_session", None) or S.DEFAULT_SESSION
    q.session = session
    payload = q.status(member=getattr(args, "member", None))
    if not getattr(args, "show_original_priority", False):
        payload.pop("by_original_priority", None)
    if getattr(args, "dlq", False):
        payload["dlq"] = inspect_dlq(team, session=session)
    if getattr(args, "transitions", None) is not None:
        payload["transitions"] = transition_stream(team, limit=args.transitions)
    if getattr(args, "verbose", False):
        payload["items"] = q.list(limit=50)
    return emit(args, payload, "queue {}: {} pending, {} in flight, {} delivered, {} dead".format(
        team_name, payload["pending"], payload["in_flight"], payload["delivered"], payload["dead_letter"]))


def _history(args: argparse.Namespace) -> int:
    """The transition stream: one numbered line per queue state change (C-OBS-03)."""
    _layout, _api, author, team_name, team, doc = _open_team(args, require_server=False)
    events = transition_stream(
        team,
        since_seq=getattr(args, "since_seq", 0) or 0,
        item_id=getattr(args, "id", None),
        op=getattr(args, "op", None),
        limit=getattr(args, "limit", 100),
    )
    return emit(args, {"events": events}, "{} transition(s)".format(len(events)))


def _list(args: argparse.Namespace) -> int:
    _layout, _api, author, team_name, team, doc = _open_team(args, require_server=False)
    args._queue_team = team
    q = _queue(args, doc)
    items = q.list(
        status=getattr(args, "status", None),
        member=getattr(args, "member", None),
        session=getattr(args, "queue_session", None) or None,
        batch_id=getattr(args, "batch_id", None),
        include_archived=getattr(args, "all", False),
        limit=getattr(args, "limit", 100),
    )
    return emit(args, {"items": items}, "{} item(s)".format(len(items)))


def _cancel(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    args._queue_team = team
    q = _queue(args, doc)
    item = _item_or_404(q, args)
    _require_owner_or_manager(doc, author, item, "cancel")
    reason = getattr(args, "reason", None) or "operator withdrew it"
    out = q.cancel(item["id"], reason)
    audit(layout, team_name, "queue_cancel", author, {"id": out["id"], "reason": reason})
    return emit(args, out, "#{} cancelled: {}".format(out["id"], reason))


def _reassign(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    args._queue_team = team
    q = _queue(args, doc)
    item = _item_or_404(q, args)
    _require_owner_or_manager(doc, author, item, "reassign")
    to_member = getattr(args, "member", None)
    if not to_member:
        raise UsageError("queue reassign needs --member")
    member_or_raise(doc, to_member, team_name)
    out = q.reassign(item["id"], item.get("member"), to_member)
    audit(layout, team_name, "queue_reassign", author, {"id": out["id"], "member": to_member})
    return emit(args, out, "#{} reassigned to {}".format(out["id"], to_member))


def _promote(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    args._queue_team = team
    q = _queue(args, doc)
    item = _item_or_404(q, args)
    _require_owner_or_manager(doc, author, item, "promote")
    out = q.promote(item["id"], args.priority)
    audit(layout, team_name, "queue_promote", author, {"id": out["id"], "priority": out["priority"]})
    return emit(args, out, "#{} priority -> {}".format(out["id"], out["priority"]))


def _retry(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    args._queue_team = team
    q = _queue(args, doc)
    item = _item_or_404(q, args)
    if not _is_manager(doc, author):
        raise HerdrTeamError("queue_not_authorized", "queue retry needs a manager or the operator", EXIT_REFUSED)
    out = q.retry(item["id"])
    audit(layout, team_name, "queue_retry", author, {"id": out["id"]})
    return emit(args, out, "#{} re-opened (attempts reset)".format(out["id"]))


def _pause(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    args._queue_team = team
    if not _is_manager(doc, author):
        raise HerdrTeamError("queue_not_authorized", "queue pause needs a manager or the operator", EXIT_REFUSED)
    _queue(args, doc).pause()
    audit(layout, team_name, "queue_pause", author, {})
    return emit(args, {"team": team_name, "paused": True}, "queue paused")


def _resume(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    args._queue_team = team
    if not _is_manager(doc, author):
        raise HerdrTeamError("queue_not_authorized", "queue resume needs a manager or the operator", EXIT_REFUSED)
    _queue(args, doc).resume()
    audit(layout, team_name, "queue_resume", author, {})
    return emit(args, {"team": team_name, "paused": False}, "queue resumed")


def _drain(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    args._queue_team = team
    if not _is_manager(doc, author):
        raise HerdrTeamError("queue_not_authorized", "queue drain needs a manager or the operator", EXIT_REFUSED)
    q = _queue(args, doc)
    want = getattr(args, "status", None)
    moved = 0
    for item in q.list(include_archived=False, limit=10000):
        if want and item["status"] != want:
            continue
        q.dead_letter(item["id"], "drained")
        moved += 1
    audit(layout, team_name, "queue_drain", author, {"moved": moved, "status": want})
    return emit(args, {"moved": moved}, "{} item(s) drained".format(moved))


def _archive(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    args._queue_team = team
    if not _is_manager(doc, author):
        raise HerdrTeamError("queue_not_authorized", "queue archive needs a manager or the operator", EXIT_REFUSED)
    days = getattr(args, "older_than", None)
    if days is None:
        days = archive_config(doc)["completed_ttl_days"]
    if int(days) <= 0:
        # 0 = keep completed items forever (InterfaceSpec §9); archiving "0 days
        # old" would mean "everything", which is the opposite of that setting.
        return emit(args, {"archived": 0, "completed_ttl_days": 0},
                    "retention is forever (completed_ttl_days = 0): nothing archived")
    n = _queue(args, doc).archive(older_than_days=int(days))
    audit(layout, team_name, "queue_archive", author, {"archived": n, "older_than_days": int(days)})
    return emit(args, {"archived": n, "older_than_days": int(days), "completed_ttl_days": int(days)},
                "{} item(s) archived".format(n))


# --------------------------------------------------------------------------
# argument wiring


def _add_queue_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="queue_action", metavar="<action>")

    def _p(name: str, help_text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        add_global_arguments(p, nested=True)
        return p

    def _session(p: argparse.ArgumentParser) -> None:
        p.add_argument("--queue-session", metavar="NAME", help="queue session to file under (default: default)")

    p = _p("submit", "queue a prompt for a member (the daemon delivers it when the member is idle)")
    p.add_argument("prompt", nargs="?", help="the prompt text (omit with --prompt-file)")
    p.add_argument("--prompt-file", metavar="PATH", help="read the prompt from a UTF-8 file instead of the argument")
    p.add_argument("--priority", type=int, default=5, help="0 (least urgent) .. 9 (most urgent); default 5")
    p.add_argument("--member", metavar="NAME", help="target member (default: yourself)")
    _session(p)
    p.add_argument("--interrupt", action="store_true", help="allow delivery mid-turn (default: wait for idle)")
    p.add_argument("--no-ack", dest="no_ack", action="store_true", help="fire-and-forget: do not wait for completion")
    p.add_argument("--ttl", type=int, metavar="SECONDS", help="dead-letter this prompt if still pending after SECONDS")
    p.add_argument("--correlation", metavar="KEY", help="idempotency key: a second submit with the same key is a no-op")
    p.add_argument("--batch-id", metavar="ID", help="group this prompt with others (metadata only)")
    p.add_argument("--kind", choices=KINDS, default="prompt", help="prompt kind (default: prompt)")
    p.add_argument("--tag", action="append", metavar="TAG", help="free-form tag (repeatable)")

    p = _p("submit-batch", "queue many prompts from a JSON array file, sharing one batch id")
    p.add_argument("--prompts-file", metavar="PATH", required=True, help="a JSON array of prompt strings")
    p.add_argument("--priority", type=int, default=5)
    p.add_argument("--member", metavar="NAME", help="target member (default: yourself)")
    _session(p)
    p.add_argument("--interrupt", action="store_true")
    p.add_argument("--no-ack", dest="no_ack", action="store_true")
    p.add_argument("--ttl", type=int, metavar="SECONDS")
    p.add_argument("--batch-id", metavar="ID", help="batch id (default: generated)")

    p = _p("status", "queue depth, in-flight, dead letters, ages")
    p.add_argument("--member", metavar="NAME", help="restrict to one member")
    _session(p)
    p.add_argument("--verbose", action="store_true", help="include the first 50 items")
    p.add_argument("--show-original-priority", dest="show_original_priority", action="store_true",
                   help="include the original-priority breakdown (aging visibility)")
    p.add_argument("--dlq", action="store_true", help="include the dead-letter queue (items and reasons)")
    p.add_argument("--transitions", type=int, metavar="N",
                   help="include the first N transitions from the queue log")

    p = _p("history", "the queue transition log: one numbered event per state change")
    p.add_argument("--since-seq", dest="since_seq", type=int, default=0, metavar="SEQ",
                   help="only transitions after this log line (paging cursor)")
    p.add_argument("--id", type=int, help="only this item's transitions")
    p.add_argument("--op", choices=S.OPS, help="only this kind of transition")
    p.add_argument("--limit", type=int, default=100)

    p = _p("list", "list queue items")
    p.add_argument("--status", choices=S.STATUSES, help="filter by status")
    p.add_argument("--member", metavar="NAME")
    _session(p)
    p.add_argument("--batch-id", metavar="ID")
    p.add_argument("--all", action="store_true", help="include archived items")
    p.add_argument("--limit", type=int, default=100)

    p = _p("cancel", "cancel an item (its member, a manager, or the operator)")
    p.add_argument("id", type=int)
    p.add_argument("--reason", metavar="TEXT", help="why it is cancelled (recorded on the item)")

    p = _p("reassign", "move a pending item to another member")
    p.add_argument("id", type=int)
    p.add_argument("--member", metavar="NAME", required=True, help="the new member")

    p = _p("promote", "raise a pending item's priority")
    p.add_argument("id", type=int)
    p.add_argument("--priority", type=int, required=True, help="new priority (0 least urgent .. 9 most urgent)")

    p = _p("retry", "re-open a dead-lettered item for another attempt (manager/operator)")
    p.add_argument("id", type=int)

    p = _p("pause", "stop the queue serving new items (manager/operator)")
    p = _p("resume", "resume a paused queue (manager/operator)")

    p = _p("drain", "dead-letter outstanding items (manager/operator)")
    p.add_argument("--status", choices=S.STATUSES, help="only drain items in this status")

    p = _p("test-webhook", "deliver one synthetic event to the team's webhook (manager/operator)")

    p = _p("archive", "move old completed items to the archive (manager/operator)")
    p.add_argument("--older-than", dest="older_than", type=int, metavar="DAYS",
                   help="archive items completed more than DAYS ago (default: the team's completed_ttl_days, else 30)")


_ACTIONS = {
    "submit": _submit,
    "submit-batch": _submit_batch,
    "status": _status,
    "history": _history,
    "list": _list,
    "cancel": _cancel,
    "reassign": _reassign,
    "promote": _promote,
    "retry": _retry,
    "pause": _pause,
    "resume": _resume,
    "drain": _drain,
    "archive": _archive,
    "test-webhook": _test_webhook,
}


def _run_queue(args: argparse.Namespace) -> int:
    action = getattr(args, "queue_action", None) or "status"
    return _ACTIONS[action](args)


COMMANDS = [
    Command("queue", "prompt queue: submit, inspect, cancel (daemon delivers in order)", _add_queue_arguments, _run_queue),
]
