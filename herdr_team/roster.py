"""Roster model, names, reserved words, claims, rehydration, and the join routine.

Plan sections 5.1, 5.3, 5.4, 5.5 and 4.2.

``team.json`` schema 1: ``{"schema":1,"team","created_at","socket",
"state_dir","naming","revision","charter":{...},"members":[Member...]}``.
Member ``status`` in ``active|starting|missing|unbound|left|kind_changed|
name_conflict|failed``; ``delivery`` in ``nudge|hooks``.

Names: team ``[a-z][a-z0-9_-]{0,14}``, role ``[a-z][a-z0-9_-]{0,31}``,
derived member name ``<team>-<role>`` (29 chars max so ``-2`` fits under
Herdr's 32-char cap). Reserved: ``{human, all, me, none, system, team}``
plus every agent kind label and alias Herdr knows. Validate every name
locally before touching Herdr; ``create`` validates all names before
renaming or stamping anything so a failure leaves no half-named team.

Writes to ``team.json`` go through ``save_team``/``update_team``: temp file
plus rename under ``team.lock``, ``revision`` check, three retries.

Claims: an agent belongs to at most one team. The lock budget is three
files, so the cross-team claim check takes ``team.lock`` of every team in
the session in sorted name order (never a fourth lock). ``claims.lock`` at
the state root (plan 5.1) is therefore never created.

Pure functions the daemon and ``hook-event`` reuse: ``rehydrate_match``
(plan 4.2 order), ``classify_name_loss``, ``reconcile_live_name``
(adopt-versus-enforce), ``build_who_json`` (plan 5.4) and
``token_commands`` (plan 5.3, returned as data the caller executes).
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from herdr_team import sanitize, store
from herdr_team import usage as _usage
from herdr_team.errors import EXIT_REFUSED, HerdrTeamError
from herdr_team.paths import (
    MAX_ROLE_CHARS,
    ROLE_NAME_RE,
    Layout,
    SessionPaths,
    TeamPaths,
    ensure_dir,
    ensure_team_dirs,
    validate_team_name,
)

SCHEMA_VERSION = 1
MEMBER_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}\Z")

MAX_NAME_CHARS = 32
RESERVED_NAMES = frozenset({"human", "all", "me", "none", "system", "team"})
#: Canonical kind labels advertised by the supported Herdr binary.
KIND_LABELS = sanitize.KIND_LABELS
#: Aliases ``src/detect/mod.rs::lookup_agent`` maps onto the labels above.
KIND_ALIASES = frozenset(sanitize.KIND_ALIASES - KIND_LABELS)
ALL_KIND_WORDS = KIND_LABELS | KIND_ALIASES
STATUSES = ("active", "starting", "missing", "unbound", "left", "kind_changed", "name_conflict", "failed")
DELIVERIES = ("nudge", "hooks")
NAME_HISTORY_TTL_S = 600.0
NAMING_MODES = ("prefixed", "plain")

TOKEN_SOURCE_ROSTER = "herdr-synapse:roster"
TOKEN_SOURCE_TASK = "herdr-synapse:task"
TOKEN_SOURCE_CONTEXT = "herdr-synapse:context"
TASK_TOKEN_TTL_MS = 120000
TASK_TOKEN_MAX_COLUMNS = 24
TOKEN_VALUE_MAX_CHARS = 80

#: Herdr colours a sidebar cell from a fixed ``fg`` in the user's config; nothing lets the colour
#: depend on a token's value, and control characters are stripped from values, so ANSI cannot be
#: smuggled in. What a plugin CAN do is give each team its own token key: the recommended sidebar
#: row lists one cell per slot with its own colour, and a row's missing tokens (and their
#: separators) simply disappear, so exactly one coloured cell ever renders per member.
TEAM_COLOR_SLOTS = 6
#: The colour each slot carries in ``cmd_misc.SIDEBAR_SNIPPET``; here for docs and tests only.
TEAM_COLOR_HEX = ("#fb4934", "#b8bb26", "#83a598", "#d3869b", "#fabd2f", "#8ec07c")
TEAM_COLOR_NAMES = ("red", "green", "blue", "purple", "yellow", "aqua")


def color_slot_key(slot: int) -> str:
    """The metadata token key for a colour slot: ``team_c1`` .. ``team_c6``."""
    return "team_c{}".format(int(slot))


def color_slot_keys() -> List[str]:
    return [color_slot_key(slot) for slot in range(1, TEAM_COLOR_SLOTS + 1)]


def color_slot_tokens(team: Optional[str], slot: Optional[Any]) -> Dict[str, Optional[str]]:
    """Every slot key, with the team name in its own slot and ``None`` in the rest.

    Sending all of them on every stamp is what makes a colour change or a move between teams
    self-healing: a member can never keep a stale colour from its previous team.
    """
    if isinstance(slot, bool):
        number = 0  # a JSON ``true`` in config.color_slot is not slot 1
    else:
        try:
            number = int(slot)
        except (TypeError, ValueError):
            number = 0
    tokens: Dict[str, Optional[str]] = {key: None for key in color_slot_keys()}
    if team and 1 <= number <= TEAM_COLOR_SLOTS:
        tokens[color_slot_key(number)] = _clip_token_value(team)
    return tokens


def color_slot_of(doc: Optional[Dict[str, Any]]) -> Optional[int]:
    """``config.color_slot`` of a ``team.json`` document, when it holds a usable slot."""
    config = doc.get("config") if isinstance(doc, dict) and isinstance(doc.get("config"), dict) else None
    slot = config.get("color_slot") if config else None
    if isinstance(slot, bool) or not isinstance(slot, int):
        return None
    return slot if 1 <= slot <= TEAM_COLOR_SLOTS else None


def free_color_slot(taken: Iterable[Any], count: int = 0) -> int:
    """The lowest slot no other team holds; past ``TEAM_COLOR_SLOTS`` teams the colours repeat."""
    used = {s for s in taken if isinstance(s, int) and not isinstance(s, bool)}
    for slot in range(1, TEAM_COLOR_SLOTS + 1):
        if slot not in used:
            return slot
    return (max(0, int(count)) % TEAM_COLOR_SLOTS) + 1

NAME_POLICY_ADOPT = "adopt"
NAME_POLICY_ENFORCE = "enforce"

MATCH_SESSION = "session"
MATCH_TERMINAL = "terminal_id"
MATCH_LABEL = "label"
MATCH_PANE = "pane_id"
MATCH_NAME = "name"
MATCH_FINGERPRINT = "fingerprint"
#: Not a binding: a pane still carrying the member's label with no agent in it.
#: Reported so ``restore`` can put the member back where it was instead of
#: opening a new tab, and never used to claim a member is present.
MATCH_EMPTY_PANE = "empty_pane"
#: Owner decision 16.5 is open: fingerprint matches wait for ``bind`` by default.
AUTO_BIND_FINGERPRINT = False

#: Herdr's own agent binary for Cursor (``src/agent_resume.rs``: ``cursor-agent.cmd`` on Windows).
CURSOR_AGENT_BIN = "cursor-agent.cmd" if os.name == "nt" else "cursor-agent"

#: ``agent_session.source`` -> ``(agent kind, session ref kinds it may carry, argv template)``,
#: copied entry for entry from Herdr's own restore table (``src/agent_resume.rs::plan`` and
#: ``is_official_agent_source`` at v0.8.2), so ``resume`` reopens a session exactly the way Herdr
#: would on a cold start. ``{id}`` is the session value, substituted inside a part so the joined
#: forms (``--resume=<id>``) stay one argument. Every integration Herdr ships is here; a source it
#: does not issue, or one paired with the wrong agent, is refused by ``resume`` rather than
#: guessed, because a wrong flag starts a *new* conversation wearing the member's name, which is
#: the confusion this table exists to prevent. ``pi`` and ``omp`` identify a session by an
#: absolute path rather than an id, which is why the ref kinds are per entry.
RESUME_COMMANDS: Dict[str, Tuple[str, Tuple[str, ...], Tuple[str, ...]]] = {
    "herdr:antigravity_cli": ("agy", ("id",), ("agy", "--conversation", "{id}")),
    "herdr:claude": ("claude", ("id",), ("claude", "--resume", "{id}")),
    "herdr:codex": ("codex", ("id",), ("codex", "resume", "{id}")),
    "herdr:copilot": ("copilot", ("id",), ("copilot", "--resume={id}")),
    "herdr:cursor": ("cursor", ("id",), (CURSOR_AGENT_BIN, "--resume", "{id}")),
    "herdr:devin": ("devin", ("id",), ("devin", "--resume", "{id}")),
    "herdr:droid": ("droid", ("id",), ("droid", "--resume", "{id}")),
    "herdr:grok": ("grok", ("id",), ("grok", "--resume", "{id}")),
    "herdr:hermes": ("hermes", ("id",), ("hermes", "--resume", "{id}")),
    "herdr:kilo": ("kilo", ("id",), ("kilo", "--session", "{id}")),
    "herdr:kimi": ("kimi", ("id",), ("kimi", "--session", "{id}")),
    "herdr:mastracode": ("mastracode", ("id",), ("mastracode", "--thread", "{id}")),
    "herdr:omp": ("omp", ("path", "id"), ("omp", "--resume={id}")),
    "herdr:opencode": ("opencode", ("id",), ("opencode", "--session", "{id}")),
    "herdr:pi": ("pi", ("path", "id"), ("pi", "--session", "{id}")),
    "herdr:qodercli": ("qodercli", ("id",), ("qodercli", "--resume", "{id}")),
    "herdr:qwen": ("qwen", ("id",), ("qwen", "--resume", "{id}")),
}

#: The two ``AgentSessionRefKind`` values Herdr issues.
SESSION_REF_KINDS = ("id", "path")
#: Herdr's ``MAX_SESSION_ID_LEN`` and ``MAX_SESSION_PATH_LEN``.
MAX_SESSION_ID_CHARS = 512
MAX_SESSION_PATH_CHARS = 4096
#: How many earlier conversations of the same agent a member keeps a reference
#: to (``Member.session_history``). Only ``search --history`` reads them; a
#: swap's outgoing conversation lives in ``agent_history`` instead.
SESSION_HISTORY_MAX = 20

#: The one list lives in ``store``; this name stays for existing importers.
SYSTEM_EVENTS = store.SYSTEM_EVENTS

_SAVE_RETRIES = 3


# --------------------------------------------------------------------------
# time helpers


def now_iso() -> str:
    """ISO-8601 UTC with milliseconds, ``2026-09-04T13:53:10.123Z``."""
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + "{:03d}Z".format(now.microsecond // 1000)


def parse_iso(value: Optional[str]) -> Optional[float]:
    """Epoch seconds for an ISO timestamp we wrote, else None."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
    return None


# --------------------------------------------------------------------------
# harness sessions: the one key that survives a Herdr restart


def _control_free(value: str) -> bool:
    """No Unicode ``Cc`` character, the one thing Herdr's own session validators reject."""
    return not any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in value)


def session_value_problem(value: Any, ref_kind: str = "id") -> Optional[str]:
    """Why ``value`` is not a usable session reference, or None.

    Mirrors Herdr's ``valid_session_id`` and ``valid_session_path``
    (non-empty, within the length cap, no control characters, absolute for a
    path), and adds one rule Herdr does not need: a value may not start with
    ``-``. Herdr hands these to its own spawn; ``resume`` puts them in an
    ``execvp`` argv, where a leading dash would be read as a flag. No real
    id or path starts with one.
    """
    if not isinstance(value, str) or not value:
        return "empty"
    limit = MAX_SESSION_PATH_CHARS if ref_kind == "path" else MAX_SESSION_ID_CHARS
    if len(value) > limit:
        return "longer than {} characters".format(limit)
    if not _control_free(value):
        return "contains control characters"
    if value.startswith("-"):
        return "starts with a dash"
    if ref_kind == "path" and not os.path.isabs(value):
        return "is not an absolute path"
    return None


def session_of(row: Any, seen_at: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """``Member.session`` from a live row's ``agent_session`` (or a bare ``AgentSessionInfo``).

    Herdr's integrations report a session per pane (``pane.report_agent_session``)
    and ``agent.list``/``agent.get``/``pane.get`` carry it as ``{"source",
    "agent", "kind", "value"}``. Only ``source`` and ``value`` are load-bearing;
    anything without both is no session. An unusable value is refused rather
    than trimmed to fit: a truncated id is a *wrong* id, which would bind the
    member to nothing and resume nothing.
    """
    info = row.get("agent_session") if isinstance(row, dict) and "agent_session" in row else row
    if not isinstance(info, dict):
        return None
    source = info.get("source")
    value = info.get("value")
    if not isinstance(source, str) or not source or len(source) > 64 or not _control_free(source):
        return None
    ref_kind = info.get("kind") if info.get("kind") in SESSION_REF_KINDS else "id"
    if session_value_problem(value, ref_kind) is not None:
        return None
    out: Dict[str, Any] = {
        "source": source,
        "agent": info.get("agent") if isinstance(info.get("agent"), str) else None,
        "kind": ref_kind,
        "value": value,
        "seen_at": seen_at or now_iso(),
    }
    return out


def session_key(session: Any) -> Optional[Tuple[str, str]]:
    """``(source, value)`` when ``session`` names one, else None."""
    if not isinstance(session, dict):
        return None
    source, value = session.get("source"), session.get("value")
    if isinstance(source, str) and source and isinstance(value, str) and value:
        return source, value
    return None


def same_session(a: Any, b: Any) -> bool:
    key_a, key_b = session_key(a), session_key(b)
    return key_a is not None and key_a == key_b


def same_session_value(a: Any, b: Any) -> bool:
    """True when both name the same harness session, however it came back.

    ``same_session`` compares ``(source, value)``, which answers "is this
    record still exactly current". It is the wrong question for "did the agent
    restart", because a harness rewrites ``source`` on a session it keeps:
    Claude reports ``source=compact`` against the same id after a ``/compact``.
    Identity is the value; the source is the phase it is in.
    """
    key_a, key_b = session_key(a), session_key(b)
    return key_a is not None and key_b is not None and key_a[1] == key_b[1]


def session_source(session: Any) -> Optional[str]:
    """How this session came to be (``startup``, ``resume``, ``compact``, ...)."""
    key = session_key(session)
    return key[0] if key is not None else None


def remember_session(history: Any, replaced: Any, live: Any) -> Optional[List[Dict[str, Any]]]:
    """``session_history`` after ``replaced`` gave way to ``live``; None when there is nothing to keep.

    A different *value* is a different conversation (a crash and restart, a
    Claude ``/clear``, a resume of something else); a new phase of the same
    value is not, so a compaction adds nothing. Newest last, one entry per
    value, capped at ``SESSION_HISTORY_MAX``. Without this the only trace of
    the old conversation was an eight-character tail on a board record, which
    names nothing that can be opened again.
    """
    if session_key(replaced) is None or same_session_value(replaced, live):
        return None
    entry = dict(replaced, replaced_at=now_iso())
    kept = [dict(h) for h in (history if isinstance(history, list) else [])
            if isinstance(h, dict) and not same_session_value(h, replaced)]
    kept.append(entry)
    return kept[-SESSION_HISTORY_MAX:]


def short_session(session: Any, tail: int = 8) -> Optional[str]:
    """The last ``tail`` characters of the session value, for ``who``/``me`` and the tree."""
    key = session_key(session)
    if key is None:
        return None
    value = key[1]
    return value if len(value) <= tail else "\u2026" + value[-tail:]


#: A pane that keeps reporting different harness sessions is not restarting: it
#: is flapping -- two agent processes on one terminal, or a harness rewriting
#: the session in place. Every reading used to be adopted as a restart
#: (generation + 1, fresh briefing), so one flap became a briefing storm that
#: the pending-brief dedupe then logged forever without delivering anything.
#: A changed value is now a CANDIDATE: it is adopted only when the same value
#: is reported twice in a row. A real restart is stable and passes on the next
#: poll; a flap alternates and never does. ``bind`` clears the candidate.
SESSION_GUARD_WINDOW_S = 180.0
SESSION_GUARD_STABLE_HITS = 2


def _guard_ts(value: Any) -> Optional[float]:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def session_guard_verdict(member: Any, live_session: Any, now: Optional[float] = None) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Whether a changed live session is confirmed as a restart, or still a flap.

    ``member`` is a roster record (a ``Member`` or its JSON dict). Returns
    ``(hold, guard)``:

    * ``hold`` False -- adopt (generation + 1, re-brief); ``guard`` is None.
    * ``hold`` True -- leave the session, the generation and the briefing
      alone; persist ``guard`` as the candidate being watched.

    A candidate is confirmed when the same value arrives twice in a row. The
    window expiring discards a candidate, so a stale half-seen value cannot
    authorise a restart minutes later.
    """
    get = member.get if isinstance(member, dict) else (lambda key, default=None: getattr(member, key, default))
    if live_session is None or same_session_value(get("session"), live_session):
        return False, None  # the recorded value again: settled, drop any candidate
    key = session_key(live_session)
    value = key[1] if key is not None else None
    if value is None:
        return False, None
    now = time.time() if now is None else float(now)
    state = get("session_guard")
    state = dict(state) if isinstance(state, dict) else {}
    last = _guard_ts(state.get("last"))
    if state and (last is None or now - last > SESSION_GUARD_WINDOW_S):
        state = {}
    if state.get("value") == value:
        hits = int(state.get("hits") or 0) + 1
    else:
        hits = 1
        state = {"value": value, "since": now_iso()}
    if hits >= SESSION_GUARD_STABLE_HITS:
        return False, None  # the same value again: a real restart
    return True, {"value": value, "hits": hits, "since": state.get("since") or now_iso(), "last": now_iso()}




def resume_argv(session: Any) -> List[str]:
    """The exact command that reopens ``session`` (``RESUME_COMMANDS``); refuses what it cannot name."""
    key = session_key(session)
    if key is None:
        raise HerdrTeamError("session_unknown", "no harness session is recorded for this member", EXIT_REFUSED, {"hint": "the member's harness must report its session to Herdr (herdr integration install <kind>); see who"})
    source, value = key
    entry = RESUME_COMMANDS.get(source)
    if entry is None:
        raise HerdrTeamError("session_unsupported", "no resume command is known for {} sessions".format(source), EXIT_REFUSED, {"source": source, "supported": sorted(RESUME_COMMANDS)})
    agent, ref_kinds, template = entry
    reported = session.get("agent") if isinstance(session, dict) else None
    if isinstance(reported, str) and reported and reported != agent:
        # Herdr only ever pairs a source with its own agent (``is_official_agent_source``); a
        # mismatch is a report Herdr would not have issued, so resuming it would be a guess.
        raise HerdrTeamError("session_unsupported", "{} is not the agent Herdr pairs with {}".format(reported, source), EXIT_REFUSED, {"source": source, "agent": reported, "expected": agent})
    ref_kind = session.get("kind") if isinstance(session, dict) and session.get("kind") in SESSION_REF_KINDS else "id"
    if ref_kind not in ref_kinds:
        raise HerdrTeamError("session_unsupported", "{} sessions are not identified by a {}".format(source, ref_kind), EXIT_REFUSED, {"source": source, "kind": ref_kind, "expected": list(ref_kinds)})
    problem = session_value_problem(value, ref_kind)
    if problem is not None:
        raise HerdrTeamError("session_unknown", "the recorded session {} {}".format(ref_kind, problem), EXIT_REFUSED, {"source": source, "kind": ref_kind})
    return [part.replace("{id}", value) for part in template]


# --------------------------------------------------------------------------
# model


@dataclass
class Member:
    name: str
    role: str
    kind: str
    terminal_id: Optional[str]
    #: Stable principal identifier across teams. Defaults to terminal_id if not set.
    #: Used for cross-team identity resolution (W-57).
    principal_id: Optional[str] = None
    pane_id: Optional[str] = None
    workspace_id: Optional[str] = None
    tab_id: Optional[str] = None
    label: Optional[str] = None
    cwd: Optional[str] = None
    brief: Optional[str] = None
    managed: bool = False
    session: Optional[Dict[str, Any]] = None
    status: str = "active"
    generation: int = 1
    delivery: str = "nudge"
    #: Whether this member takes team briefings (the join briefing, the re-brief after a new
    #: session, and any briefing queued for it). False means the daemon never types a briefing
    #: into this member's pane; nudges, board posts and the rest of the delivery path are
    #: untouched. It rides a rename and dies with the member, so there is no stale name to
    #: clean up. Set with ``herdr-synapse briefings <name> --off``.
    briefings_enabled: bool = True
    verified_kind: bool = False
    joined_at: Optional[str] = None
    last_seen_at: Optional[str] = None
    briefed_at: Optional[str] = None
    briefing_seq: Optional[int] = None
    #: The generation the last briefing landed in. Together with ``briefed_at`` it makes
    #: briefings exactly-once per session: a member gets one briefing per generation, and
    #: repeated triggers (restart storms, duplicate jobs, hook + reconcile racing) drop.
    briefing_generation: Optional[int] = None
    charter_seq_acked: Optional[int] = None
    #: Revision of this member's instructions document, bumped on every write,
    #: and the revision it last acknowledged. Same shape as the charter's pair,
    #: so ``who`` can say ``instructions: stale`` the way it says ``charter: stale``.
    instructions_seq: int = 0
    instructions_seq_acked: Optional[int] = None
    rules_seq_acked: Optional[int] = None
    #: The team-manager flag. More than one member may hold it (co-managers);
    #: the first in roster order is the primary one, the name a surface shows
    #: when it has room for a single name. A boolean on the member and not a
    #: name in ``Team.config`` on purpose: a rename carries it and a removal
    #: drops it, so there is no stale name to clean up anywhere.
    manager: bool = False
    #: Which model and how much thinking this member runs with (0.14.0). Both
    #: optional and harness-native (``herdr_team.models``); None falls through
    #: to the team default for the kind, then to the harness's own default.
    model: Optional[str] = None
    effort: Optional[str] = None
    #: The harness's named setup this member launches with (0.20): an OpenCode
    #: or Claude Code agent, or a Codex profile (``models.PROFILE_FLAGS``).
    #: None means the harness's own default.
    profile: Optional[str] = None
    #: Next-launch override; None inherits the team default, which defaults to YOLO.
    permissions: Optional[str] = None
    #: Optional ownership link; manual members never get autonomous staffing restrictions.
    staffing: Optional[Dict[str, Any]] = None
    previous_names: List[Dict[str, Any]] = field(default_factory=list)
    #: Durable create-and-replace operation; completed records retain recovery information.
    swap: Optional[Dict[str, Any]] = None
    agent_history: List[Dict[str, Any]] = field(default_factory=list)
    #: Earlier conversations of this member's agent, recorded when a new one
    #: replaced them (``remember_session``). Exact references, never read by
    #: delivery or identity; ``search --history`` is the one consumer.
    session_history: List[Dict[str, Any]] = field(default_factory=list)
    #: Restart-adoption guard for a pane whose reported session keeps changing
    #: (``session_guard_verdict``). A dict while a change is being watched, None
    #: once the session is settled.
    session_guard: Optional[Dict[str, Any]] = None
    #: Roles this member held before (``{"role", "retired_at"}``), oldest first;
    #: written by ``herdr-synapse role``. The party key uses the CURRENT role.
    previous_roles: List[Dict[str, Any]] = field(default_factory=list)

    def __post_init__(self):
        # W-57: principal_id defaults to terminal_id for backward compatibility
        if self.principal_id is None and self.terminal_id is not None:
            self.principal_id = self.terminal_id

    @property
    def is_human(self) -> bool:
        return self.kind == "human"

    def to_json(self) -> Dict[str, Any]:
        obj: Dict[str, Any] = {
            "name": self.name,
            "role": self.role,
            "kind": self.kind,
            "terminal_id": self.terminal_id,
            "pane_id": self.pane_id,
            "workspace_id": self.workspace_id,
            "tab_id": self.tab_id,
            "label": self.label,
            "cwd": self.cwd,
            "brief": self.brief,
            "managed": bool(self.managed),
            "session": self.session,
            "status": self.status,
            "generation": int(self.generation),
            "delivery": self.delivery,
            "verified_kind": bool(self.verified_kind),
            "joined_at": self.joined_at,
            "last_seen_at": self.last_seen_at,
            "briefed_at": self.briefed_at,
            "briefing_seq": self.briefing_seq,
            "briefing_generation": self.briefing_generation,
            "charter_seq_acked": self.charter_seq_acked,
            "instructions_seq": int(self.instructions_seq or 0),
            "instructions_seq_acked": self.instructions_seq_acked,
            "rules_seq_acked": self.rules_seq_acked,
            "manager": bool(self.manager),
        }
        if self.principal_id is not None:
            obj["principal_id"] = self.principal_id
        if not self.briefings_enabled:
            # Written only when the member asked for silence, so a roster that never uses the
            # switch keeps its exact shape (and its diffs stay empty).
            obj["briefings_enabled"] = False
        if self.model:
            obj["model"] = self.model
        if self.effort:
            obj["effort"] = self.effort
        if self.profile:
            obj["profile"] = self.profile
        if self.permissions is not None:
            obj["permissions"] = self.permissions
        if self.staffing:
            obj["staffing"] = dict(self.staffing)
        if self.previous_names:
            obj["previous_names"] = [dict(p) for p in self.previous_names]
        if self.swap:
            obj["swap"] = self.swap
        if self.agent_history:
            obj["agent_history"] = self.agent_history
        if self.session_history:
            obj["session_history"] = self.session_history
        if self.session_guard:
            obj["session_guard"] = dict(self.session_guard)
        if self.previous_roles:
            obj["previous_roles"] = [dict(r) for r in self.previous_roles]
        return obj

    @classmethod
    def from_json(cls, obj: Dict[str, Any]) -> "Member":
        if not isinstance(obj, dict) or not isinstance(obj.get("name"), str):
            raise HerdrTeamError("roster_corrupt", "member entry has no name", EXIT_REFUSED)
        status = obj.get("status") or "active"
        if status not in STATUSES:
            status = "unbound"
        delivery = obj.get("delivery") or "nudge"
        if delivery not in DELIVERIES:
            delivery = "nudge"
        previous = obj.get("previous_names") or []
        return cls(
            name=obj["name"],
            role=str(obj.get("role") or ""),
            kind=str(obj.get("kind") or "unknown"),
            terminal_id=obj.get("terminal_id"),
            principal_id=obj.get("principal_id"),
            pane_id=obj.get("pane_id"),
            workspace_id=obj.get("workspace_id"),
            tab_id=obj.get("tab_id"),
            label=obj.get("label"),
            cwd=obj.get("cwd"),
            brief=obj.get("brief"),
            managed=bool(obj.get("managed", False)),
            session=obj.get("session") if isinstance(obj.get("session"), dict) else None,
            status=status,
            generation=int(obj.get("generation") or 1),
            delivery=delivery,
            briefings_enabled=bool(obj.get("briefings_enabled", True)),
            verified_kind=bool(obj.get("verified_kind", False)),
            joined_at=obj.get("joined_at"),
            last_seen_at=obj.get("last_seen_at"),
            briefed_at=obj.get("briefed_at"),
            briefing_seq=obj.get("briefing_seq"),
            # Migration: a record written before the once-per-generation guard has
            # ``briefed_at`` but no generation. The one briefing it already got was
            # for the generation it is in, so backfill that instead of re-briefing
            # every existing member once when the daemon upgrades.
            briefing_generation=(
                obj.get("briefing_generation") if isinstance(obj.get("briefing_generation"), int)
                else (int(obj.get("generation") or 1) if obj.get("briefed_at") else None)
            ),
            charter_seq_acked=obj.get("charter_seq_acked"),
            instructions_seq=int(obj.get("instructions_seq") or 0),
            instructions_seq_acked=obj.get("instructions_seq_acked"),
            rules_seq_acked=obj.get("rules_seq_acked"),
            manager=bool(obj.get("manager", False)),
            model=str(obj["model"]) if isinstance(obj.get("model"), str) and obj.get("model") else None,
            effort=str(obj["effort"]) if isinstance(obj.get("effort"), str) and obj.get("effort") else None,
            profile=str(obj["profile"]) if isinstance(obj.get("profile"), str) and obj.get("profile") else None,
            permissions=obj.get("permissions"),
            staffing=dict(obj["staffing"]) if isinstance(obj.get("staffing"), dict) else None,
            previous_names=[dict(p) for p in previous if isinstance(p, dict)],
            swap=obj.get("swap") if isinstance(obj.get("swap"), dict) else None,
            agent_history=[dict(p) for p in obj.get("agent_history", []) if isinstance(p, dict)],
            session_history=[dict(p) for p in obj.get("session_history") or [] if isinstance(p, dict)],
            session_guard=dict(obj["session_guard"]) if isinstance(obj.get("session_guard"), dict) else None,
            previous_roles=[dict(p) for p in obj.get("previous_roles") or [] if isinstance(p, dict)],
        )

    def retired_name_active(self, name: str, now: Optional[float] = None) -> bool:
        """True when ``name`` was this member's name less than ``NAME_HISTORY_TTL_S`` ago."""
        current = time.time() if now is None else now
        for entry in self.previous_names:
            if entry.get("name") != name:
                continue
            retired = parse_iso(entry.get("retired_at"))
            if retired is None or current - retired <= NAME_HISTORY_TTL_S:
                return True
        return False


def briefings_enabled(member: Any) -> bool:
    """Whether this member takes team briefings (the join brief, the re-brief, a queued brief).

    The switch is opt-out: a member record without the key is on, so only the seats that
    asked for silence carry it. Accepts a :class:`Member` or the raw member dict.
    """
    if isinstance(member, Member):
        return bool(member.briefings_enabled)
    if isinstance(member, dict):
        return bool(member.get("briefings_enabled", True))
    return True


@dataclass
class Team:
    team: str
    socket: str
    state_dir: str
    created_at: str
    naming: str = "prefixed"  # or "plain"
    revision: int = 0
    charter: Optional[Dict[str, Any]] = None
    members: List[Member] = field(default_factory=list)
    schema: int = SCHEMA_VERSION
    #: ``{"name_policy": "adopt"|"enforce", "default_team": ...}``; optional.
    config: Dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> Dict[str, Any]:
        obj: Dict[str, Any] = {
            "schema": int(self.schema),
            "team": self.team,
            "created_at": self.created_at,
            "socket": self.socket,
            "state_dir": self.state_dir,
            "naming": self.naming,
            "revision": int(self.revision),
            "charter": dict(self.charter) if self.charter else None,
            "members": [m.to_json() for m in self.members],
        }
        if self.config:
            obj["config"] = dict(self.config)
        return obj

    @classmethod
    def from_json(cls, obj: Dict[str, Any]) -> "Team":
        if not isinstance(obj, dict) or not isinstance(obj.get("team"), str):
            raise HerdrTeamError("roster_corrupt", "team.json has no team name", EXIT_REFUSED)
        schema = int(obj.get("schema") or SCHEMA_VERSION)
        if schema > SCHEMA_VERSION:
            raise HerdrTeamError("roster_schema_unsupported", "team.json schema {} is newer than this plugin".format(schema), EXIT_REFUSED, {"schema": schema})
        naming = obj.get("naming") or "prefixed"
        if naming not in NAMING_MODES:
            naming = "prefixed"
        members_raw = obj.get("members") or []
        members = [Member.from_json(m) for m in members_raw if isinstance(m, dict)]
        charter = obj.get("charter") if isinstance(obj.get("charter"), dict) else None
        config = obj.get("config") if isinstance(obj.get("config"), dict) else {}
        return cls(
            team=obj["team"],
            socket=str(obj.get("socket") or ""),
            state_dir=str(obj.get("state_dir") or ""),
            created_at=str(obj.get("created_at") or ""),
            naming=naming,
            revision=int(obj.get("revision") or 0),
            charter=charter,
            members=members,
            schema=schema,
            config=dict(config),
        )

    # -- lookups ---------------------------------------------------------------

    def find(self, name_or_terminal: str) -> Optional[Member]:
        """By current name, by ``terminal_id``, or by a name retired under 10 minutes ago.

        A live member always wins over a ``left`` tombstone carrying the same
        name or terminal. ``add`` only refuses duplicates among non-left
        members (:meth:`Roster.add_member`), so a name may legitimately be
        reused after a remove; resolving to the tombstone made ``remove``,
        ``rename`` and ``brief --set`` act on the wrong entry and report
        success while the live member kept its name.
        """
        if not name_or_terminal:
            return None
        for tombstones in (False, True):
            for match in (
                lambda m: m.name == name_or_terminal,
                lambda m: bool(m.terminal_id) and m.terminal_id == name_or_terminal,
                lambda m: m.retired_name_active(name_or_terminal),
            ):
                for member in self.members:
                    if (member.status == "left") is tombstones and match(member):
                        return member
        return None

    def find_by_terminal(self, terminal_id: Optional[str], include_left: bool = False) -> Optional[Member]:
        if not terminal_id:
            return None
        for member in self.members:
            if member.terminal_id == terminal_id and (include_left or member.status != "left"):
                return member
        return None

    def holders(self, role: str) -> List[Member]:
        return [m for m in self.members if m.role == role and m.status != "left"]

    def managers(self) -> List[Member]:
        """Every current team manager, in roster order.

        A team may have co-managers: any of them may assign, rule and speak
        for the team. The first is the primary one (``manager()``), the name a
        surface shows when it has room for one. The human operator is never a
        manager, and a member that left is not one any more.
        """
        return [m for m in self.members if m.manager and m.status != "left" and not m.is_human]

    def manager(self) -> Optional[Member]:
        """The primary manager (the first designated one), when there is one."""
        holders = self.managers()
        return holders[0] if holders else None

    def is_manager(self, name: str) -> bool:
        """Is ``name`` a current manager of this team (primary or co-manager)?"""
        return any(member.name == name for member in self.managers())

    def agents(self) -> List[Member]:
        """Non-human members that have not left."""
        return [m for m in self.members if not m.is_human and m.status != "left"]

    def names(self) -> List[str]:
        return [m.name for m in self.members if m.status != "left"]

    @property
    def color_slot(self) -> Optional[int]:
        """``config.color_slot``: which sidebar colour this team's members are stamped with."""
        return color_slot_of({"config": self.config})

    @property
    def name_policy(self) -> str:
        policy = self.config.get("name_policy")
        return NAME_POLICY_ENFORCE if policy == NAME_POLICY_ENFORCE else NAME_POLICY_ADOPT

    @property
    def pane_labels(self) -> bool:
        """``config.pane_labels``: may Synapse write ``team:<team>/<role>`` onto a pane?

        Off by default, for the same reason ``agent_names`` is. A pane's label
        is text the operator reads and types in the harness, so writing one is
        an overwrite of the name the operator chose -- not a restore. On by
        default, a team created from any old template would silently start
        renaming panes, which is exactly the behaviour operators reported as
        "Synapse renaming my panes" (live 2026-12-04/05).

        Rehydration does not need the label: ``rehydrate_match`` resolves on the
        harness session first (the only key that survives a Herdr restart),
        then ``terminal_id``, ``pane_id``, exact name and the owner-gated
        fingerprint -- in that order. The label is step (b), an accelerator, not
        the anchor. With this off, the panes keep exactly the names the operator
        typed and every member still re-binds.

        Set it to ``true`` only for a team whose panes Synapse may name.
        """
        return self.config.get("pane_labels") is True

    @property
    def agent_names(self) -> bool:
        """``config.agent_names``: may the reconcile rewrite an **agent's** name?

        Off by default, and this is the important default. The reconcile used to
        restore ``member.name`` onto any pane Herdr reported with ``name: null``,
        which is every pane for ~a second after a Herdr restart. On a machine
        where the operator names agents by hand, that is not a restore: it is an
        overwrite of the name the operator chose, and the pane shows it in the
        harness's own title (live 2026-12-04: 30 renames within 2 s of
        ``app.startup``; the operator reports it as "Claude Code renaming
        itself"). With this off, an agent's own name is authoritative: Synapse
        adopts it (``adoptable_name``) and never writes one outward. The three
        explicit commands -- ``join`` of a fresh spawn, ``rename``, ``bind`` --
        still name agents, because those are requested rather than inferred.
        """
        return self.config.get("agent_names") is True


# --------------------------------------------------------------------------
# grammar


def _reserved_reason(name: str) -> Optional[str]:
    if name in RESERVED_NAMES:
        return "reserved word"
    if name in KIND_LABELS:
        return "agent kind label"
    if name in KIND_ALIASES:
        return "agent kind alias"
    return None


def validate_role(role: str, allow_kind_label: bool = False) -> str:
    """Grammar plus reserved-word refusal (``role_invalid``); kind labels only with ``allow_kind_label``.

    Plan 5.5 lets ``--from-workspace`` default a role to the kind label while
    plan 12 refuses a role equal to a kind label; the resolution (docs/cli.md):
    a kind label is an acceptable role under *prefixed* naming, where the
    member name stays ``<team>-<kind>`` and can never be mistaken for a kind.
    Reserved words (``human``, ``all``, ``me`` ...) are refused always.
    """
    if not isinstance(role, str) or not ROLE_NAME_RE.match(role):
        text = role if isinstance(role, str) else ""
        if len(text) > MAX_ROLE_CHARS:
            detail = "yours is {} characters".format(len(text))
        elif not text or not ("a" <= text[0] <= "z"):
            detail = "it must start with a lowercase letter"
        else:
            detail = "no spaces or other characters"
        raise HerdrTeamError("role_invalid", "role: lowercase letters, digits, - and _, up to {} characters ({})".format(MAX_ROLE_CHARS, detail), EXIT_REFUSED, {"role": role})
    reason = _reserved_reason(role)
    if reason and (not allow_kind_label or reason == "reserved word"):
        raise HerdrTeamError("role_invalid", "role {!r} is a {}".format(role, reason), EXIT_REFUSED, {"role": role, "reason": reason})
    return role


def validate_member_name(name: str) -> str:
    """Grammar, reserved words, kind labels (``name_invalid`` / ``name_reserved``)."""
    if not isinstance(name, str) or not MEMBER_NAME_RE.match(name):
        raise HerdrTeamError(
            "name_invalid",
            "name must start with a lowercase letter and contain only lowercase letters, digits, '-' or '_' (1-32 characters)",
            EXIT_REFUSED,
            {"name": name},
        )
    reason = _reserved_reason(name)
    if reason:
        raise HerdrTeamError("name_reserved", "name {!r} is a {}".format(name, reason), EXIT_REFUSED, {"name": name, "reason": reason})
    return name


#: Leading role segments dropped first when ``<team>-<role>`` must be shortened: kind labels and the default suffix.
GENERIC_ROLE_SEGMENTS = frozenset({"dev", "agent"})


#: Smallest role tail kept in a member name. Below this the name stops saying
#: what the member is *for*, which is the whole point of the suffix.
MIN_ROLE_TAIL = 4


def fit_member_name(team: str, role: str, cap: int = 32) -> str:
    """``<team>-<role>`` fitted to ``cap`` (Herdr caps agent names at 32 bytes).

    ``red-dev`` + ``opencode-dev-brainstormer`` is 33 characters; a cut
    mid-word gave ``red-dev-opencode-dev-brainstorme``. Dropping leading
    segments until it fits, then the generic ones (kind labels, ``dev``),
    gives ``red-dev-brainstormer``.

    The role always survives. Trimming the role alone was enough while team
    names were capped at 15, but a longer team could consume the whole budget
    and every member of that team collapsed to the same truncated team string
    — identical names for different members. So once the role is as short as
    it usefully goes, the *team* prefix gives way instead, dropping whole
    trailing segments before it resorts to a hard clip.
    """
    full = "{}-{}".format(team, role)
    if len(full) <= cap:
        return full
    segments = [s for s in role.split("-") if s]
    while len(segments) > 1 and len("{}-{}".format(team, "-".join(segments))) > cap:
        segments.pop(0)
    while len(segments) > 1 and (segments[0] in GENERIC_ROLE_SEGMENTS or segments[0] in KIND_LABELS):
        segments.pop(0)
    tail = "-".join(segments)
    fitted = "{}-{}".format(team, tail)
    if len(fitted) <= cap:
        return fitted

    # The team is too long to leave room. Shorten it, keeping leading segments.
    budget = cap - len(tail) - 1
    if budget < MIN_ROLE_TAIL:
        # Nothing readable fits either way: split the budget and clip both.
        head = max(MIN_ROLE_TAIL, (cap - 1) // 2)
        return "{}-{}".format(team[:head], tail)[:cap].rstrip("-_")
    team_segments = [s for s in team.split("-") if s]
    prefix = team_segments[0] if team_segments else team
    for extra in team_segments[1:]:
        candidate = "{}-{}".format(prefix, extra)
        if len(candidate) > budget:
            break
        prefix = candidate
    if len(prefix) > budget:
        prefix = prefix[:budget]
    return "{}-{}".format(prefix.rstrip("-_"), tail)[:cap].rstrip("-_")


def derive_name(team: str, role: str, naming: str = "prefixed") -> str:
    """``<team>-<role>`` (or ``<role>`` with plain naming), validated.

    A kind-label role is fine when prefixed (``t-claude``); with plain naming
    the derived name would *be* the kind label, which ``validate_member_name``
    refuses.
    """
    validate_team_name(team)
    validate_role(role, allow_kind_label=(naming != "plain"))
    if naming == "plain":
        return validate_member_name(role)
    # A long role still gets a valid, readable default (``fit_member_name``).
    return validate_member_name(fit_member_name(team, role))


def suffixed_name(name: str, ordinal: int) -> str:
    """``<name>-<ordinal>`` when it fits under the cap; ``name_too_long`` otherwise."""
    suffix = "-{}".format(int(ordinal))
    if len(name) + len(suffix) > MAX_NAME_CHARS:
        raise HerdrTeamError(
            "name_too_long",
            "cannot suffix {!r}: {} exceeds {} characters; pick a shorter role or use --names plain".format(name, name + suffix, MAX_NAME_CHARS),
            EXIT_REFUSED,
            {"name": name, "suffix": suffix},
        )
    return name + suffix


def unique_name(base: str, taken: Iterable[str]) -> str:
    """``base`` when free, else ``base-2`` when the cap allows; refuses beyond ``-2``."""
    used = set(taken)
    if base not in used:
        return base
    candidate = suffixed_name(base, 2)
    if candidate in used:
        raise HerdrTeamError("name_taken", "both {!r} and {!r} are in use; choose a name explicitly".format(base, candidate), EXIT_REFUSED, {"name": base})
    return candidate


def label_for(team: str, role: str, name: Optional[str] = None, *, shared: bool = False) -> str:
    """``team:<team>/<role>``, or ``team:<team>/<name>`` for a role two members hold.

    A label is a matching key during rehydration (``rehydrate_match`` step b), so
    two members carrying one label are indistinguishable the moment a Herdr
    restart drops agent names: the matcher binds them to whichever panes it
    iterates first, and the daemon then renames each onto the wrong agent (live
    2026-12-04: three ``builder`` members took three arbitrary panes in one
    pass). Names are unique inside a team (``name_owner``), so a shared role
    falls back to the name; a role held once keeps the short label the operator
    already reads.
    """
    tail = name if shared and name else role
    return "team:{}/{}".format(team, tail)


def _member_field(member: Any, key: str) -> Any:
    """``key`` from a roster dict or a ``Member``: both shapes reach these helpers."""
    if isinstance(member, dict):
        return member.get(key)
    return getattr(member, key, None)


def role_is_shared(role: Any, members: Iterable[Any], *, adding: bool = False) -> bool:
    """True when more than one live member holds ``role``.

    ``adding`` counts the member that is not in ``members`` yet, which is the
    shape a join or a spawn has when it builds its label before the roster write.
    """
    if not isinstance(role, str) or not role:
        return False
    count = sum(
        1 for member in members
        if _member_field(member, "role") == role
        and _member_field(member, "status") != "left"
        and _member_field(member, "kind") != "human"
    )
    return count + (1 if adding else 0) > 1


def label_for_member(team: str, role: Any, name: Any, members: Iterable[Any], *, adding: bool = False) -> str:
    """The label one member should carry, given the team's other members."""
    role_text = str(role or "")
    shared = role_is_shared(role_text, members, adding=adding)
    return label_for(team, role_text, str(name) if isinstance(name, str) else None, shared=shared)


def name_owner(members: Iterable[Any], name: str, exclude: Any = None) -> Optional[Any]:
    """The other live member already holding ``name``, if any: the one-name-per-team guard.

    ``Roster._adopt_rename_locked`` refuses a rename onto a name in use, but the
    daemon and the hook adopt whatever name a live pane reports, so a rename
    could still land two members on one name (live 2026-12-04: ``director-2``
    adopted ``director-plan`` while a ``director-plan`` existed). A duplicated
    name makes ``by_name`` and ``TeamState.member`` resolve to different records,
    so the reconcile can never converge -- it rewrote the same ``pane.rename``
    every four seconds for hours. Both adoption paths refuse through here.
    """
    for member in members:
        if member is exclude:
            continue
        if _member_field(member, "name") != name:
            continue
        if _member_field(member, "status") == "left" or _member_field(member, "kind") == "human":
            continue
        return member
    return None


_LABEL_RE = re.compile(r"^team:([a-z][a-z0-9_-]{0,14})/([a-z][a-z0-9_-]{0,31})\Z")


def parse_label(label: Optional[str]) -> Optional[Tuple[str, str]]:
    """``team:<team>/<role>`` -> ``(team, role)``."""
    if not label:
        return None
    match = _LABEL_RE.match(label)
    if not match:
        return None
    return match.group(1), match.group(2)


def _normalize_member_name(value: Any) -> Optional[str]:
    """A pane's human-facing name as a legal member name, or ``None``.

    ``terminal_title_stripped`` and the operator's pane label are display text:
    ``Git-Plan``, ``oc-synapse-runner3``, ``Process-Skills2``. Herdr's agent-name
    grammar is lowercase, so the roster stores the lowered form. A value that
    still fails the grammar after that (a prose title, an empty string) is not a
    name and must not be invented -- ``None`` means "adopt nothing".
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    lowered = text.lower()
    if not MEMBER_NAME_RE.match(lowered):
        return None
    try:
        validate_member_name(lowered)
    except HerdrTeamError:
        return None
    return lowered


def adoptable_name(agent: Optional[Dict[str, Any]], pane: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """The name the operator is actually reading for this agent, as a member name.

    In priority order: the agent's own live name (Herdr's ``agent.name``, which
    is what the harness shows and what ``/rename`` set), then the pane's
    ``terminal_title_stripped``, then the operator's pane label.

    This is the *adoption* source, never a write target. Live 2026-12-04: 20 of
    39 agents carried ``agent.name: null`` while their pane label and terminal
    title held the operator's real names (``wA:p4F`` -- ``agent.name=None``,
    label ``git-helper1``). The reconcile treated the empty agent name as "the
    pane lost its name, restore the roster's"; the roster name was the stale
    copy. Reading the operator's name from the pane is what makes Synapse follow
    the operator instead of overwriting them.
    """
    for source in (
        (agent or {}).get("name"),
        (pane or {}).get("terminal_title_stripped"),
        (pane or {}).get("label"),
        (pane or {}).get("terminal_title"),
    ):
        name = _normalize_member_name(source)
        if name is not None:
            return name
    return None


def parse_name_taken_candidates(message: str) -> List[Dict[str, str]]:
    """Tolerant parse of Herdr's ``agent_name_taken`` message; stops on the first malformed piece."""
    out: List[Dict[str, str]] = []
    marker = "candidates:"
    idx = message.find(marker)
    if idx < 0:
        return out
    for chunk in message[idx + len(marker):].split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        entry: Dict[str, str] = {}
        for token in chunk.split():
            if "=" not in token:
                break
            key, _, value = token.partition("=")
            entry[key] = value
        if not entry.get("terminal_id"):
            break
        out.append(entry)
    return out


# --------------------------------------------------------------------------
# persistence


def load_team(team_paths: TeamPaths) -> Team:
    return Team.from_json(store.RosterStore(team_paths).load())


def save_team(team_paths: TeamPaths, team: Team, expected_revision: Optional[int] = None) -> Team:
    """Temp + rename under ``team.lock`` with a revision check; ``roster_conflict`` when it moved."""
    doc = store.RosterStore(team_paths).save(team.to_json(), expected_revision)
    team.revision = int(doc.get("revision") or 0)
    return team


def update_team(team_paths: TeamPaths, mutate: Callable[[Team], Any], retries: int = _SAVE_RETRIES) -> Team:
    """Lock, load, ``mutate(team)``, save with the loaded revision; retries on conflict."""

    def mutate_doc(doc: Dict[str, Any]) -> None:
        team = Team.from_json(doc)
        mutate(team)
        fresh = team.to_json()
        doc.clear()
        doc.update(fresh)

    return Team.from_json(store.RosterStore(team_paths).update(mutate_doc, retries=retries))


def create_team(layout: Layout, name: str, naming: str = "prefixed", charter: Optional[Dict[str, Any]] = None, reuse: bool = False, expected_exists: Optional[bool] = None) -> Team:
    """Write a fresh ``team.json`` (with the human member); ``team_exists`` unless ``reuse``."""
    validate_team_name(name)
    if naming not in NAMING_MODES:
        raise HerdrTeamError("usage", "naming must be prefixed or plain", 2, {"naming": naming})
    team_paths = layout.team(name)
    ensure_team_dirs(team_paths)
    with store.team_lock(team_paths):
        existing = store.read_json(team_paths.team_json, default=None)
        if expected_exists is not None and (existing is not None) != expected_exists:
            raise HerdrTeamError("team_changed", "team {!r} changed during creation planning; retry so its leader requirement is checked again".format(name), EXIT_REFUSED, {"team": name})
        if existing is not None:
            if not reuse:
                raise HerdrTeamError("team_exists", "team {!r} already exists (use --reuse)".format(name), EXIT_REFUSED, {"team": name})
            return Team.from_json(existing)
        team = Team(
            team=name,
            socket=os.fspath(layout.socket),
            state_dir=os.fspath(layout.state_root.path),
            created_at=now_iso(),
            naming=naming,
            revision=0,
            charter=charter,
            members=[Member(name="human", role="operator", kind="human", terminal_id=None, status="active", joined_at=now_iso())],
        )
        doc = store.RosterStore(team_paths)._save_locked(team.to_json(), None)
        team.revision = int(doc.get("revision") or 0)
        return team


def list_teams(layout: Layout) -> List[Dict[str, Any]]:
    """``[{"team", "members", "socket", "running", "team_dir", "default"}]`` for the ``teams`` command."""
    session = layout.session
    default_team = None
    console = store.read_json(session.console_json, default=None)
    if isinstance(console, dict):
        default_team = console.get("default_team")
    out: List[Dict[str, Any]] = []
    for name in session.list_teams():
        team_paths = session.team(name)
        try:
            team = load_team(team_paths)
        except HerdrTeamError:
            continue
        sock = team.socket
        running = bool(sock) and os.path.exists(sock)
        out.append({
            "team": name,
            "members": len([m for m in team.members if m.status != "left"]),
            "socket": sock,
            "running": running,
            "default": default_team == name if default_team else len(session.list_teams()) == 1,
            "team_dir": os.fspath(team_paths.root),
        })
    return out


def check_session(layout: Layout, team: Team, allow_mismatch: bool = False) -> None:
    """``team_session_mismatch`` when the resolved socket differs from ``team.json.socket``."""
    if not team.socket:
        return
    if os.path.realpath(team.socket) != os.fspath(layout.socket) and not allow_mismatch:
        raise HerdrTeamError(
            "team_session_mismatch",
            "team {!r} belongs to socket {} but this call resolved {}".format(team.team, team.socket, layout.socket),
            EXIT_REFUSED,
            {"team": team.team, "team_socket": team.socket, "socket": os.fspath(layout.socket)},
        )


# --------------------------------------------------------------------------
# pane records (panes/<terminal_id>.json = {team, name, gen})


def write_pane_record(session: SessionPaths, terminal_id: str, team: str, name: str, generation: int, agent_session: Optional[Dict[str, Any]] = None) -> Path:
    path = session.pane_record(terminal_id)
    ensure_dir(session.panes_dir)
    record: Dict[str, Any] = {"team": team, "name": name, "gen": int(generation)}
    if session_key(agent_session) is not None:
        record["session"] = dict(agent_session)  # type: ignore[arg-type]
    store.write_json(path, record)
    return path


def read_pane_record(session: SessionPaths, terminal_id: Optional[str]) -> Optional[Dict[str, Any]]:
    if not terminal_id:
        return None
    try:
        path = session.pane_record(terminal_id)
    except HerdrTeamError:
        return None
    doc = store.read_json(path, default=None)
    return doc if isinstance(doc, dict) else None


def remove_pane_record(session: SessionPaths, terminal_id: Optional[str]) -> bool:
    if not terminal_id:
        return False
    try:
        path = session.pane_record(terminal_id)
        os.unlink(path)
        return True
    except (HerdrTeamError, FileNotFoundError):
        return False


# --------------------------------------------------------------------------
# board helper (system records)


def member_roots(members: Iterable[Dict[str, Any]], home: Optional[str] = None) -> List[str]:
    """Distinct member ``cwd`` directories that exist, most common first; HOME (where a restart leaves a pane) is not a project root."""
    home_real = os.path.realpath(home or os.path.expanduser("~"))
    counts: Dict[str, int] = {}
    order: List[str] = []
    for member in members:
        cwd = member.get("cwd") if isinstance(member, dict) else None
        if not isinstance(cwd, str) or not cwd or member.get("kind") == "human" or member.get("status") in ("left",):
            continue
        try:
            if os.path.realpath(cwd) == home_real or not os.path.isdir(cwd):
                continue
        except OSError:
            continue
        if cwd not in counts:
            order.append(cwd)
        counts[cwd] = counts.get(cwd, 0) + 1
    return sorted(order, key=lambda c: (-counts[c], order.index(c)))


def system_record(event: str, text: str, to: Optional[Sequence[str]] = None, extra: Optional[Dict[str, Any]] = None, socket: Optional[str] = None) -> Dict[str, Any]:
    """A schema v1 board record with ``from:system``, ``kind:system`` (seq and ts assigned at append)."""
    record: Dict[str, Any] = {
        "v": 1, "seq": None, "ts": None, "from": "system", "from_label": None, "from_kind": None,
        "from_pane": None, "from_terminal": None, "from_gen": None,
        "origin": {"via": "system", "verified": True, "pid": os.getpid(), "ppid": os.getppid(), "workspace_id": None, "tab_id": None, "socket": socket},
        "to": list(to) if to else ["all"], "to_role": None, "kind": "system", "text": text, "refs": [],
        "reply_to": None, "retracts": None, "supersedes": None, "urgent": False, "ttl_ms": None,
        "truncated": False, "event": event, "relayed_for": None,
    }
    if extra:
        for key, value in extra.items():
            record[key] = value
    return record


def migrate_cursor(team_paths: TeamPaths, old_name: str, new_name: str) -> bool:
    """Carry a renamed member's read position to its new name.

    Every per-member artefact is keyed by name, so without this the new name
    has no cursor file, ``Cursors.get`` starts at seq 0 (``store.py``), and
    the member's next ``board --new`` replays the whole board. Best effort:
    a missing source, an existing target, or an unreadable file leaves the
    rename alone rather than failing it.
    """
    if old_name == new_name:
        return False
    try:
        source = team_paths.cursor(old_name)
        target = team_paths.cursor(new_name)
        if not source.is_file() or target.exists():
            return False
        doc = store.read_json(source, default=None)
        if not isinstance(doc, dict):
            return False
        store.write_json(target, doc)
        return True
    except (HerdrTeamError, OSError):
        return False


def migrate_operator_grant(session: SessionPaths, team: str, old_name: str, new_name: str) -> bool:
    """Carry a renamed member's operator delegation to its new name.

    A delegation is keyed ``team/member`` in ``operators.json``, so a rename
    that does not move it leaves the grant stranded under a name nobody holds:
    the member silently loses the authority the operator granted, and anybody
    who later takes the old name would inherit it. The delegation follows the
    person, the way the cursor and the pane record do.

    Best effort, like ``migrate_cursor``: a missing grant, an existing target
    grant, or an unreadable file leaves the rename alone rather than failing
    it.
    """
    if old_name == new_name:
        return False
    try:
        from herdr_team import operator as _operator

        grants = _operator.read(session)
        old_key = _operator._key(team, old_name)
        new_key = _operator._key(team, new_name)
        entry = grants.get(old_key)
        if not isinstance(entry, dict) or new_key in grants:
            return False
        moved = dict(entry, member=new_name)
        grants.pop(old_key, None)
        grants[new_key] = moved
        _operator._write(session, grants)
        return True
    except (HerdrTeamError, OSError, ValueError):
        return False


def append_system_record(team_paths: TeamPaths, event: str, text: str, to: Optional[Sequence[str]] = None, extra: Optional[Dict[str, Any]] = None, socket: Optional[str] = None) -> int:
    """Append a ``system`` record through ``store.BoardStore`` (plan 6.2 append sequence)."""
    record = system_record(event, text, to=to, extra=extra, socket=socket)
    return int(store.BoardStore(team_paths).append(dict(record)))


def read_board_records(team_paths: TeamPaths, event: Optional[str] = None) -> List[Dict[str, Any]]:
    """All board records (archive first), sorted by seq, optionally filtered by system ``event``."""
    records = list(store.BoardStore(team_paths).read(include_archive=True))
    if event is not None:
        records = [r for r in records if r.get("from") == "system" and r.get("kind") == "system" and r.get("event") == event]
    return records


# --------------------------------------------------------------------------
# claims


def _lock_teams(session: SessionPaths, names: Iterable[str]) -> List[store.FileLock]:
    locks: List[store.FileLock] = []
    try:
        for name in sorted(set(names)):
            team_paths = session.team(name)
            ensure_team_dirs(team_paths)
            locks.append(store.team_lock(team_paths).acquire())
    except BaseException:
        for lock in locks:
            lock.release()
        raise
    return locks


def claim_owner(layout: Layout, terminal_id: str, exclude_team: Optional[str] = None) -> Optional[Tuple[str, Member]]:
    """``(team, member)`` currently holding ``terminal_id`` in any team of the session, without locking."""
    for name in layout.session.list_teams():
        if name == exclude_team:
            continue
        try:
            team = load_team(layout.session.team(name))
        except HerdrTeamError:
            continue
        member = team.find_by_terminal(terminal_id)
        if member is not None:
            return name, member
    return None


def claim_check(layout: Layout, terminal_id: str, wanting_team: str, steal: bool = False) -> Optional[str]:
    """Return the team currently owning ``terminal_id`` (or None); raise ``member_claimed`` unless ``steal``.

    Takes ``team.lock`` of every team in the session (sorted) for the check
    so two concurrent ``create``/``add`` calls serialize on the same set.
    """
    validate_team_name(wanting_team)
    names = set(layout.session.list_teams())
    names.add(wanting_team)
    locks = _lock_teams(layout.session, names)
    try:
        owner = claim_owner(layout, terminal_id, exclude_team=wanting_team)
    finally:
        for lock in reversed(locks):
            lock.release()
    if owner is None:
        return None
    owner_team, member = owner
    if not steal:
        raise HerdrTeamError(
            "member_claimed",
            "terminal {} is already {!r} in team {!r} (use --steal to move it)".format(terminal_id, member.name, owner_team),
            EXIT_REFUSED,
            {"owner_team": owner_team, "member": member.name, "terminal_id": terminal_id},
        )
    return owner_team


def release_claim(layout: Layout, owner_team: str, terminal_id: str, reason: str, socket: Optional[str] = None) -> Optional[str]:
    """Mark the member holding ``terminal_id`` in ``owner_team`` as ``left`` and post ``member_gone``."""
    team_paths = layout.team(owner_team)
    gone: List[str] = []

    def mutate(team: Team) -> None:
        member = team.find_by_terminal(terminal_id)
        if member is not None:
            member.status = "left"
            member.last_seen_at = now_iso()
            gone.append(member.name)

    update_team(team_paths, mutate)
    if not gone:
        return None
    _clear_canvas_presence(team_paths, gone[0])
    append_system_record(team_paths, "member_gone", "{} left team {} ({})".format(gone[0], owner_team, reason), to=["all"], socket=socket)
    return gone[0]


def _clear_canvas_presence(team_paths: TeamPaths, name: str) -> None:
    """A member that leaves is no longer on the canvas: its presence file goes (best-effort; readers check the roster too)."""
    try:
        from herdr_team import canvas_presence

        canvas_presence.clear_member(team_paths, name)
    except (OSError, ValueError, HerdrTeamError):
        pass


# --------------------------------------------------------------------------
# token projection (data only; the caller executes)


@dataclass(frozen=True)
class TokenCommand:
    """One ``pane.report_metadata`` call: ``tokens`` with ``None`` values clear keys."""

    pane_id: str
    source: str
    tokens: Dict[str, Optional[str]]
    ttl_ms: Optional[int] = None

    def params(self) -> Dict[str, Any]:
        params: Dict[str, Any] = {"pane_id": self.pane_id, "source": self.source, "tokens": dict(self.tokens)}
        if self.ttl_ms is not None:
            params["ttl_ms"] = int(self.ttl_ms)
        return params

    def argv(self) -> List[str]:
        """The equivalent ``herdr pane report-metadata`` argv (for logs and dry runs)."""
        args = ["pane", "report-metadata", self.pane_id, "--source", self.source]
        for key, value in self.tokens.items():
            args.extend(["--token", "{}={}".format(key, value if value is not None else "")])
        if self.ttl_ms is not None:
            args.extend(["--ttl-ms", str(int(self.ttl_ms))])
        return args


def _clip_token_value(value: str) -> str:
    text = value.replace("\n", " ").replace("\r", " ").strip()
    if len(text) > TOKEN_VALUE_MAX_CHARS:
        text = text[:TOKEN_VALUE_MAX_CHARS]
    return text


def token_commands(member: Member, team: str, task_headline: Optional[str] = None, clear: bool = False, pane_id: Optional[str] = None, color_slot: Optional[Any] = None) -> List[TokenCommand]:
    """What to stamp on a member's pane (plan 5.3): identity without TTL, ``team_task`` with 120 s.

    The identity command also carries the team's colour slot, so the Agents sidebar can show the
    team name in the team's own colour. ``color_slot=None`` clears every slot, which is the right
    state before the daemon has assigned one.

    ``clear=True`` yields the commands that remove every key.
    """
    target = pane_id or member.pane_id
    if not target:
        return []
    if clear:
        cleared: Dict[str, Optional[str]] = {"team": None, "team_role": None}
        cleared.update(color_slot_tokens(None, None))
        return [
            TokenCommand(target, TOKEN_SOURCE_ROSTER, cleared),
            TokenCommand(target, TOKEN_SOURCE_TASK, {"team_task": None}),
            TokenCommand(target, TOKEN_SOURCE_CONTEXT, context_slot_tokens(None)),
        ]
    identity: Dict[str, Optional[str]] = {"team": _clip_token_value(team), "team_role": _clip_token_value(member.role)}
    identity.update(color_slot_tokens(team, color_slot))
    out = [TokenCommand(target, TOKEN_SOURCE_ROSTER, identity)]
    if task_headline:
        out.append(TokenCommand(target, TOKEN_SOURCE_TASK, {"team_task": _clip_token_value(task_headline)}, TASK_TOKEN_TTL_MS))
    return out


#: One sidebar token per context severity. Herdr styles a token cell from a
#: fixed colour and cannot colour by the value, and a sidebar row drops the
#: tokens with no value, so one key per severity is the only way a gauge can
#: change colour. The same trick as the team colour slots above.
CONTEXT_TOKENS: Tuple[str, ...] = ("team_context", "team_context_warn", "team_context_crit")
#: Which of them carries the value at each severity.
CONTEXT_TOKEN_BY_SEVERITY = {_usage.WARNING: "team_context_warn", _usage.CRITICAL: "team_context_crit"}


def context_slot_tokens(value: Optional[str], severity: Optional[str] = None) -> Dict[str, Optional[str]]:
    """The one context token holding ``value``, with every other one cleared.

    Sending all three on every stamp is what keeps the colour honest: a member
    that falls back under 75 % cannot keep the red cell it had at 91 %.
    """
    chosen = CONTEXT_TOKEN_BY_SEVERITY.get(str(severity or ""), CONTEXT_TOKENS[0])
    return {key: (_clip_token_value(value) if key == chosen and value else None) for key in CONTEXT_TOKENS}


def execute_token_commands(api: Any, commands: Iterable[TokenCommand]) -> List[Dict[str, Any]]:
    """Run the commands over the socket; a failure is recorded, never raised."""
    results: List[Dict[str, Any]] = []
    for command in commands:
        entry: Dict[str, Any] = {"pane_id": command.pane_id, "source": command.source, "ok": True}
        try:
            api.request("pane.report_metadata", command.params())
        except HerdrTeamError as err:
            entry["ok"] = False
            entry["error"] = err.code
        results.append(entry)
    return results


# --------------------------------------------------------------------------
# rehydration (plan 4.2), pure


@dataclass
class Binding:
    member: str
    how: str  # one of the MATCH_* constants
    agent: Dict[str, Any]
    kind_matches: bool = True


@dataclass
class RehydrationResult:
    bindings: List[Binding] = field(default_factory=list)
    unbound: List[Dict[str, Any]] = field(default_factory=list)  # {"member", "candidate", "how"}
    missing: List[str] = field(default_factory=list)
    kind_changed: List[Dict[str, Any]] = field(default_factory=list)  # {"member", "agent"}
    #: ``{"member", "pane"}`` for a missing member whose labelled pane is still
    #: there and empty. A note for ``restore``, not a binding: an empty pane is
    #: evidence about *geometry*, never about who the member is.
    empty_panes: List[Dict[str, Any]] = field(default_factory=list)


def _agent_kind(row: Dict[str, Any]) -> Optional[str]:
    return row.get("agent")


def rehydrate_match(members: Sequence[Member], agent_list_rows: Sequence[Dict[str, Any]], pane_list_rows: Sequence[Dict[str, Any]] = ()) -> RehydrationResult:
    """Match roster members to live agents in the plan 4.2 order.

    (0) the harness session: a row whose ``agent_session`` names the same
    ``(source, value)`` the member recorded is that member, whatever its
    terminal, pane, label or name are now (the only key that survives a
    Herdr restart, since terminal ids are reallocated and names dropped);
    (a) ``terminal_id``; (b) ``pane list`` row with the member's label and a
    live agent of the member's kind on that terminal; (c) same public
    ``pane_id`` and kind; (d) exact name; (e) unique ``(kind, cwd,
    workspace)`` fingerprint. Each agent row binds at most one member. (e)
    goes to ``unbound`` with the candidate unless ``AUTO_BIND_FINGERPRINT``.
    A terminal-id match with a different kind lands in ``kind_changed``. A
    row whose ``agent`` is ``null`` (``launch_pending`` right after ``agent
    start``, or detection not yet run) is no evidence of another kind: it
    binds by terminal with ``kind_matches`` false and never flags
    ``kind_changed``, the same rule ``hooks._reconcile_detected`` applies
    (``live_kind and live_kind != member.kind``).

    (f) is a *note*, not a step: for a member still unresolved after (e), a
    ``pane list`` row that carries its label and holds no agent is reported in
    ``empty_panes`` so ``restore`` can put it back in its own split. It never
    binds and never changes ``missing``.
    """
    result = RehydrationResult()
    agents = [dict(a) for a in agent_list_rows if isinstance(a, dict) and a.get("terminal_id")]
    panes_by_terminal: Dict[str, Dict[str, Any]] = {}
    for pane in pane_list_rows:
        if isinstance(pane, dict) and pane.get("terminal_id"):
            panes_by_terminal[str(pane["terminal_id"])] = dict(pane)
    used: set = set()
    pending: List[Member] = [m for m in members if not m.is_human and m.status != "left"]

    def take(member: Member, row: Dict[str, Any], how: str) -> None:
        used.add(row["terminal_id"])
        result.bindings.append(Binding(member.name, how, row, kind_matches=(_agent_kind(row) == member.kind)))

    # (0) harness session. Several rows may carry one session for a moment (Herdr keeps a pane's
    # session until its process exits, so a resume elsewhere overlaps it): the member's own
    # terminal wins, so nothing moves until the old pane is really gone.
    sessions: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for row in agents:
        key = session_key(session_of(row))
        if key is not None:
            sessions.setdefault(key, []).append(row)
    rest: List[Member] = []
    for member in pending:
        key = session_key(member.session)
        rows = [r for r in (sessions.get(key) if key is not None else []) or [] if r["terminal_id"] not in used]
        if not rows:
            rest.append(member)
            continue
        own = next((r for r in rows if r["terminal_id"] == member.terminal_id), None)
        take(member, own or rows[0], MATCH_SESSION)
    pending = rest

    # (a) terminal id
    rest = []
    for member in pending:
        row = next((a for a in agents if a["terminal_id"] == member.terminal_id and a["terminal_id"] not in used), None)
        if row is None:
            rest.append(member)
        elif _agent_kind(row) is None or _agent_kind(row) == member.kind or member.kind == "unknown":
            take(member, row, MATCH_TERMINAL)
        else:
            used.add(row["terminal_id"])
            result.kind_changed.append({"member": member.name, "agent": row})
    pending = rest

    # (b) label + kind. A label is only evidence when it names one member and
    # one candidate pane: a role two members still share (a roster written
    # before labels fell back to names) matches either of them equally well, so
    # binding would pick by dict order and hand the daemon a wrong name to
    # re-apply (live 2026-12-04: three `builder` members took three arbitrary
    # panes in one pass). Ambiguous labels fall through to (c)/(d)/(e), where
    # identity is evidence rather than a guess. A stale pane still carrying the
    # label but hosting no agent of the member's kind is not a candidate, so a
    # cold restart keeps matching by label exactly as before.
    member_label_counts: Dict[str, int] = {}
    for member in pending:
        if member.label:
            member_label_counts[member.label] = member_label_counts.get(member.label, 0) + 1
    rest = []
    for member in pending:
        found = None
        if member.label and member_label_counts.get(member.label) == 1:
            candidates: List[Dict[str, Any]] = []
            for terminal_id, pane in panes_by_terminal.items():
                if terminal_id in used or pane.get("label") != member.label:
                    continue
                row = next((a for a in agents if a["terminal_id"] == terminal_id), None)
                if row is not None and _agent_kind(row) == member.kind:
                    candidates.append(row)
            if len(candidates) == 1:
                found = candidates[0]
        if found is None:
            rest.append(member)
        else:
            take(member, found, MATCH_LABEL)
    pending = rest

    # (c) pane id + kind
    rest = []
    for member in pending:
        row = next((a for a in agents if a["terminal_id"] not in used and a.get("pane_id") == member.pane_id and member.pane_id and _agent_kind(a) == member.kind), None)
        if row is None:
            rest.append(member)
        else:
            take(member, row, MATCH_PANE)
    pending = rest

    # (d) exact name
    rest = []
    for member in pending:
        row = next((a for a in agents if a["terminal_id"] not in used and a.get("name") == member.name), None)
        if row is None:
            rest.append(member)
        else:
            take(member, row, MATCH_NAME)
    pending = rest

    # (e) unique fingerprint
    for member in pending:
        candidates = [
            a for a in agents
            if a["terminal_id"] not in used
            and _agent_kind(a) == member.kind
            and (a.get("cwd") or None) == (member.cwd or None)
            and a.get("workspace_id") == member.workspace_id
        ]
        if len(candidates) == 1:
            if AUTO_BIND_FINGERPRINT:
                take(member, candidates[0], MATCH_FINGERPRINT)
            else:
                result.unbound.append({"member": member.name, "candidate": candidates[0], "how": MATCH_FINGERPRINT})
        else:
            result.missing.append(member.name)

    # (f) the member's own empty pane, as a note. A Herdr restart that could not
    # bring an agent back (no integration installed, so no session identity to
    # resume) leaves the split it drew and the label Synapse applied, with a
    # plain shell in it. That pane is where the member belongs, and ``restore``
    # reusing it is the difference between the team coming back in place and
    # coming back in a new tab beside its own empty one. A label two panes claim
    # identifies neither: geometry is only worth reusing when it is unambiguous.
    unresolved = {name for name in result.missing} | {str(e.get("member")) for e in result.unbound}
    if unresolved:
        label_counts: Dict[str, int] = {}
        for pane in panes_by_terminal.values():
            label = pane.get("label")
            if isinstance(label, str) and label:
                label_counts[label] = label_counts.get(label, 0) + 1
        for member in members:
            if member.name not in unresolved or not member.label or label_counts.get(member.label) != 1:
                continue
            for terminal_id, pane in panes_by_terminal.items():
                if terminal_id in used or pane.get("label") != member.label:
                    continue
                if any(a["terminal_id"] == terminal_id for a in agents):
                    break  # an agent lives there; steps (a) to (e) already had their say
                result.empty_panes.append({"member": member.name, "pane": dict(pane)})
                break
    return result


# --------------------------------------------------------------------------
# name loss and adopt-versus-enforce, pure


NAME_LOSS_RELEASED = "released"
NAME_LOSS_SESSION_CHANGE = "session_change"
NAME_LOSS_LAUNCH_DEADLINE = "launch_deadline"


def classify_name_loss(event: str, data: Dict[str, Any], member: Member) -> Optional[str]:
    """Which plan 4.2 trigger (if any) an event is for ``member``.

    ``pane.agent_detected`` with ``released:true`` -> ``released`` (clear
    tokens, mark gone); ``pane.updated`` whose pane has no ``name`` while
    ``agent == member.kind`` on the member's terminal -> ``session_change``
    (re-apply once ``agent`` is set); ``launch_deadline`` when a managed
    launch ran out of time.
    """
    if not isinstance(data, dict):
        return None
    if event in ("pane.agent_detected", "pane_agent_detected"):
        if data.get("released") is True and data.get("pane_id") == member.pane_id:
            return NAME_LOSS_RELEASED
        return None
    if event in ("pane.updated", "pane_updated"):
        pane = data.get("pane") if isinstance(data.get("pane"), dict) else data
        if pane.get("terminal_id") != member.terminal_id:
            return None
        if pane.get("agent") == member.kind and not pane.get("name") and "name" in pane:
            return NAME_LOSS_SESSION_CHANGE
        if pane.get("agent") == member.kind and pane.get("name") is None and "name" not in pane and not pane.get("launch_pending"):
            # ``pane.updated`` omits ``name`` when it is unset; the same signal.
            return NAME_LOSS_SESSION_CHANGE
        return None
    if event == "launch_deadline":
        if member.status == "starting":
            return NAME_LOSS_LAUNCH_DEADLINE
        return None
    return None


def reconcile_live_name(member: Member, live_name: Optional[str], policy: str = NAME_POLICY_ADOPT, now: Optional[str] = None) -> Dict[str, Any]:
    """Decide what to do when the live agent's name differs from the roster.

    Returns ``{"action": "none"|"reapply"|"adopt", "name": ..., "old": ...}``.
    ``adopt`` (default) makes the roster follow a human rename and retires
    the old name for ``NAME_HISTORY_TTL_S``; ``enforce`` re-applies the
    roster name. A missing live name is always ``reapply``.
    """
    if live_name == member.name:
        return {"action": "none", "name": member.name, "old": None}
    if not live_name:
        return {"action": "reapply", "name": member.name, "old": None}
    if policy == NAME_POLICY_ENFORCE:
        return {"action": "reapply", "name": member.name, "old": live_name}
    try:
        validate_member_name(live_name)
    except HerdrTeamError as err:
        return {"action": "reapply", "name": member.name, "old": live_name, "refused": err.code}
    return {"action": "adopt", "name": live_name, "old": member.name, "retired_at": now or now_iso()}


def apply_adoption(member: Member, new_name: str, retired_at: Optional[str] = None) -> Member:
    """Record ``member.name`` in ``previous_names`` and switch to ``new_name`` (pure on the object)."""
    member.previous_names = [p for p in member.previous_names if p.get("name") != new_name]
    member.previous_names.append({"name": member.name, "retired_at": retired_at or now_iso()})
    member.name = new_name
    return member


# --------------------------------------------------------------------------
# who.json (plan 5.4), pure


def _headline_for(text: Optional[str]) -> Optional[str]:
    if not text:
        return None
    return sanitize.headline(text, TASK_TOKEN_MAX_COLUMNS)


def build_who_json(
    rosters: Dict[str, Team],
    agent_list: Sequence[Dict[str, Any]],
    charters: Dict[str, Any],
    mutes: Dict[str, Dict[str, Any]],
    ledger_counts: Dict[str, Dict[str, int]],
    default_team: Optional[str] = None,
    socket: Optional[str] = None,
    beat_at: Optional[str] = None,
    pending_nudges: Optional[Dict[str, Dict[str, int]]] = None,
    headlines: Optional[Dict[str, Dict[str, str]]] = None,
    hooks_last_seen: Optional[Dict[str, Dict[str, str]]] = None,
    unread: Optional[Dict[str, Dict[str, int]]] = None,
) -> Dict[str, Any]:
    """The ``who.json`` document (plan 5.4) from rosters plus one ``agent list`` snapshot.

    ``charters`` maps team -> charter dict (``seq``, ``text``/``headline``,
    ``refs``); ``mutes`` maps team -> ``mute.json``; ``ledger_counts`` maps
    team -> ``{"wrong_target": 0, ...}``; the optional maps are keyed
    ``team -> member -> value``.
    """
    by_terminal: Dict[str, Dict[str, Any]] = {}
    for row in agent_list:
        if isinstance(row, dict) and row.get("terminal_id"):
            by_terminal[str(row["terminal_id"])] = row
    doc: Dict[str, Any] = {
        "v": 1,
        "daemon_beat_at": beat_at or now_iso(),
        "socket": socket,
        "default_team": default_team,
        "charters": {},
        "teams": {},
        "ledger": {},
    }
    for team_name in sorted(rosters):
        team = rosters[team_name]
        charter = charters.get(team_name)
        if isinstance(charter, dict) and charter.get("seq") is not None:
            headline = charter.get("headline")
            if not headline:
                text = str(charter.get("text") or "")
                first = text.strip().splitlines()[0] if text.strip() else ""
                headline = first[:120]
            doc["charters"][team_name] = {"seq": charter.get("seq"), "headline": headline, "refs": list(charter.get("refs") or [])}
        mute = mutes.get(team_name) or {}
        members_out: List[Dict[str, Any]] = []
        for member in team.members:
            if member.status == "left":
                continue
            live = by_terminal.get(member.terminal_id or "") if member.terminal_id else None
            muted_until = mute.get(member.name) or mute.get("*")
            entry: Dict[str, Any] = {
                "name": member.name,
                "role": member.role,
                "kind": member.kind,
                "status": member.status,
                "agent_status": (live or {}).get("agent_status") if live else None,
                "pane_id": (live or {}).get("pane_id") or member.pane_id,
                "terminal_id": member.terminal_id,
                "workspace_id": (live or {}).get("workspace_id") or member.workspace_id,
                "terminal_title_stripped": (live or {}).get("terminal_title_stripped") if live else None,
                "last_headline": _headline_for(((headlines or {}).get(team_name) or {}).get(member.name)),
                "pending_nudges": int(((pending_nudges or {}).get(team_name) or {}).get(member.name, 0)),
                "muted_until": muted_until,
                "verified_kind": bool(member.verified_kind),
                "delivery": member.delivery,
                "hooks_last_seen": ((hooks_last_seen or {}).get(team_name) or {}).get(member.name),
                "last_seen_at": member.last_seen_at,
                "briefed": member.briefed_at is not None,
                "briefings_enabled": bool(member.briefings_enabled),
                "charter_stale": _charter_stale(member, charter),
                "instructions_stale": _instructions_stale(member),
                "unread": int(((unread or {}).get(team_name) or {}).get(member.name, 0)),
                "brief": member.brief,
                "session": short_session(member.session),
                "manager": bool(member.manager),
                "context": None,  # only the notifier reads harness files; see herdr_team.context
                "live_name": (live or {}).get("name") if live else None,
                "focused": bool((live or {}).get("focused")) if live else False,
                "launch_pending": bool((live or {}).get("launch_pending")) if live else False,
            }
            members_out.append(entry)
        doc["teams"][team_name] = {"members": members_out, "naming": team.naming, "revision": team.revision}
        doc["ledger"][team_name] = dict(ledger_counts.get(team_name) or {})
    return doc


def _instructions_stale(member: Member) -> bool:
    """True when the member has instructions it has not acknowledged."""
    if member.is_human:
        return False
    seq = int(member.instructions_seq or 0)
    if seq <= 0:
        return False
    acked = member.instructions_seq_acked
    try:
        return acked is None or int(acked) < seq
    except (TypeError, ValueError):
        return True


def _charter_stale(member: Member, charter: Optional[Dict[str, Any]]) -> bool:
    if member.is_human or not isinstance(charter, dict) or charter.get("seq") is None:
        return False
    acked = member.charter_seq_acked
    try:
        return acked is None or int(acked) < int(charter["seq"])
    except (TypeError, ValueError):
        return True


# --------------------------------------------------------------------------
# Roster: member CRUD over one team dir


@dataclass
class ResolvedTarget:
    pane_id: str
    terminal_id: str
    kind: Optional[str]
    name: Optional[str]
    workspace_id: Optional[str]
    tab_id: Optional[str]
    cwd: Optional[str]
    launch_pending: bool
    agent_status: Optional[str]
    raw: Dict[str, Any]
    agent_session: Optional[Dict[str, Any]] = None


def resolve_target(api: Any, target: str) -> ResolvedTarget:
    """``agent.get`` with the plan 5.2 refusals; a shell pane is ``not_an_agent`` after a ``pane.get`` cross-check."""
    try:
        result = api.request("agent.get", {"target": target})
    except HerdrTeamError as err:
        if err.code == "agent_not_found":
            pane = None
            try:
                pane = api.request("pane.get", {"pane_id": target}).get("pane")
            except HerdrTeamError:
                pane = None
            if isinstance(pane, dict):
                raise HerdrTeamError(
                    "not_an_agent",
                    "pane {} hosts no detected agent (start one, or use create --new --spawn)".format(pane.get("pane_id") or target),
                    EXIT_REFUSED,
                    {"target": target, "pane_id": pane.get("pane_id"), "terminal_id": pane.get("terminal_id")},
                )
            if target in ALL_KIND_WORDS:
                raise HerdrTeamError("agent_not_found", "{!r} is an agent kind, not a target; pass a pane id or the agent's name".format(target), EXIT_REFUSED, {"target": target, "hint": "kind_label"})
        raise
    agent = result.get("agent") if isinstance(result, dict) else None
    if not isinstance(agent, dict) or not agent.get("terminal_id"):
        raise HerdrTeamError("herdr_protocol", "agent.get returned no agent object", 3, {"target": target})
    if agent.get("launch_pending"):
        raise HerdrTeamError("launch_pending", "agent in {} is still starting; wait for it to settle".format(agent.get("pane_id")), EXIT_REFUSED, {"target": target, "pane_id": agent.get("pane_id")})
    return ResolvedTarget(
        pane_id=str(agent.get("pane_id")),
        terminal_id=str(agent.get("terminal_id")),
        kind=agent.get("agent"),
        name=agent.get("name"),
        workspace_id=agent.get("workspace_id"),
        tab_id=agent.get("tab_id"),
        cwd=agent.get("cwd"),
        launch_pending=bool(agent.get("launch_pending")),
        agent_status=agent.get("agent_status"),
        raw=agent,
        agent_session=session_of(agent),
    )


def live_names(api: Any) -> List[str]:
    """Every agent name currently in use in the session."""
    try:
        result = api.request("agent.list", {})
    except HerdrTeamError:
        return []
    names: List[str] = []
    for row in result.get("agents") or []:
        if isinstance(row, dict) and row.get("name"):
            names.append(str(row["name"]))
    return names


def rename_agent(api: Any, pane_id: str, name: Optional[str]) -> None:
    """``agent.rename``; ``agent_name_taken`` carries parsed ``candidates``."""
    try:
        api.request("agent.rename", {"target": pane_id, "name": name})
    except HerdrTeamError as err:
        if err.code == "agent_name_taken":
            err.details["candidates"] = parse_name_taken_candidates(err.message)
            err.details["name"] = name
        raise


def is_synapse_label(value: Any) -> bool:
    """True for ``team:<team>/<role>`` -- a label Synapse itself wrote.

    Anything else on a pane (``Git-PM``, ``Director-Build-Process``, the console
    title, a bare shell title) is the operator's or the harness's, and Synapse
    has no business replacing it.
    """
    return isinstance(value, str) and _LABEL_RE.match(value) is not None


def may_overwrite_label(current: Any) -> bool:
    """May Synapse replace ``current`` on a pane with its own label?

    Only when the pane carries no label, or one Synapse wrote. A pane the
    operator named is never overwritten, even on a team that opted in via
    ``config.pane_labels: true``: opting in says "you may name my panes", not
    "you may rename the ones I named myself".
    """
    return current is None or is_synapse_label(current)


def pane_label(api: Any, pane_id: str) -> Tuple[bool, Optional[str]]:
    """``(known, label)`` for ``pane_id`` from ``pane.list``.

    ``(False, None)`` when the list is unavailable or the pane is not in it.
    Callers treat "unknown" as permission: a projection that cannot see a name
    has no name to destroy, and refusing to act on a failed lookup would leave
    an explicit ``join``/``bind`` unable to label a pane it just created.
    """
    try:
        result = api.request("pane.list", {})
    except (HerdrTeamError, AttributeError, TypeError):
        return False, None
    panes = result.get("panes") if isinstance(result, dict) else None
    if not isinstance(panes, list):
        return False, None
    for pane in panes:
        if isinstance(pane, dict) and pane.get("pane_id") == pane_id:
            return True, pane.get("label")
    return False, None


def _send_label(api: Any, pane_id: str, label: Optional[str]) -> bool:
    """The ``pane.rename`` itself, with no policy. Callers have already decided."""
    try:
        api.request("pane.rename", {"pane_id": pane_id, "label": label})
        return True
    except HerdrTeamError:
        return False


#: Sentinel: the caller has not looked at the pane's current label.
_UNKNOWN = object()


def label_pane(api: Any, pane_id: str, label: Optional[str], *, when: bool = True,
               current: Any = _UNKNOWN) -> bool:
    """``pane.rename``; failures are tolerated (labels are a projection).

    ``when=False`` is the team's ``config.pane_labels``: Synapse writes nothing
    for that team, in either direction. It returns before any socket call, so a
    team with labels off costs nothing and can never rename a pane.

    When labels *are* on, a pane the operator named is still left alone
    (``may_overwrite_label``): a stale ``team:`` label of Synapse's own may be
    replaced or cleared, an operator's name may not. ``dissolve`` and
    ``remove_member`` clear labels, so without this they would erase a name the
    operator had given that pane in the meantime.

    ``current`` is the pane's label when the caller already has the pane row
    (the daemon's reconcile does); passing it avoids a second ``pane.list``.
    """
    if not when:
        return False
    if current is _UNKNOWN:
        known, current = pane_label(api, pane_id)
    else:
        known = True
    if known and not may_overwrite_label(current):
        return False
    return _send_label(api, pane_id, label)


def clear_stale_label(api: Any, pane_id: str, label: Optional[str], *, when: bool = True) -> bool:
    """Drop ``label`` from ``pane_id`` when that pane still carries it and hosts no agent (RT-02).

    A member bound elsewhere (``bind`` after a cold restart, or a rebind by
    name in another pane) leaves its old pane behind as a plain shell that
    would otherwise keep ``team:<team>/<role>`` forever: ``dissolve`` and
    ``remove`` only touch the member's current pane. Nothing is cleared when
    the pane is gone, carries another label, or hosts an agent (another
    member may have taken it over). Failures are tolerated.
    """
    if not label or not pane_id:
        return False
    if not when:
        return False
    try:
        result = api.request("pane.list", {})
    except HerdrTeamError:
        return False
    panes = result.get("panes") if isinstance(result, dict) else None
    for pane in panes or []:
        if isinstance(pane, dict) and pane.get("pane_id") == pane_id:
            # Already checked: the pane carries *our* label and hosts no agent.
            if pane.get("label") == label and not pane.get("agent"):
                return _send_label(api, pane_id, None)
            return False
    return False


def write_briefing_job(team_paths: TeamPaths, member_name: str, requested_by: Optional[Dict[str, Any]] = None, kind: str = "brief", force: bool = False) -> Path:
    """``notifier/jobs/<ts>-<id>.json`` for the daemon (docs/cli.md section 8)."""
    ensure_team_dirs(team_paths)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    job_id = "{}-{}-{}".format(stamp, os.getpid(), member_name)
    path = team_paths.jobs_dir / "{}.json".format(job_id)
    store.write_json(path, {
        "v": 1, "kind": kind, "member": member_name, "force": bool(force),
        "requested_by": requested_by or {"name": "system", "via": "system"}, "requested_at": now_iso(),
    })
    return path


def _ensure_daemon(layout: Layout, env: Dict[str, str]) -> Optional[bool]:
    """Best effort: a join never fails because the notifier could not start (``HERDR_TEAM_NO_DAEMON=1`` skips it)."""
    if env.get("HERDR_TEAM_NO_DAEMON") == "1":
        return None
    try:
        from herdr_team import daemon

        return bool(daemon.ensure_daemon(layout, env))
    except (HerdrTeamError, OSError):
        return None


class Roster:
    """Member CRUD for one team (``team.json`` under ``team.lock``)."""

    def __init__(self, layout: Layout, name: str) -> None:
        self.layout = layout
        self.name = validate_team_name(name)
        self.paths = layout.team(name)

    # -- reads -------------------------------------------------------------------

    def load(self) -> Team:
        return load_team(self.paths)

    def exists(self) -> bool:
        return self.paths.team_json.is_file()

    def update(self, mutate: Callable[[Team], Any]) -> Team:
        return update_team(self.paths, mutate)

    # -- membership --------------------------------------------------------------

    def add_member(self, member: Member, steal: bool = False, socket: Optional[str] = None) -> Tuple[Team, Optional[str]]:
        """Claim check, then append; returns ``(team, previous_owner_team)``."""
        validate_member_name(member.name)
        validate_role(member.role, allow_kind_label=True)  # the name was validated on its own above
        previous: Optional[str] = None
        if member.terminal_id:
            previous = claim_check(self.layout, member.terminal_id, self.name, steal=steal)
            if previous:
                release_claim(self.layout, previous, member.terminal_id, "moved to team {}".format(self.name), socket=socket)

        def mutate(team: Team) -> None:
            if any(m.name == member.name and m.status != "left" for m in team.members):
                raise HerdrTeamError("name_taken", "{!r} is already a member of team {!r}".format(member.name, team.team), EXIT_REFUSED, {"name": member.name, "team": team.team})
            existing = team.find_by_terminal(member.terminal_id, include_left=True) if member.terminal_id else None
            if existing is not None and existing.status == "left":
                team.members.remove(existing)
            if not member.joined_at:
                member.joined_at = now_iso()
            team.members.append(member)

        team = self.update(mutate)
        if member.terminal_id:
            write_pane_record(self.layout.session, member.terminal_id, self.name, member.name, member.generation, member.session)
        return team, previous

    def set_status(self, name: str, status: str, **fields: Any) -> Member:
        if status not in STATUSES:
            raise HerdrTeamError("usage", "unknown member status {!r}".format(status), 2, {"status": status})
        found: List[Member] = []

        def mutate(team: Team) -> None:
            member = team.find(name)
            if member is None:
                raise HerdrTeamError("member_not_found", "{!r} is not in team {!r}".format(name, team.team), EXIT_REFUSED, {"name": name, "team": team.team, "roster": team.names()})
            member.status = status
            for key, value in fields.items():
                if hasattr(member, key):
                    setattr(member, key, value)
            found.append(member)

        self.update(mutate)
        return found[0]

    def remove_member(self, api: Any, name: str, keep_name: bool = False, reason: str = "removed", socket: Optional[str] = None) -> Dict[str, Any]:
        from .document_sync import document_lock
        with document_lock(self.paths):
            return self._remove_member_locked(api, name, keep_name, reason, socket)

    def _remove_member_locked(self, api: Any, name: str, keep_name: bool = False, reason: str = "removed", socket: Optional[str] = None) -> Dict[str, Any]:
        """Clear tokens and label, mark ``left`` (tombstone), post ``member_gone``."""
        team = self.load()
        member = team.find(name)
        from herdr_team import swap
        swap.require_available(member)
        if member is None or member.is_human:
            raise HerdrTeamError("member_not_found", "{!r} is not an agent member of team {!r}".format(name, self.name), EXIT_REFUSED, {"name": name, "team": self.name, "roster": team.names()})
        if member.status == "left":
            raise HerdrTeamError("member_not_found", "{!r} already left team {!r}".format(name, self.name), EXIT_REFUSED, {"name": name, "team": self.name, "roster": team.names(), "status": "left"})
        cleared = execute_token_commands(api, token_commands(member, self.name, clear=True))
        tokens_cleared = all(entry["ok"] for entry in cleared) if cleared else False
        if member.pane_id:
            # ``remove`` is explicit: it releases the pane, so our label goes with
            # it. A pane the operator named is still left alone (``label_pane``).
            label_pane(api, member.pane_id, None, when=True)
        name_cleared = False
        if not keep_name and member.pane_id:
            try:
                rename_agent(api, member.pane_id, None)
                name_cleared = True
            except HerdrTeamError:
                name_cleared = False

        def mutate(doc: Team) -> None:
            target = doc.find(name)
            if target is not None:
                target.status = "left"
                target.last_seen_at = now_iso()

        self.update(mutate)
        remove_pane_record(self.layout.session, member.terminal_id)
        _clear_canvas_presence(self.paths, member.name)
        seq = append_system_record(self.paths, "member_gone", "{} left team {} ({})".format(member.name, self.name, reason), to=["all"], socket=socket)
        return {"team": self.name, "removed": member.name, "tokens_cleared": tokens_cleared, "name_cleared": name_cleared, "record_seq": seq}

    def leave(self, api: Any, member_name: str, socket: Optional[str] = None) -> Dict[str, Any]:
        result = self.remove_member(api, member_name, keep_name=False, reason="left", socket=socket)
        return {"team": self.name, "left": result["removed"]}

    def purge_members(self, name_or_terminal: Optional[str] = None, all_left: bool = False,
                      reason: str = "purged") -> Dict[str, Any]:
        """Delete ``left`` tombstones from the roster -- never a live member.

        ``remove`` keeps a tombstone on purpose (the name history and the audit
        trail) and refuses a member that already left. This is the explicit way
        to drop that history: by name or ``terminal_id``, or every left member
        with ``all_left``. A live member carrying the same name or terminal is
        never touched -- only records whose status is ``left`` are matched.
        """
        from .document_sync import document_lock

        with document_lock(self.paths):
            team = self.load()
            if all_left:
                doomed = [m for m in team.members if m.status == "left"]
            else:
                if not name_or_terminal:
                    raise HerdrTeamError("member_not_found", "name a member or pass --all",
                                         EXIT_REFUSED, {"team": self.name})
                doomed = [m for m in team.members if m.status == "left" and (
                    m.name == name_or_terminal or (m.terminal_id and m.terminal_id == name_or_terminal))]
            if not doomed:
                raise HerdrTeamError(
                    "member_not_found",
                    "no left member matches {!r} in team {!r}".format(name_or_terminal or "*", self.name),
                    EXIT_REFUSED, {"team": self.name, "name": name_or_terminal})

            def mutate(doc: Team) -> None:
                if all_left:
                    doc.members = [m for m in doc.members if m.status != "left"]
                else:
                    doc.members = [m for m in doc.members if not (m.status == "left" and (
                        m.name == name_or_terminal or (m.terminal_id and m.terminal_id == name_or_terminal)))]

            self.update(mutate)
            return {"team": self.name, "purged": [m.name for m in doomed],
                    "count": len(doomed), "reason": reason}

    def bind(self, api: Any, name: str, target: ResolvedTarget, socket: Optional[str] = None, expected_terminal: Optional[str] = None, expected_generation: Optional[int] = None) -> Dict[str, Any]:
        """Re-attach a ``missing``/``unbound``/``kind_changed`` member to a live agent: ``generation + 1``."""
        previous_terminal: List[Optional[str]] = []
        previous_pane: List[Optional[str]] = []

        def mutate(team: Team) -> None:
            member = team.find(name)
            if member is None or member.is_human:
                raise HerdrTeamError("member_not_found", "{!r} is not in team {!r}".format(name, team.team), EXIT_REFUSED, {"name": name, "team": team.team, "roster": team.names()})
            if expected_terminal is not None and (member.status == "left" or member.terminal_id != expected_terminal):
                raise HerdrTeamError("member_changed", "{} changed during restore".format(name), EXIT_REFUSED)
            if expected_generation is not None and member.generation != expected_generation:
                raise HerdrTeamError("member_changed", "{} rebound during restore".format(name), EXIT_REFUSED)
            holder = next((m for m in team.members
                           if m.name != name and not m.is_human and m.status != "left"
                           and m.terminal_id and m.terminal_id == target.terminal_id), None)
            if holder is not None:
                # One member per terminal: a bind that would give this member a terminal
                # another live member already owns is refused, never merged. Existing
                # shared pairs are grandfathered (this only refuses a NEW share) and are
                # named by doctor.
                raise HerdrTeamError(
                    "terminal_taken",
                    "terminal {} already belongs to {} in team {}".format(target.terminal_id, holder.name, team.team),
                    EXIT_REFUSED,
                    {"terminal_id": target.terminal_id, "holder": holder.name, "member": name},
                )
            if target.kind and target.kind != member.kind and member.status != "kind_changed":
                raise HerdrTeamError("kind_mismatch", "{} is a {} agent, member {!r} is {}".format(target.pane_id, target.kind, name, member.kind), EXIT_REFUSED, {"name": name, "kind": member.kind, "live_kind": target.kind})
            previous_terminal.append(member.terminal_id)
            previous_pane.append(member.pane_id)
            member.terminal_id = target.terminal_id
            member.pane_id = target.pane_id
            member.workspace_id = target.workspace_id
            member.tab_id = target.tab_id
            member.cwd = target.cwd or member.cwd
            if target.kind:
                member.kind = target.kind
            if target.agent_session is not None:
                member.session = target.agent_session
            member.session_guard = None  # an explicit rebind settles a flapping session
            member.generation = int(member.generation) + 1
            member.status = "active"
            member.last_seen_at = now_iso()
            member.label = label_for_member(team.team, member.role, member.name, team.members)

        owner = claim_owner(self.layout, target.terminal_id, exclude_team=self.name)
        if owner is not None:
            raise HerdrTeamError("member_claimed", "terminal {} is {!r} in team {!r}".format(target.terminal_id, owner[1].name, owner[0]), EXIT_REFUSED, {"owner_team": owner[0], "member": owner[1].name})
        team = self.update(mutate)
        member = team.find(name)
        assert member is not None
        if target.name != member.name:
            rename_agent(api, target.pane_id, member.name)
        # An explicit ``bind`` is a request, not an inference: it names the pane
        # the operator pointed this member at, whatever ``pane_labels`` says for
        # the reconcile. ``label_pane`` still refuses a pane the operator named.
        label_pane(api, target.pane_id, member.label, when=True)
        if previous_pane and previous_pane[0] and previous_pane[0] != target.pane_id:
            clear_stale_label(api, previous_pane[0], member.label, when=team.pane_labels)  # RT-02: the old pane is a plain shell after a cold restart
        execute_token_commands(api, token_commands(member, self.name, color_slot=team.color_slot))
        if previous_terminal and previous_terminal[0] and previous_terminal[0] != target.terminal_id:
            remove_pane_record(self.layout.session, previous_terminal[0])
        write_pane_record(self.layout.session, target.terminal_id, self.name, member.name, member.generation, member.session)
        append_system_record(self.paths, "member_restarted", "{} rebound to {} (generation {})".format(member.name, target.pane_id, member.generation), to=["all"], socket=socket)
        return {"team": self.name, "member": member.to_json(), "previous_terminal_id": previous_terminal[0] if previous_terminal else None}

    def dissolve(self, api: Any, timestamp: Optional[str] = None) -> Dict[str, Any]:
        """Clear tokens and labels for every member and move the team dir to ``_archive/<team>-<ts>/``.

        ``result["recoverable"]`` is what is still in there, counted **after** the rename by reading the archive, so it
        reports what is actually on disk rather than what the roster remembered. "Archived, not deleted" was true and
        said nothing: the owner had to ask whether a dissolved team's canvas and facts could be got back, which is the
        question ``cmd_roster`` now answers in the dissolve message. Best effort by construction: a count that cannot
        be read is left out and never fails a dissolve that has already cleared the tokens and moved the directory.
        """
        team = self.load()
        from herdr_team import swap
        for member in team.agents():
            swap.require_available(member)
        cleared = 0
        for member in team.agents():
            if not member.pane_id:
                continue
            results = execute_token_commands(api, token_commands(member, self.name, clear=True))
            if results and all(r["ok"] for r in results):
                cleared += 1
            # ``dissolve`` is explicit and destructive: the team is going away, so
            # its labels go with it. A pane the operator named is still left alone.
            label_pane(api, member.pane_id, None, when=True)
            remove_pane_record(self.layout.session, member.terminal_id)
        stamp = timestamp or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        destination = self.layout.session.team_archive(self.name, stamp)
        ensure_dir(self.layout.session.archive_dir)
        with store.team_lock(self.paths):
            if os.name != "nt":
                os.rename(self.paths.root, destination)
        if os.name == "nt":
            # Windows cannot rename a directory while a file inside it is open,
            # and the team lock IS a file inside it (the lock handle is open for
            # the whole `with` block). So on Windows the rename happens with the
            # lock released: the same tree lands in the archive either way
            # (2026-10-21 port fix).
            os.rename(self.paths.root, destination)
        return {"team": self.name, "archived_to": os.fspath(destination), "members_cleared": cleared,
                "recoverable": recoverable_from(destination, self.name)}

    def adopt_rename(self, member_name: str, new_name: str, socket: Optional[str] = None) -> Member:
        from .document_sync import document_lock
        with document_lock(self.paths):
            return self._adopt_rename_locked(member_name, new_name, socket)

    def set_role(self, member_name: str, new_role: str, socket: Optional[str] = None) -> Member:
        """Change one member's role (the operator's or a manager's act), recorded on the board.

        The role is read by routing (``role:<r>``), reviewer resolution, the
        manager/lead checks and the party key ``(team, role)`` used by
        verification - so the change is a real roster act, not a display edit.
        """
        from .document_sync import document_lock
        validate_role(new_role)
        changed: List[Member] = []
        with document_lock(self.paths):
            def mutate(team: Team) -> None:
                member = team.find(member_name)
                if member is None or member.is_human or member.status == "left":
                    raise HerdrTeamError("member_not_found", "{!r} is not an agent member of {!r}".format(member_name, team.team), EXIT_REFUSED, {"name": member_name, "team": team.team, "roster": team.names()})
                member.previous_roles = list(member.previous_roles or []) + [{"role": member.role, "retired_at": now_iso()}]
                member.role = new_role
                changed.append(member)

            self.update(mutate)
        member = changed[0]
        append_system_record(
            self.paths, "role_changed",
            "{} role is now {} (was {})".format(member.name, new_role, (member.previous_roles or [{}])[-1].get("role")),
            to=["all"], socket=socket)
        return member

    def _adopt_rename_locked(self, member_name: str, new_name: str, socket: Optional[str] = None) -> Member:
        """The roster follows a rename by hand (or ``herdr-synapse rename``): history plus a board note."""
        validate_member_name(new_name)
        adopted: List[Member] = []

        def mutate(team: Team) -> None:
            member = team.find(member_name)
            if member is None:
                raise HerdrTeamError("member_not_found", "{!r} is not in team {!r}".format(member_name, team.team), EXIT_REFUSED, {"name": member_name, "team": team.team, "roster": team.names()})
            if any(m is not member and m.name == new_name and m.status != "left" for m in team.members):
                raise HerdrTeamError("name_taken", "{!r} is already a member of team {!r}".format(new_name, team.team), EXIT_REFUSED, {"name": new_name})
            apply_adoption(member, new_name)
            if member.staffing:
                from herdr_team import staffing
                attempt = staffing.attempts(team).get(member.staffing.get("request_id"))
                if isinstance(attempt, dict):
                    attempt["name"] = member.name
            adopted.append(member)

        self.update(mutate)
        member = adopted[0]
        migrate_cursor(self.paths, member_name, member.name)
        # The delegation follows the person: without this a rename silently
        # strips the operator authority the member holds, and strands the
        # grant under a name nobody holds (where anyone who later takes that
        # name would inherit it).
        if migrate_operator_grant(self.layout.session, self.name, member_name, member.name):
            append_system_record(
                self.paths, "operator_granted",
                "{}'s operator delegation moved to {} with the rename".format(member_name, member.name),
                to=["all"], socket=socket)
        if member.terminal_id:
            write_pane_record(self.layout.session, member.terminal_id, self.name, member.name, member.generation, member.session)
        append_system_record(self.paths, "renamed", "{} is now {} (old name resolves for 10 min)".format(member_name, new_name), to=["all"], socket=socket)
        return member


def recoverable_from(directory: Path, team_name: str) -> Dict[str, Any]:
    """What an archived (or still live) team directory holds that another team could inherit; ``{}`` when unreadable.

    ``dissolve`` prints it after the rename and ``_confirm_dissolve`` asks with it before, so both the question and the
    answer name the same things. Never raises: the counts are a courtesy, not part of the dissolve.
    """
    try:
        from herdr_team import canvas_import

        return canvas_import.recoverable(TeamPaths(Path(directory), team_name))
    except Exception:  # noqa: BLE001 - a courtesy count must never fail a dissolve
        return {}


# --------------------------------------------------------------------------
# the join routine


def join(layout: Layout, api: Any, team: Team, target: str, role: str, name: Optional[str], brief: Optional[str], steal: bool = False, env: Optional[Dict[str, str]] = None, requested_by: Optional[Dict[str, Any]] = None) -> Member:
    """The one join routine every selection path ends in.

    Resolve the target, validate role and name, claim check, ``agent.rename``
    unless already named so, ``pane.rename`` with the team label, append to
    the roster, stamp tokens, ensure the daemon, enqueue the briefing job.
    Everything that touches Herdr happens only after every local validation
    passed, so a refusal leaves no half-named member.
    """
    role = validate_role(role, allow_kind_label=(team.naming != "plain"))
    wanted = validate_member_name(name) if name else derive_name(team.team, role, team.naming)
    resolved = resolve_target(api, target)
    if resolved.kind is None:
        raise HerdrTeamError("not_an_agent", "pane {} hosts no detected agent".format(resolved.pane_id), EXIT_REFUSED, {"target": target})
    if brief is not None:
        brief = _sanitize_brief(brief)
    existing = [m.name for m in team.members if m.status != "left"]
    taken_live = [n for n in live_names(api) if n != resolved.name]
    if wanted in existing or wanted in taken_live:
        if name is not None:
            code = "name_taken" if wanted in existing else "agent_name_taken"
            raise HerdrTeamError(code, "name {!r} is already in use".format(wanted), EXIT_REFUSED, {"name": wanted, "roster": existing})
        wanted = unique_name(wanted, set(existing) | set(taken_live))
    # Claim check before anything touches Herdr (plan 5.2 order).
    previous_owner = claim_check(layout, resolved.terminal_id, team.team, steal=steal)

    roster = Roster(layout, team.team)
    label = label_for_member(team.team, role, wanted, team.members, adding=True)
    member = Member(
        name=wanted,
        role=role,
        kind=str(resolved.kind),
        terminal_id=resolved.terminal_id,
        pane_id=resolved.pane_id,
        workspace_id=resolved.workspace_id,
        tab_id=resolved.tab_id,
        label=label,
        cwd=resolved.cwd,
        brief=brief,
        managed=False,
        session=resolved.agent_session,
        status="active",
        generation=1,
        delivery="nudge",
        verified_kind=_kind_verified(layout, str(resolved.kind)),
        joined_at=now_iso(),
        last_seen_at=now_iso(),
    )
    # Herdr first: a failed rename must leave the roster untouched.
    if resolved.name != wanted:
        rename_agent(api, resolved.pane_id, wanted)
    # ``join`` is an explicit request (``--name``), so it labels the pane it just
    # claimed even when the reconcile's ``pane_labels`` is off. The operator
    # naming a pane themselves still wins inside ``label_pane``.
    label_pane(api, resolved.pane_id, label, when=True)
    saved, _previous = roster.add_member(member, steal=steal or previous_owner is not None, socket=os.fspath(layout.socket))
    team.members = saved.members
    team.revision = saved.revision
    execute_token_commands(api, token_commands(member, team.team, color_slot=team.color_slot))
    _ensure_daemon(layout, dict(env or {}))
    write_briefing_job(roster.paths, member.name, requested_by=requested_by)
    return member


def kind_entry_trusted(entry: Any) -> bool:
    """One ``kinds.json`` entry passes gate 4 (plan 8.2) when the kind is ``verified`` (20 clean
    round trips through the ledger), ``trusted`` (an explicit owner override), or has a passed
    ``probe`` (the one verified send-and-read round trip ``hooks probe <kind>`` records).

    Without the probe clause nothing could ever be delivered to a new kind: the ledger needs
    delivered round trips to verify it, and gate 4 held every delivery until it was verified
    (observed live in M0 on 2026-09-05: a fresh Claude member was ``held: kind_unverified``
    forever, probe or not).
    """
    if not isinstance(entry, dict):
        return False
    if entry.get("verified") or entry.get("trusted"):
        return True
    probe = entry.get("probe")
    return bool(isinstance(probe, dict) and probe.get("ok"))


def kind_trusted(doc: Any, kind: str) -> bool:
    """``kind_entry_trusted`` for ``kinds.json[kind]``; a missing or malformed document trusts nothing."""
    if not isinstance(doc, dict) or not kind:
        return False
    return kind_entry_trusted(doc.get(kind))


def _kind_verified(layout: Layout, kind: str) -> bool:
    return kind_trusted(store.read_json(layout.session.kinds_json, default=None), kind)


def _sanitize_brief(text: str) -> str:
    return sanitize.sanitize_text(text, max_len=MAX_TEXT_FALLBACK).strip()


MAX_TEXT_FALLBACK = 2000
