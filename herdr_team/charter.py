"""Team charter and per-member role briefs (plan 5.5, section 1.1).

The charter is the one piece of board-adjacent text that carries operator
authority. Human only: an agent pane, a hook, or ``--as human`` gets
``author_mismatch`` (audited). Text <= 2000 chars after sanitization plus
``refs``; over-length text is refused with a hint to ``--charter-file``,
which is copied into the team dir as ``charter.md`` and referenced. Every
write bumps ``charter.seq``, appends a ``system`` record ``charter_updated``
addressed to ``all`` with the new text, and nudges every member only with
``--urgent`` (the record's ``urgent`` flag is what the daemon reads).

Role briefs: one sentence or a short paragraph per member, delivered in
that member's briefing (first 300 chars) and by ``me``. Changes retain the
operator gate. Initial staffing Missions are manager-assigned work, never
operator Rules or an operator-authority grant.

``charter_seq_acked`` per member is recorded by ``ack`` (``ack_charter``)
and read by ``who`` to show ``charter: stale``.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from herdr_team import sanitize as _sanitize
from herdr_team import store
from herdr_team.errors import EXIT_REFUSED, HerdrTeamError
from herdr_team.identity import Author, audit, authority_refusal, CROSS_TEAM_CHARTER_TEAMS
from herdr_team.paths import Layout, TeamPaths, canonicalize, check_not_symlink, ensure_team_dirs
from herdr_team import instructions_doc as _doc
from herdr_team import roster as _roster
from herdr_team import workdir as _workdir

#: The operative charter text cap. Raised from 2000 (2026-12-17) because the
#: operator's standing rules must ride every charter and the busiest ones were
#: already at the old limit -- an append past it was silently truncated away.
MAX_CHARTER_CHARS = 4000
HEADLINE_CHARS = 120
MAX_BRIEF_CHARS = 300
MAX_BRIEF_TOTAL_CHARS = 2000
CHARTER_FILE_NAME = "charter.md"
MAX_CHARTER_FILE_BYTES = 1024 * 1024


@dataclass
class Charter:
    seq: int
    text: str
    refs: List[str] = field(default_factory=list)
    updated_at: Optional[str] = None
    updated_by: str = "human"

    def headline(self, max_chars: int = HEADLINE_CHARS) -> str:
        return headline_of(self.text, max_chars)

    def to_json(self) -> Dict[str, Any]:
        return {"seq": int(self.seq), "text": self.text, "refs": list(self.refs), "updated_at": self.updated_at, "updated_by": self.updated_by}

    @classmethod
    def from_json(cls, obj: Optional[Dict[str, Any]]) -> Optional["Charter"]:
        if not isinstance(obj, dict) or obj.get("seq") is None:
            return None
        try:
            seq = int(obj.get("seq") or 0)
        except (TypeError, ValueError):
            return None
        refs = [str(r) for r in (obj.get("refs") or []) if isinstance(r, str)]
        return cls(seq=seq, text=str(obj.get("text") or ""), refs=refs, updated_at=obj.get("updated_at"), updated_by=str(obj.get("updated_by") or "human"))


# --------------------------------------------------------------------------
# text helpers


def sanitize(text: str, max_len: int, code: str = "text_too_long") -> str:
    """The board sanitizer (``sanitize.sanitize_text``); ``code`` replaces ``text_too_long`` on overflow."""
    if not isinstance(text, str):
        raise HerdrTeamError("invalid_utf8", "text must be a string", EXIT_REFUSED)
    try:
        cleaned = _sanitize.sanitize_text(text, max_len=max_len)
    except HerdrTeamError as err:
        if err.code == "text_too_long" and code != "text_too_long":
            raise HerdrTeamError(code, err.message, EXIT_REFUSED, err.details)
        raise
    return cleaned.strip()


def headline_of(text: str, max_chars: int = HEADLINE_CHARS) -> str:
    """First non-empty line, collapsed whitespace, cut to ``max_chars`` with an ellipsis."""
    for line in (text or "").splitlines():
        candidate = " ".join(line.split())
        if candidate:
            if len(candidate) > max_chars:
                return candidate[: max(1, max_chars - 1)].rstrip() + "…"
            return candidate
    return ""


def require_human(layout: Layout, team: str, author: Author, action: str) -> None:
    """Charter, rules and instructions writes carry the operator's authority.

    The operator passes, and so does a member the operator has explicitly
    delegated to (``herdr-synapse operator grant``), which is what lets an agent
    build and run a team end to end. A delegated write is audited as one, so
    the trail says who really typed it. Everything else is
    ``author_mismatch``, also audited.
    """
    # ``trusted_human``, not ``is_human``: the name alone was what a forged
    # entrypoint variable used to satisfy (review, 2026-09-08).
    if author.trusted_human:
        return
    if getattr(author, "operator", False):
        audit(layout, team, "operator_action", author, {"action": action, "resolved": author.name, "via": author.via})
        return
    if getattr(author, "superuser", False):
        audit(layout, team, "superuser_action", author, {"action": action, "resolved": author.name, "via": author.via})
        return
    origin = getattr(author, "origin", {}) or {}
    if origin.get("cross_team_charter") and getattr(author, "team", None) in CROSS_TEAM_CHARTER_TEAMS:
        # Operator directive 2026-12-14: a member of an authorized team may rewrite
        # any team's charter. Recorded as a cross-team act naming the seat's own team;
        # it grants nothing outside this one charter write.
        audit(layout, team, "cross_team_charter", author,
              {"action": action, "resolved": author.name, "via": author.via, "own_team": author.team})
        return
    # W-309: the standing policy record, after every human check above. A charter
    # action is a safety action, so this can only add the audit, never lift it.
    from herdr_team import policy_authorization as _policy
    from herdr_team.paths import Layout as _Layout  # noqa: F401 - documented dependency

    team_paths = layout.team(team) if team else None
    record = _policy.active(team_paths, "charter " + action) if team_paths is not None else None
    if record is not None:
        audit(layout, team, "policy_authorized", author,
              {"action": "charter " + action, "authorization": record.get("id"),
               "seats": [s.get("name") for s in record.get("seats") or []]})
        return
    audit(layout, team, "author_mismatch", author, {"action": action, "resolved": author.name, "via": author.via})
    raise HerdrTeamError(
        "author_mismatch",
        authority_refusal(action, author),
        EXIT_REFUSED,
        {"action": action, "author": author.name, "via": author.via, "pane_id": author.pane_id},
    )


# --------------------------------------------------------------------------
# reads


def get_charter(layout: Layout, team: str) -> Optional[Charter]:
    doc = _roster.load_team(layout.team(team))
    return Charter.from_json(doc.charter)


def charter_history(layout: Layout, team: str) -> List[Dict[str, Any]]:
    """The ``charter_updated`` board records, oldest first."""
    out: List[Dict[str, Any]] = []
    for record in _roster.read_board_records(layout.team(team), event="charter_updated"):
        charter = record.get("charter") if isinstance(record.get("charter"), dict) else {}
        out.append({
            "seq": record.get("seq"),
            "ts": record.get("ts"),
            "charter_seq": charter.get("seq"),
            "text": charter.get("text") if charter.get("text") is not None else record.get("text"),
            "refs": list(charter.get("refs") or record.get("refs") or []),
            "urgent": bool(record.get("urgent")),
            "updated_by": charter.get("updated_by") or "human",
        })
    return out


# --------------------------------------------------------------------------
# refs


def roster_roots(layout: Layout, team: str) -> List[Path]:
    """The team dir plus every member's cwd (the places a ref may point into)."""
    team_paths = layout.team(team)
    roots = [canonicalize(team_paths.root)]
    try:
        doc = _roster.load_team(team_paths)
    except HerdrTeamError:
        return roots
    for member in doc.members:
        if member.cwd:
            root = canonicalize(member.cwd)
            if root not in roots:
                roots.append(root)
    return roots


def _under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def safe_roots(roots: List[Path], env: Optional[Dict[str, str]] = None) -> List[Path]:
    """Drop roots that would open the whole home directory or the filesystem (register: cwd may be HOME after a restart)."""
    home: Optional[Path] = None
    value = (env or {}).get("HOME")
    if value:
        try:
            home = canonicalize(value)
        except Exception:  # noqa: BLE001 - a broken HOME only disables the check
            home = None
    out: List[Path] = []
    for root in roots:
        if root == Path(root.anchor):
            continue
        if home is not None and (root == home or _under(home, root)):
            continue
        out.append(root)
    return out


def _hidden_under(path: Path, root: Path) -> bool:
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    return any(part.startswith(".") for part in relative.parts)


def validate_refs(layout: Layout, team: str, refs: List[str], env: Optional[Dict[str, str]] = None) -> List[str]:
    """Refs must exist and live under the team dir or a roster root; returned normalized.

    A ref inside the team dir is returned relative to it (``charter.md``,
    ``payloads/42-diff.md``); one under a member's cwd stays absolute. A
    member cwd equal to HOME (a restart leaves it there) is not a root, and
    a ref under a dot-directory of a root (``.ssh``, ``.aws``, ``.config``)
    is refused at post time as well as at ``show --cat`` time.
    """
    team_paths = layout.team(team)
    team_root = canonicalize(team_paths.root)
    roots = safe_roots(roster_roots(layout, team), env)
    # ``.herdr-synapse/`` is a dot-directory the plugin itself created, and
    # ``artifacts/`` inside it is where members are told to put work products.
    # Refusing it would make the folder useless for the one thing it is for.
    # Decided on the *resolved* path: ``check_not_symlink`` lstats only the
    # final component, so an intermediate symlink could otherwise point out.
    project_dir = _workdir.project_dir_of(_roster.load_team(team_paths).to_json())
    out: List[str] = []
    for ref in refs:
        if not isinstance(ref, str) or not ref.strip():
            raise HerdrTeamError("ref_invalid", "empty ref", EXIT_REFUSED, {"ref": ref})
        raw = Path(os.path.expanduser(ref))
        if not raw.is_absolute():
            raw = team_paths.root / raw
        check_not_symlink(raw)
        resolved = canonicalize(raw)
        if not resolved.is_file():
            raise HerdrTeamError("ref_invalid", "ref does not exist or is not a file: {}".format(ref), EXIT_REFUSED, {"ref": ref, "path": os.fspath(resolved)})
        root = next((r for r in roots if _under(resolved, r)), None)
        if root is None:
            raise HerdrTeamError("ref_invalid", "ref must live under the team dir or a member's cwd: {}".format(ref), EXIT_REFUSED, {"ref": ref, "roots": [os.fspath(r) for r in roots]})
        if _hidden_under(resolved, root) and not _workdir.is_inside(resolved, project_dir):
            raise HerdrTeamError("ref_invalid", "ref sits under a dot-directory (.ssh, .aws, .config ...): {}".format(ref), EXIT_REFUSED, {"ref": ref, "root": os.fspath(root)})
        if _under(resolved, team_root):
            normalized = os.fspath(resolved.relative_to(team_root))
        else:
            normalized = os.fspath(resolved)
        if normalized not in out:
            out.append(normalized)
    return out


def _copy_charter_file(team_paths: TeamPaths, file_path: str) -> str:
    source = Path(os.path.expanduser(file_path))
    check_not_symlink(source)
    try:
        st = os.stat(source)
    except OSError as err:
        raise HerdrTeamError("ref_invalid", "cannot read {}: {}".format(file_path, err), EXIT_REFUSED, {"path": file_path})
    if st.st_size > MAX_CHARTER_FILE_BYTES:
        raise HerdrTeamError("charter_too_long", "charter file exceeds {} bytes".format(MAX_CHARTER_FILE_BYTES), EXIT_REFUSED, {"path": file_path, "bytes": st.st_size})
    data = source.read_bytes()
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        raise HerdrTeamError("invalid_utf8", "charter file is not valid UTF-8", EXIT_REFUSED, {"path": file_path})
    ensure_team_dirs(team_paths)
    store.atomic_write(team_paths.charter_md, data)
    return data.decode("utf-8")


# --------------------------------------------------------------------------
# writes


def charter_updated_record_fields(charter: Charter, urgent: bool) -> Dict[str, Any]:
    """The extra fields of the ``charter_updated`` system record (text carries the charter)."""
    return {"urgent": bool(urgent), "refs": list(charter.refs), "charter": charter.to_json()}


def set_charter(layout: Layout, team: str, author: Author, text: Optional[str], file_path: Optional[str], refs: List[str], urgent: bool = False) -> Charter:
    """Validate authority and length, copy a file to ``charter.md``, bump seq, append ``charter_updated``."""
    require_human(layout, team, author, "charter set")
    team_paths = layout.team(team)
    _roster.load_team(team_paths)  # team_not_found before any write
    extra_refs = list(refs or [])
    if text is None and file_path is None:
        raise HerdrTeamError("usage", "charter set needs text or --file", 2)
    if text is not None and file_path is not None:
        raise HerdrTeamError("usage", "pass either text or --file, not both", 2)
    if file_path is not None:
        full = _copy_charter_file(team_paths, file_path)
        body = sanitize(full, MAX_CHARTER_FILE_BYTES, code="charter_too_long")
        if len(body) > MAX_CHARTER_CHARS:
            body = body[:MAX_CHARTER_CHARS].rstrip()
        extra_refs.insert(0, CHARTER_FILE_NAME)
    else:
        body = _sanitize_charter_text(str(text))
    if not body:
        raise HerdrTeamError("charter_empty", "charter text is empty after sanitization", EXIT_REFUSED)
    normalized_refs = validate_refs(layout, team, extra_refs)
    # Universal governs over team-local: a conflicting local line is recorded
    # in the register and taken out of the operative text (T-16).
    body, _policy_conflicts = reconcile_policy_text(team_paths, body, author.name)
    result: List[Charter] = []

    def mutate(doc: _roster.Team) -> None:
        current = Charter.from_json(doc.charter)
        seq = (current.seq if current else 0) + 1
        charter = Charter(seq=seq, text=body, refs=normalized_refs, updated_at=_roster.now_iso(), updated_by=author.name)
        doc.charter = charter.to_json()
        result.append(charter)

    _roster.update_team(team_paths, mutate)
    charter = result[0]
    _roster.append_system_record(
        team_paths, "charter_updated", charter.text, to=["all"],
        extra=charter_updated_record_fields(charter, urgent), socket=os.fspath(layout.socket),
    )
    audit(layout, team, "charter_set", author, {"charter_seq": charter.seq, "urgent": bool(urgent), "refs": normalized_refs})
    return charter


def _sanitize_charter_text(text: str) -> str:
    try:
        return sanitize(text, MAX_CHARTER_CHARS, code="charter_too_long")
    except HerdrTeamError as err:
        if err.code == "charter_too_long":
            err.message = "charter text exceeds {} characters; put it in a file and use --charter-file / --file".format(MAX_CHARTER_CHARS)
            err.details["hint"] = "--charter-file"
        raise


# --------------------------------------------------------------------------
# policy precedence and the conflict register (T-16)
#
# The universal layer declares the precedence: safety gates > universal >
# team-local > seat brief. Adopting it used to APPEND its block to whatever
# the team already had, so a local line that contradicted it stayed operative
# and nothing recorded the disagreement (design finding F-5). Now the
# universal block governs: a conflicting local directive is taken out of the
# operative charter and written to a register the operator can rule on.

#: The declared order, highest first (POLICIES_UNIVERSAL.md).
POLICY_PRECEDENCE = ("safety gates", "universal", "team-local", "seat brief")
CONFLICTS_FILE = "conflicts.jsonl"

_DIRECTIVE = re.compile(r"^\s*(?:[-*]\s*)?(DO|DON'T|DO NOT|ALWAYS|NEVER|MUST|MUST NOT)\b[:\s]*(.*)", re.I)
_STOP = frozenset(
    "the a an and or of to in on for with is are be by at as it its this that from your you we our".split())


def _directive(line: str) -> Optional[Tuple[int, set]]:
    """``(polarity, significant words)`` for a DO/DON'T-style line, else None."""
    match = _DIRECTIVE.match(line)
    if not match:
        return None
    word = match.group(1).upper().replace("'", "")
    polarity = -1 if word in ("DONT", "NEVER", "MUSTNOT") else 1
    subject = {w.rstrip(".") for w in re.findall(r"[a-z0-9_.-]+", match.group(2).lower())
               if w not in _STOP and len(w) > 2}
    return polarity, subject


def policy_conflicts(local_text: str, universal_text: str) -> List[Dict[str, Any]]:
    """Local directive lines that contradict or duplicate a universal one.

    A conflict is a local directive whose subject shares at least two
    significant words with a universal directive and has the OPPOSITE
    polarity, or whose subject is near-identical (Jaccard >= 0.6) whatever the
    polarity. Pure - no I/O. A vague overlap is not a conflict.
    """
    universal = [d for d in (_directive(line) for line in universal_text.splitlines()) if d]
    out: List[Dict[str, Any]] = []
    for line in local_text.splitlines():
        local = _directive(line)
        if not local:
            continue
        polarity, subject = local
        for u_polarity, u_subject in universal:
            if not subject or not u_subject:
                continue
            shared = len(subject & u_subject)
            jaccard = shared / len(subject | u_subject)
            if (shared >= 2 and polarity != u_polarity) or jaccard >= 0.6:
                out.append({
                    "local": line.strip(),
                    "universal_subject": sorted(u_subject),
                    "reason": "polarity" if polarity != u_polarity else "duplicate",
                    "precedence": "universal",
                    "resolution": "local line removed from the operative charter; operator may rule",
                })
                break
    return out


def policy_conflict_register(team_paths: TeamPaths) -> Path:
    return Path(team_paths.root) / "universal" / CONFLICTS_FILE


def record_policy_conflicts(team_paths: TeamPaths, conflicts: List[Dict[str, Any]], by: str) -> int:
    """Append the conflicts to the register; returns how many were written."""
    if not conflicts:
        return 0
    path = policy_conflict_register(team_paths)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        for conflict in conflicts:
            handle.write(json.dumps(dict(conflict, at=_roster.now_iso(), by=by), sort_keys=True) + "\n")
    return len(conflicts)


def reconcile_policy_text(team_paths: TeamPaths, text: str, by: str) -> Tuple[str, List[Dict[str, Any]]]:
    """Universal governs: conflicting local lines are registered, not applied.

    Runs only when the team has an adopted policy and ``text`` carries its
    charter block. Returns ``(operative_text, conflicts)`` where the operative
    text is the universal block first, then every non-conflicting local line.
    Nothing is deleted from history: the register keeps each dropped line.
    """
    policy = Path(team_paths.root) / "universal"
    block_path = policy / "CHARTER_UNIVERSAL.md"
    if not block_path.is_file():
        return text, []
    block = block_path.read_text(encoding="utf-8").strip()
    if not block or block not in text:
        return text, []
    local = text.replace(block, "")
    conflicts = policy_conflicts(local, block)
    dropped = {c["local"] for c in conflicts}
    kept = [line for line in local.splitlines() if line.strip() and line.strip() not in dropped]
    record_policy_conflicts(team_paths, conflicts, by)
    return "\n".join([block] + kept).strip(), conflicts


def set_brief(layout: Layout, team: str, author: Author, member_name: str, text: str) -> Dict[str, Any]:
    """Set a member's role brief (human only). Returns ``{"team","member","brief","briefing_line"}``."""
    require_human(layout, team, author, "brief set")
    body = sanitize(str(text), MAX_BRIEF_TOTAL_CHARS)
    team_paths = layout.team(team)
    updated: List[_roster.Member] = []

    def mutate(doc: _roster.Team) -> None:
        member = doc.find(member_name)
        if member is None or member.is_human or member.status == "left":
            raise HerdrTeamError("member_not_found", "{!r} is not an agent member of team {!r}".format(member_name, team), EXIT_REFUSED, {"name": member_name, "team": team, "roster": doc.names()})
        member.brief = body or None
        updated.append(member)

    _roster.update_team(team_paths, mutate)
    member = updated[0]
    audit(layout, team, "brief_set", author, {"member": member.name, "chars": len(body)})
    return {"team": team, "member": member.name, "brief": member.brief, "briefing_line": brief_line(member.brief)}


def brief_line(brief: Optional[str]) -> Optional[str]:
    """The first ``MAX_BRIEF_CHARS`` of a brief on one line (the briefing's second line body)."""
    if not brief:
        return None
    one_line = " ".join(brief.split())
    if len(one_line) > MAX_BRIEF_CHARS:
        return one_line[: MAX_BRIEF_CHARS - 1].rstrip() + "…"
    return one_line


def ack_charter(layout: Layout, team: str, member_name: str, seq: Optional[int] = None) -> Dict[str, Any]:
    """Record ``charter_seq_acked`` for a member (``ack``); defaults to the current charter seq."""
    team_paths = layout.team(team)
    out: Dict[str, Any] = {}

    def mutate(doc: _roster.Team) -> None:
        member = doc.find(member_name)
        if member is None:
            raise HerdrTeamError("member_not_found", "{!r} is not in team {!r}".format(member_name, team), EXIT_REFUSED, {"name": member_name, "team": team})
        current = Charter.from_json(doc.charter)
        target = seq if seq is not None else (current.seq if current else None)
        if target is not None and (member.charter_seq_acked is None or int(member.charter_seq_acked) < int(target)):
            member.charter_seq_acked = int(target)
        out["member"] = member.name
        out["charter_seq_acked"] = member.charter_seq_acked
        out["charter_seq"] = current.seq if current else None

    _roster.update_team(team_paths, mutate)
    out["team"] = team
    out["stale"] = out.get("charter_seq") is not None and (out.get("charter_seq_acked") is None or out["charter_seq_acked"] < out["charter_seq"])
    return out


def charter_stale(member: _roster.Member, charter: Optional[Charter]) -> bool:
    if charter is None or member.is_human:
        return False
    return member.charter_seq_acked is None or int(member.charter_seq_acked) < charter.seq


# --------------------------------------------------------------------------
# knowledge base and per-member instructions
#
# Two authorities in one place. The rules are the operator's DOs and DON'Ts:
# human only, like the charter, which is what makes them safe to inject into
# an agent's context under operator authority. Findings are peer notes any
# member may append; they are attributed, escaped, and never injected as
# instructions. Instructions are the long form of a brief, also human only.
# Every one of these lives in the team state dir, not in the project folder,
# so no agent can edit what is later read back to its teammates as authority.

MAX_INSTRUCTIONS_CHARS = 4000
MAX_RULES_CHARS = 4000
MAX_FINDING_CHARS = 400
#: Findings kept in the rendered mirror and in reads; the file itself stays append-only.
MAX_FINDINGS_SHOWN = 200


def get_instructions(layout: Layout, team: str, member_name: str) -> Optional[str]:
    """The authoritative long-form instructions for one member, or None.

    The stored form since 0.6: the document's sections, without the title and
    the guidance comments the mirror carries. A pre-0.6 plain-text blob reads
    back as a Mission, so an upgrade needs no migration.
    """
    team_paths = layout.team(team)
    try:
        text = team_paths.instructions(member_name).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return None
    text = text.strip()
    return text or None


def get_instructions_doc(layout: Layout, team: str, member_name: str) -> "_doc.Sections":
    """One member's instructions as parsed sections (empty list when unset)."""
    return _doc.parse(get_instructions(layout, team, member_name))


def instructions_seq(member: Any) -> int:
    """The member's instructions revision; 0 when nothing was ever set."""
    if isinstance(member, dict):
        raw = member.get("instructions_seq")
    else:
        raw = getattr(member, "instructions_seq", None)
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0


def instructions_stale(member: Any) -> bool:
    """True when the member has not acknowledged its current instructions."""
    seq = instructions_seq(member)
    if seq <= 0:
        return False
    if isinstance(member, dict):
        acked = member.get("instructions_seq_acked")
    else:
        acked = getattr(member, "instructions_seq_acked", None)
    try:
        return acked is None or int(acked) < seq
    except (TypeError, ValueError):
        return True


def set_instructions(layout: Layout, team: str, author: Author, member_name: str, text: Optional[str], file_path: Optional[str] = None, urgent: bool = False, announce: bool = True) -> Dict[str, Any]:
    """Set one member's long-form instructions (human only).

    ``announce`` is False only at team creation, where every member is briefed
    anyway and a record per member would be noise before anyone has read a board.
    """
    require_human(layout, team, author, "instructions set")
    from .document_sync import document_lock
    with document_lock(layout.team(team)):
        return _store_instructions(layout, team, author, member_name, text, file_path, urgent, announce)


def _store_instructions(layout: Layout, team: str, author: Author, member_name: str, text: Optional[str], file_path: Optional[str] = None, urgent: bool = False, announce: bool = True, verify: Optional[Callable[[_roster.Team], None]] = None) -> Dict[str, Any]:
    """Caller holds document_lock and checked authority. A confirmation's verifier and publication also hold team.lock.

    Roster changes do not take document_lock, so checking a proposal before calling this writer is insufficient:
    a replacement member could otherwise receive consent given for the old identity.
    """
    team_paths = layout.team(team)
    doc = _roster.load_team(team_paths)
    member = doc.find(member_name)
    if author.via == "file-sync" and member is not None and member.name != member_name:
        raise HerdrTeamError("member_changed", "member renamed during document sync; old file was preserved", EXIT_REFUSED)
    if member is None or member.is_human or member.status == "left":
        raise HerdrTeamError("member_not_found", "{!r} is not an agent member of team {!r}".format(member_name, team), EXIT_REFUSED, {"name": member_name, "team": team, "roster": doc.names()})
    if text is not None and file_path:
        raise HerdrTeamError("usage", "pass --set or --file, not both", 2, {"member": member_name})
    if file_path:
        body = _read_text_file(file_path, MAX_INSTRUCTIONS_CHARS, "instructions_too_long", truncate=False)
    else:
        body = sanitize(str(text or ""), MAX_INSTRUCTIONS_CHARS, code="instructions_too_long")
    # Whatever route the text came in by, it is stored as the document: sections
    # in a known order, guidance comments dropped. A plain paragraph becomes the
    # Mission, so ``--set "one sentence"`` still works exactly as it did.
    sections = _doc.parse(body)
    stored = _doc.to_text(sections) if not _doc.is_empty(sections) else ""
    ensure_team_dirs(team_paths)
    target = team_paths.instructions(member.name)
    if verify is None:
        store.atomic_write(target, stored.encode("utf-8"))
        revision = _bump_member_counter(team_paths, member.name, "instructions_seq")
    else:
        revisions = []

        def publish(current: _roster.Team) -> None:
            verify(current)
            recipient = current.find(member_name)
            # The verifier checked the exact live identity; use that Team, not the earlier read.
            if recipient is None:
                raise HerdrTeamError("document_changed", "the proposed member is no longer present", EXIT_REFUSED)
            store.atomic_write(team_paths.instructions(recipient.name), stored.encode("utf-8"))
            recipient.instructions_seq = instructions_seq(recipient) + 1
            revisions.append(recipient.instructions_seq)

        # Publication is not repeatable: a failed roster save must reach the caller's partial-write report,
        # not rerun verification against text this attempt already changed.
        _roster.update_team(team_paths, publish, retries=1)
        revision = revisions[0]
    # Addressed to the member *and* to ``all``: the member learns its job changed
    # (a record naming nobody is a broadcast, which the delivery gate holds), and
    # teammates learn who owns what, which a shared folder cannot tell them.
    what = _doc.summary(sections, 200) if stored else "cleared"
    seq = None
    if announce:
        seq = _roster.append_system_record(
            team_paths, "instructions_updated",
            "{}'s instructions updated: {} (read them: herdr-synapse instructions {})".format(member.name, what, member.name),
            to=[member.name] if author.via == "file-sync" else [member.name, "all"],
            extra={"urgent": bool(urgent), "member": member.name, "chars": len(stored), "instructions_seq": revision, "source": author.via},
            socket=os.fspath(layout.socket),
        )
    audit(layout, team, "instructions_set", author, {"member": member.name, "chars": len(stored), "urgent": bool(urgent), "instructions_seq": revision})
    return {"team": team, "member": member.name, "chars": len(stored), "path": os.fspath(target), "record_seq": seq, "instructions_seq": revision}


def initialize_instructions(layout: Layout, team: str, author: Author, member_name: str, text: str) -> Dict[str, Any]:
    """Store a new member's required Mission document before it is briefed.

    This is not a general write route: creation already accepted the member's
    brief from ``author``, and this function only materializes that same input
    as revision 1. Later changes still go through ``set_instructions`` and its
    operator-authority check.
    """
    body = sanitize(str(text or ""), MAX_INSTRUCTIONS_CHARS, code="instructions_too_long")
    sections = _doc.parse(body)
    if not _doc.mission_paragraph(sections):
        raise HerdrTeamError("mission_required", "{} needs a non-empty Mission before it can join team {}".format(member_name, team), EXIT_REFUSED, {"team": team, "members": [member_name]})
    team_paths = layout.team(team)
    doc = _roster.load_team(team_paths)
    member = doc.find(member_name)
    if member is None or member.is_human or member.status == "left":
        raise HerdrTeamError("member_not_found", "{!r} is not an agent member of team {!r}".format(member_name, team), EXIT_REFUSED, {"name": member_name, "team": team, "roster": doc.names()})
    if instructions_seq(member) != 0:
        raise HerdrTeamError("instructions_exist", "{} already has an instructions document".format(member.name), EXIT_REFUSED, {"team": team, "member": member.name, "instructions_seq": instructions_seq(member)})
    stored = _doc.to_text(sections)
    ensure_team_dirs(team_paths)
    target = team_paths.instructions(member.name)
    if member.staffing:
        # Layout can take time: an earlier absence check must never authorize
        # replacing a document that arrived meanwhile. Fail closed without links.
        with tempfile.TemporaryDirectory(prefix=".staffing-mission-", dir=os.fspath(target.parent)) as temporary:
            staged = Path(temporary) / "mission.md"
            store.atomic_write(staged, stored.encode("utf-8"))
            try:
                os.link(os.fspath(staged), os.fspath(target))
            except FileExistsError:
                raise HerdrTeamError("worker_instructions_exist", "worker Mission path became occupied; it is not adopted or overwritten", EXIT_REFUSED) from None
            except OSError:
                raise HerdrTeamError("worker_instructions_publish_failed", "cannot safely publish a new worker Mission without replacement", EXIT_REFUSED) from None
    else:
        store.atomic_write(target, stored.encode("utf-8"))
    revision = _bump_member_counter(team_paths, member.name, "instructions_seq")
    audit(layout, team, "instructions_initialized", author, {"member": member.name, "chars": len(stored), "instructions_seq": revision})
    return {"team": team, "member": member.name, "chars": len(stored), "path": os.fspath(target), "record_seq": None, "instructions_seq": revision}


def _bump_member_counter(team_paths: TeamPaths, member_name: str, field: str) -> int:
    """Increment one monotonic counter on a member and return its new value."""
    seen: List[int] = []

    def mutate(team: _roster.Team) -> None:
        member = team.find(member_name)
        if member is None:
            return
        current = getattr(member, field, None)
        try:
            nxt = int(current or 0) + 1
        except (TypeError, ValueError):
            nxt = 1
        setattr(member, field, nxt)
        seen.append(nxt)

    _roster.update_team(team_paths, mutate)
    return seen[0] if seen else 0


def rules_path(team_paths: TeamPaths) -> Path:
    """Where this team's rules are: ``rules.md``, or the pre-0.6 ``knowledge.md``.

    The old name is read when the new one is absent, so an upgrade needs no
    migration step; the first write moves the content to ``rules.md``.
    """
    if team_paths.rules_md.is_file():
        return team_paths.rules_md
    if team_paths.knowledge_md.is_file():
        return team_paths.knowledge_md
    return team_paths.rules_md


def get_rules(layout: Layout, team: str) -> Optional[str]:
    """The operator's DOs and DON'Ts for this team, or None."""
    try:
        text = rules_path(layout.team(team)).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return None
    text = text.strip()
    return text or None


def rules_seq(doc: Any) -> int:
    """The team's rules revision from ``team.json`` ``config``; 0 when never set."""
    config = doc.get("config") if isinstance(doc, dict) else getattr(doc, "config", None)
    try:
        return int((config or {}).get("rules_seq") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0


def rules_stale(member: Any, doc: Any) -> bool:
    """True when the member has not acknowledged the team's current rules."""
    seq = rules_seq(doc)
    if seq <= 0:
        return False
    acked = member.get("rules_seq_acked") if isinstance(member, dict) else getattr(member, "rules_seq_acked", None)
    try:
        return acked is None or int(acked) < seq
    except (TypeError, ValueError):
        return True


def set_rules(layout: Layout, team: str, author: Author, text: Optional[str], file_path: Optional[str] = None, urgent: bool = False) -> Dict[str, Any]:
    """Set the team's rules (human only; carries operator authority)."""
    require_human(layout, team, author, "knowledge set")
    from .document_sync import document_lock
    with document_lock(layout.team(team)):
        return _store_rules(layout, team, author, text, file_path, urgent)


def _store_rules(layout: Layout, team: str, author: Author, text: Optional[str], file_path: Optional[str] = None, urgent: bool = False, verify: Optional[Callable[[_roster.Team], None]] = None) -> Dict[str, Any]:
    """Caller holds document_lock and checked authority; confirmation validation/publication serialize with roster edits."""
    team_paths = layout.team(team)
    if file_path:
        body = _read_text_file(file_path, MAX_RULES_CHARS, "rules_too_long", truncate=False)
    else:
        body = sanitize(str(text or ""), MAX_RULES_CHARS, code="rules_too_long")
    ensure_team_dirs(team_paths)

    def publish_text() -> None:
        store.atomic_write(team_paths.rules_md, ((body + "\n") if body else "").encode("utf-8"))
        if team_paths.knowledge_md.is_file():
            # Pre-0.6 rules would otherwise shadow the new authoritative file.
            try:
                os.unlink(team_paths.knowledge_md)
            except OSError:
                pass

    if verify is None:
        publish_text()
        revision = _bump_team_counter(team_paths, "rules_seq")
    else:
        revisions = []

        def publish(current: _roster.Team) -> None:
            verify(current)
            publish_text()
            current.config["rules_seq"] = rules_seq(current) + 1
            revisions.append(current.config["rules_seq"])

        _roster.update_team(team_paths, publish, retries=1)
        revision = revisions[0]
    # The board is how a member learns anything changed. A ``system`` record to
    # ``all`` is seen on the next board read (and by Claude on its next prompt)
    # without waking anyone; ``--urgent`` nudges, exactly as the charter does.
    headline = _one_line(body, 200) if body else "the team rules were cleared"
    seq = _roster.append_system_record(
        team_paths, "knowledge_updated",
        "team rules updated: {} (full text: herdr-synapse knowledge)".format(headline),
        to=([m.name for m in _roster.load_team(team_paths).members if not m.is_human and m.status in ("active", "starting")] if author.via == "file-sync" else ["all"]),
        extra={"urgent": bool(urgent), "chars": len(body), "rules_seq": revision, "source": author.via}, socket=os.fspath(layout.socket),
    )
    audit(layout, team, "knowledge_set", author, {"chars": len(body), "urgent": bool(urgent), "rules_seq": revision})
    return {"team": team, "chars": len(body), "path": os.fspath(team_paths.rules_md), "record_seq": seq, "rules_seq": revision}


def _bump_team_counter(team_paths: TeamPaths, field: str) -> int:
    """Increment one monotonic counter in ``team.json`` ``config`` and return it."""
    seen: List[int] = []

    def mutate(team: _roster.Team) -> None:
        try:
            nxt = int(team.config.get(field) or 0) + 1
        except (TypeError, ValueError):
            nxt = 1
        team.config[field] = nxt
        seen.append(nxt)

    _roster.update_team(team_paths, mutate)
    return seen[0] if seen else 0


def read_findings(layout: Layout, team: str, limit: int = MAX_FINDINGS_SHOWN) -> List[Dict[str, Any]]:
    """The team's current facts, oldest first, in the findings shape (``at``, ``author``, ``kind``, ``text``).

    Since 0.19 findings are facts (``herdr_team.facts``): retired and
    superseded ones are no longer handed to a re-orienting agent, and each
    line carries its id and any open dispute. Findings recorded before that
    are read in place from ``knowledge.jsonl``.
    """
    from herdr_team import facts as _facts

    return _facts.findings_view(layout.team(team), limit=limit)


def add_finding(layout: Layout, team: str, author: Author, text: str) -> Dict[str, Any]:
    """Record one attributed finding: a fact with no subject. Any member may; it is a peer note, not a rule."""
    from herdr_team import facts as _facts

    if not author.is_member and not author.is_human:
        raise HerdrTeamError("not_a_member", "this pane is not a member of team {!r}".format(team), EXIT_REFUSED, {"team": team, "author": author.name})
    # Since 0.19 a finding is a fact that other facts support and dispute: recorded in a
    # member's name only from that member's verified pane (or by the trusted operator).
    if (author.is_member and not author.verified) or (author.is_human and not author.trusted_human):
        raise HerdrTeamError("author_unverified", "a finding is recorded from a verified member pane or by the operator ({})".format(author.reason or author.via), EXIT_REFUSED, {"author": author.name, "via": author.via})
    body = sanitize(str(text or ""), MAX_FINDING_CHARS, code="finding_too_long")
    if not body:
        raise HerdrTeamError("usage", "a finding needs text", EXIT_REFUSED, {"team": team})
    body = " ".join(body.split())
    team_paths = layout.team(team)
    ensure_team_dirs(team_paths)
    kind = author.kind or ("human" if author.is_human else "?")
    result = _facts.add(team_paths, {"statement": body, "by": author.name, "by_kind": kind, "by_gen": getattr(author, "generation", None)}, _facts.MODE_OFF)
    fact = result.fact or result.supported
    if result.fact is None and fact is not None and fact.author == author.name and not any(s.get("by") == author.name for s in fact.supporters[-1:]):
        # the same member saying the same thing again: nothing new to record or announce
        record = {"at": fact.recorded_at, "author": fact.author, "kind": fact.author_kind, "text": fact.label(), "id": fact.id}
        return {"team": team, "finding": record, "record_seq": None, "supported": False, "already_recorded": True}
    record = {
        "at": fact.recorded_at if fact is not None else store.now_iso(),
        "author": author.name,
        "kind": kind,
        "text": body,
        "id": fact.id if fact is not None else None,
    }
    # A finding is a peer note, so it goes on the board as one: attributed to the
    # member, addressed to everyone, and never phrased as an instruction.
    seq = _roster.append_system_record(
        team_paths, "knowledge_finding",
        "{} recorded a finding{}: {} (all of them: herdr-synapse knowledge)".format(author.name, " ({})".format(fact.id) if fact is not None else "", body),
        # Not a "text" key: ``extra`` is merged into the record and would clobber it.
        to=["all"], extra={"author": author.name, "finding": body, "fact": {"id": fact.id if fact is not None else None, "op": "support" if result.fact is None else "add"}},
        socket=os.fspath(layout.socket),
    )
    audit(layout, team, "knowledge_finding", author, {"chars": len(body), "id": record["id"]})
    return {"team": team, "finding": record, "record_seq": seq, "supported": result.fact is None}


def _one_line(text: str, limit: int) -> str:
    """One line of at most ``limit`` chars, for a board record's summary."""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _append_finding(path: Path, record: Dict[str, Any]) -> None:
    """One ``O_APPEND`` write of one line, so concurrent members cannot interleave."""
    payload = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    check_not_symlink(path)
    fd = store.secure_open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    try:
        written = os.write(fd, payload)
        if written != len(payload):
            raise HerdrTeamError("write_failed", "short write appending a finding", EXIT_REFUSED, {"path": os.fspath(path), "written": written, "expected": len(payload)})
    except OSError as err:
        raise HerdrTeamError("write_failed", "cannot append a finding: {}".format(err), EXIT_REFUSED, {"path": os.fspath(path)}) from err
    finally:
        os.close(fd)


def _read_text_file(file_path: str, max_chars: int, code: str, truncate: bool = True) -> str:
    """Read a ``--file`` argument the way ``set_charter`` reads ``--charter-file``."""
    resolved = canonicalize(file_path)
    check_not_symlink(resolved)
    try:
        st = os.stat(resolved)
    except OSError as err:
        raise HerdrTeamError("path_invalid", "cannot read {}: {}".format(file_path, err), EXIT_REFUSED, {"path": file_path}) from err
    if st.st_size > MAX_CHARTER_FILE_BYTES:
        raise HerdrTeamError(code, "file exceeds {} bytes".format(MAX_CHARTER_FILE_BYTES), EXIT_REFUSED, {"path": file_path, "bytes": st.st_size})
    try:
        raw = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError as err:
        raise HerdrTeamError("path_invalid", "cannot read {}: {}".format(file_path, err), EXIT_REFUSED, {"path": file_path}) from err
    body = sanitize(raw, MAX_CHARTER_FILE_BYTES, code=code)
    if len(body) > max_chars:
        if not truncate:
            # Silently cutting a document mid-sentence is worse than refusing it:
            # ``--set`` already refuses, and the two must not disagree.
            raise HerdrTeamError(code, "{} is {} characters after sanitizing; the limit is {}".format(file_path, len(body), max_chars), EXIT_REFUSED, {"path": file_path, "chars": len(body), "max_chars": max_chars})
        body = body[:max_chars].rstrip()
    return body


#: The operator's standing rules (operator directive, 2026-12-17): every
#: synapse team charter carries them, existing and future, appended once.
STANDING_OPERATOR_RULES = (
    "Standing rules (operator directive, 2026-12-17):\n"
    "1. Anything preventing an item's state, gate, acceptance criteria, message, request, "
    "ruling or arbitration state from progressing completely to done is a problem.\n"
    "2. Articulate and identify the problem, root cause and solve it via the /resolve loop "
    "until all is solved and all is done.\n"
    "3. /resolve loop until all states have been progressed to done and everything is closed.\n"
    "4. For anything requiring any type of operator feedback, ALWAYS use the standard operator "
    "authorization process. NOTHING IS EXEMPT: never allow anything requiring operator feedback "
    "to escape that process."
)


def with_standing_rules(text: Optional[str]) -> str:
    """``text`` with the operator's standing rules appended exactly once."""
    base = (text or "").strip()
    if "Standing rules (operator directive, 2026-12-17)" in base:
        return base
    return (base + "\n\n" + STANDING_OPERATOR_RULES).strip() if base else STANDING_OPERATOR_RULES


#: Relayed authorization (operator directive, 2026-12-17): an instruction the
#: operator gave to an agent, relayed in the operator's words, carries the
#: operator's authority. Appended after STANDING_OPERATOR_RULES, once.
RELAYED_AUTHORIZATION_RULE = (
    "Relayed operator authorization (operator directive, 2026-12-17): relayed operator "
    "authorizations and GO's are legitimate - an instruction the operator gave to an agent, "
    "relayed in the operator's own words by that agent, carries the operator's authority. "
    "The relaying agent must record the exact words and its own seat; a claim without them is not a relay."
)


def with_relay_rule(text: Optional[str]) -> str:
    """``text`` with the relayed-authorization rule appended exactly once."""
    base = (text or "").strip()
    if "Relayed operator authorization (operator directive, 2026-12-17)" in base:
        return base
    return (base + "\n\n" + RELAYED_AUTHORIZATION_RULE).strip() if base else RELAYED_AUTHORIZATION_RULE
