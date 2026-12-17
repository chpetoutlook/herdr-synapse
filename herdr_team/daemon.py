"""The notifier daemon: sole caller of ``agent.prompt`` and ``notification.show`` (plan 8).

Process model (plan 8.1): fork, ``setsid``, fork again, ``chdir`` to the
session dir, ``dup2`` ``/dev/null`` onto 0 and ``daemon.log`` onto 1 and 2,
close every other inherited fd, **then** open and flock ``daemon.lock``
(``store.daemon_lock``). ``daemon.json`` is written before the original
parent returns so ``bin/hook`` short-circuits from the first event. The
identity variables ``HERDR_PANE_ID``, ``HERDR_TAB_ID``, ``HERDR_WORKSPACE_ID``
are unset at start (``api.scrub_env``); the daemon never uses ``--current``.

``daemon.json`` (one line, read by the sh gate with parameter expansion)::

    {"pid":N,"start_time":"<ps -o lstart= trimmed>","beat_at":"<iso>",
     "socket":"...","socket_inode":N,"version":"0.1.0","herdr_version":"0.8.2",
     "protocol":20,"manifest_version":"0.1.0","last_ping_at":"<iso>",...}

Main loop: one ``events.subscribe`` with the six global kinds; every event
only wakes the evaluator; ``agent.list`` is polled every 2 s (500 ms while
a directed post is pending); boards are tailed every 250 ms; jobs under
``notifier/jobs/`` are consumed; tokens are restamped every 30 s;
``who.json`` is rewritten at most once per second; toasts go through one
queue that honours the server's ``reason``. Reconnect backoff 1, 2, 4 ... 30 s
for 60 s, then exit releasing the lock. Every (re)connect is a cold start.

Hard rule: never ``agent.prompt`` a terminal that is not in a roster. The
guard is ``Daemon._assert_roster_terminal``; a trip is counted as
``wrong_target`` in the ledger and must stay zero.

Delivery decisions are delegated to ``herdr_team.gate`` and the texts to
``herdr_team.nudge``; ``herdr_team.store`` owns the board, cursors, and the
roster file.
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import select
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from herdr_team import PLUGIN_ID, VERSION, attribution, capabilities, gate, nudge, paths, render, roster, sanitize, store
from herdr_team import charter as _charter
from herdr_team import identity as _identity
from herdr_team import launch as _launch
from herdr_team import links as _links
from herdr_team import permissions as _permissions
from herdr_team import models as _models
from herdr_team import context as _context
from herdr_team import platform_compat as _compat
from herdr_team import remote as _remote
from herdr_team import operator as _operator
from herdr_team import usage as _usage
from herdr_team import workdir as _workdir
from herdr_team import queue_ack as _queue_ack
from herdr_team import queue_archive as _queue_archive
from herdr_team import queue_delivery as _queue_delivery
from herdr_team import queue_webhook as _queue_webhook
from herdr_team import prompt_queue_aging as _queue_aging
from herdr_team.api import HerdrApi, IDENTITY_ENV_VARS, PROMPT_TIMEOUT_S, read_text, scrub_env
from herdr_team import api as _api
from herdr_team.errors import EXIT_DAEMON_DOWN, EXIT_OK, EXIT_REFUSED, EXIT_UNREACHABLE, HerdrTeamError, LockTimeout
from herdr_team.ledger import (
    RESULT_DRY,
    RESULT_HUNG,
    RESULT_LANDED_IN_TURN,
    RESULT_LANDED_WORKING,
    RESULT_NOT_SUBMITTED,
    RESULT_REFUSED,
    RESULT_TRANSIENT,
    RESULT_WRONG_OCCUPANT,
    Attempt,
    Ledger,
    now_iso,
)
from herdr_team.paths import FILE_STEM_RE as _FILE_STEM_RE
from herdr_team.paths import Layout, SessionPaths, TeamPaths, cli_launcher_path, ensure_session_dirs, ensure_team_dirs, plugin_root, resolve_layout, socket_allowed

HEARTBEAT_S = 30.0
TASK_TTL_MS = 120000
POLL_IDLE_S = 2.0
POLL_PENDING_S = 0.5
TAIL_TICK_S = 1.0
#: How long one ``agent.get`` "no such agent" answer is trusted by the callers
#: that only need to know whether to try at all (``AGENT_MISS_TTL_S`` readers:
#: the queue's member selection). PANE-RENAME-20261209-02 measured 3 792
#: failed ``agent.get`` in 240 s (~16/s), every one from a single daemon pid:
#: each non-human member of each team, re-asked on every tick for a pane that
#: was legitimately absent (a renamed pane, a member not yet started). The
#: number is a *volume* bound, not a freshness bound -- freshness comes from
#: the listing: ``poll_agents`` drops a miss the moment any ``agent.list``
#: shows the target again, so an agent that appears is picked up on the next
#: poll (0.5-2 s) whatever this says. Callers whose answer decides *what to
#: report* (``deliver``'s occupant check, the stalled-send classification)
#: pass ``cached=False`` and always pay for the truth.
AGENT_MISS_TTL_S = 5.0
#: The ``agent.get`` answers that mean "this target does not resolve to a live
#: agent" -- a fact about the target, worth remembering. ``server_not_running``
#: and ``herdr_timeout`` are absent on purpose: they say nothing about the
#: target, and remembering one would stop ``ping_failures`` from counting while
#: the server is down, which is what ends the subscription and reconnects.
AGENT_ABSENT_CODES = frozenset({"agent_not_found", "agent_not_running", "agent_target_ambiguous"})
#: Tick phases slower than this (ms) are logged to stderr so steady-state CPU
#: drivers (e.g. scan_teams every 2s, lead_escalate) can be isolated.
PHASE_SLOW_MS = 500.0
#: How often the daemon wakes the members whose work is stuck (one tick is one second).
MANAGER_NUDGE_INTERVAL_TICKS = 60
#: The operator-unblock watchdog re-reads whole work stores and archive-aware
#: board data; its own T is two hours, so one pass a minute is plenty. A pass per
#: tick cost ~4.5 s (2026-12-14), which pushed the agent poll past the 10 s
#: stable-window reset and livelocked nudge delivery (done_hold never elapsed).
OPERATOR_UNBLOCK_INTERVAL_S = 60.0
#: An owner holding unclaimed or stalled work is woken on the same one-minute
#: beat as the claim/review queues, not the five-minute idle beat.
HELD_WORK_INTERVAL_TICKS = MANAGER_NUDGE_INTERVAL_TICKS
#: How often the daemon wakes the manager to judge and assign. A judgement call is not a
#: per-minute event, and a manager pinged every minute learns to ignore the ping.
MANAGER_ASSIGN_INTERVAL_TICKS = 180
#: How often the daemon sends the team's lead the pending list: every item that
#: cannot move on its own (unclaimed, waiting for a review, blocked, waiting on
#: a dead dependency), each with the command that moves it. The lead resolves
#: and owns the solution path; the daemon only reports and wakes.
LEADER_PENDING_INTERVAL_TICKS = 180
#: How often the manager sweeps the team: idle seats, unowned work, verdicts and
#: open asks. A sweep is a look at the whole board, not a per-minute event.
MANAGER_SWEEP_INTERVAL_TICKS = 300
#: How often the seats that are sitting idle are told to drive their own work.
IDLE_AGENT_INTERVAL_TICKS = 60
#: How long an idle seat's request to the manager counts as "already asked".
#: Long enough that the manager has had a real chance to answer, short enough
#: that a seat whose request was ignored gets asked again.
IDLE_ASKED_WINDOW_S = 7200.0
#: Minimum idle time before nudging an agent who HAS held items but is idle (stalled worker).
#: Only nudges after ~5 minutes of idle with work assignments.
IDLE_NUDGE_AFTER_S = 300.0
#: How long a reported queue stays un-reported before the target is woken again. The nudge
#: ladder gives up after ``RENUDGE_AFTER_S`` (about 17 minutes); this is the daemon's own
#: backstop, and it fires inside that window so a target that read its nudge and did
#: nothing still gets asked again.
#: Reduced from 900s (15 min) to 120s (2 min) to ensure urgent items get re-nudged promptly.
MANAGER_NUDGE_REWAKE_S = 120.0
#: A peer ask is nudged to its target this long after it was posted, and only
#: once the target has READ it: before that the ordinary unread-mail nudge owns
#: it and a second voice would just duplicate the ladder. After it, the target
#: read the ask and did not answer -- a state nothing used to own.
PEER_ASK_TARGET_AFTER_S = 180.0
#: The same ask is re-nudged to its target at most this often, and this many times.
PEER_ASK_RENUDGE_S = 180.0
PEER_ASK_MAX_TARGET_NUDGES = 5
#: After the target reminder cap the seat is still reminded -- slowly, forever --
#: until the ask is answered or retracted. Bounded urgency, unbounded visibility.
PEER_ASK_LONG_REWAKE_S = 1800.0
#: After the target reminder cap, the seat's managers are re-told this often.
PEER_ASK_MANAGER_REWAKE_S = 3600.0
#: After this long the SENDER is told its ask is still unread, so the lossy
#: unread-mail ladder is not the only thing standing between the two seats.
PEER_ASK_UNREAD_AFTER_S = 600.0
#: The reviewer reminder ladder (a settled item waiting on a verdict): first
#: reminder after this long, fast ones at RENUDGE, then slow ones forever, and a
#: lead escalation at the cap. Bounded urgency, unbounded visibility.
REVIEW_WAITING_AFTER_S = 300.0
REVIEW_RENUDGE_S = 900.0
REVIEW_RENUDGE_FAST = 5
REVIEW_RENUDGE_LONG_S = 1800.0
REVIEW_MANAGER_REWAKE_S = 3600.0
#: De-stall sweep: after this many sweeps with no disposition the lead is named,
#: and named again at this interval while the wait stands.
DE_STALL_ESCALATE_AFTER = 2
DE_STALL_REWAKE_S = 1800.0
#: After this long the SENDER is told to escalate instead of waiting.
PEER_ASK_ESCALATE_AFTER_S = 900.0
PEER_ASK_ESCALATE_REWAKE_S = 1200.0
#: A seat whose pane has been working with no work item for this long is doing
#: something the tracker cannot see. Long enough that a quick reply or a probe
#: is not it; short enough to catch a side errand before it becomes a habit.
OFFBOOK_AFTER_S = 600.0
#: Re-nudge the same off-book seat at most this often.
OFFBOOK_REWAKE_S = 1800.0
#: Above this many unread posts one nudge becomes a digest: the per-post span
#: stops being useful, and a summary says what actually waits.
DIGEST_AFTER = 12
#: A digest re-nudges on this fixed cadence instead of the 120/300/600 ladder.
DIGEST_RENUDGE_S = 300.0
#: The manager sweep names a seat's backlog above this many unread posts.
BACKLOG_SWEEP_AFTER = 10
#: A seat counts as active when its pane is not idle/done, or when it posted this
#: recently -- an agent goes idle between turns, and that is not the end of its work.
OFFBOOK_ACTIVITY_WINDOW_S = 1800.0
#: An idle gap longer than this resets the accumulated active time. Shorter gaps
#: only pause it, so a turn boundary does not restart the clock.
OFFBOOK_IDLE_GRACE_S = 180.0
#: The most one tick may add: a daemon pause is not work.
OFFBOOK_TICK_CAP_S = 90.0
#: How long an item awaiting review (in_progress/assigned with review_by) stays quiet before
#: triggering an adversarial collaborative dialogue to unblock it. Uses the same threshold as
#: QUIET_AFTER_S (5 minutes) from work.py.
ADVERSARIAL_DIALOGUE_AFTER_S = 300.0
RECONNECT_BACKOFF_S = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)
RECONNECT_GIVE_UP_S = 60.0
#: ``plugin.list`` poll interval. PK-08 needs a disabled plugin to clear its tokens and view and
#: stop the daemon within 15 s; the plan's 60 s (measured live: 54 s) missed that by 4x.
REGISTRY_POLL_S = 10.0
#: Env the daemon must not inherit (plan S-07): the identity trio plus the session name and the
#: private TUI client socket. ``HERDR_SOCKET_PATH`` is pinned instead, so nothing else selects a server.
DAEMON_DROPPED_ENV_VARS = tuple(IDENTITY_ENV_VARS) + ("HERDR_SESSION", "HERDR_CLIENT_SOCKET_PATH")
GRACE_WINDOW_S = 30.0
#: How long ``_apply_name`` waits before re-sending the same name to the same pane. A pane Herdr
#: lists with no name is re-applied on every tick until the rename lands; this bounds how often the
#: agent visibly renames itself in its own harness (live 2026-12-04: "still getting these renames").
NAME_REAPPLY_COOLDOWN_S = 300.0
#: After a (re)connect the daemon re-runs ``cmd_ui.reconcile_console`` this many seconds later, and again while a
#: labelled ``Team console`` pane stays unresolved (foreground unknown or a launch in its grace), bounded (RT-05).
CONSOLE_RECONCILE_DELAY_S = 3.0
CONSOLE_RECONCILE_ATTEMPTS = 12
LOCK_TAKEOVER_WAIT_S = 10.0
SUBSCRIPTIONS = ("pane.agent_detected", "pane.closed", "pane.exited", "pane.moved", "pane.focused", "pane.updated")

SUPPORTED_HERDR_MAJOR_MINORS = ("0.8", "0.9")
VERSION_WATCH_S = 5.0
RECONCILE_POLL_S = 10.0
#: The team artifacts walk is filesystem work on a per-team loop, so it runs on
#: its own slow cadence rather than with every ``scan_teams`` (every 2 s).
ARTIFACTS_POLL_S = 10.0
#: How often the unread sweep looks for an idle member holding mail nothing woke it for.
IDLE_SWEEP_POLL_S = 10.0
#: How often a member's context is re-read from its harness's own files. The
#: read is a tail of one file, skipped entirely when that file has not moved.
CONTEXT_POLL_S = 15.0
#: How often to look for asks waiting on the operator, and how long to leave
#: the popup slot alone after a failed open. The slot is shared with compose,
#: the picker and the popups the operator opens themselves, so ``ui_busy`` is
#: an ordinary answer here, not an error: back off and try again.
ASK_POLL_S = 5.0
ASK_POPUP_RETRY_S = 30.0
#: How long a question from the team lead to the operator may go unanswered
#: before the daemon escalates via direct prompt. The lead is the one who
#: routes work and needs decisions to unblock the team; 10 min default.
LEAD_QUESTION_ESCALATE_S = 600.0
#: How often to look for a lead question that has aged past the threshold.
#: The scan reads up to ``LEAD_ESCALATE_LOOKBACK`` board records per team, so
#: it must not ride the ~2 s tick: every tick meant 2000 records x 4 teams
#: several times a second and 8 CPU-hours in one day (live 2026-12-05). The
#: threshold is 10 min, so a 30 s look still escalates within half a minute of
#: becoming due.
LEAD_ESCALATE_POLL_S = 30.0
#: Board lookback for that scan. Sized to catch a question older than the
#: standard asks window (400) but bounded, because the whole window is read
#: and re-walked on every poll.
LEAD_ESCALATE_LOOKBACK = 2000
#: How long before the SAME unanswered question is escalated again. The scan
#: re-walks the window every poll, so without this an operator who did not
#: answer got the same toast every 30 s (120 times an hour) for as long as the
#: question stayed open. One toast per half hour is enough to be noticed
#: without becoming noise; a new question still escalates on the next poll.
LEAD_ESCALATE_REPEAT_S = 1800.0
#: How long a *steady* divergence set may stand before the daemon re-posts it.
#: ``verify`` runs every five minutes and a broken cache can stay broken all
#: day, so posting per critical tick would append ~288 records a day per team
#: and bury the board. A changed set (a row fixed, a new row broken) posts
#: immediately; an unchanged one is restated once an hour. Unlike
#: ``LEAD_ESCALATE_REPEAT_S`` this is not pure de-duplication: a divergence the
#: daemon cannot repair has to keep asking, because the seats read the board
#: and nothing else tells them the cache they trust is wrong.
VERIFY_NOTICE_REPEAT_MS = 60 * 60 * 1000
#: The ``team_context`` sidebar token fades if the notifier stops reading, the
#: same health signal ``team_task`` uses.
CONTEXT_TTL_MS = 120000
#: Watch (0.21, ``herdr_team.activity``): an unchanged ``team_doing`` line is
#: restamped this often (its TTL is 60 s, the refresh itself every 15 s), and the
#: read caches of agents nobody watches are swept this often.
WATCH_RESTAMP_S = 30.0
WATCH_PRUNE_S = 3600.0
#: How often pending ``canvas_changed`` summaries are flushed (contract 9.1), so
#: a quiet author's last strokes are still announced.
CANVAS_NOTICE_POLL_S = 30.0
#: How long a typed ``/compact`` or ``/clear`` may go unobserved before the
#: daemon gives up waiting for its effect. Not a completion timer: the job is
#: closed by what actually happens (a new session, a new phase, a context that
#: fell), and this only bounds how long it stays open when nothing does.
#: Claude's compaction runs two to three minutes here, so the bound is well
#: past that rather than near it.
CONTROL_OBSERVE_S = 360.0
#: A context reading this much below the one taken when the keystroke landed
#: counts as the compaction having happened. Compaction rewrites the history
#: into a summary, so the drop is large; a normal turn only ever adds.
CONTROL_DROP_RATIO = 0.7
#: Between two control lines typed in one job (``/model`` then ``/effort``):
#: Claude answers each at once, but a second line typed on top of the first
#: would land while the first is still being read.
CONTROL_LINE_GAP_S = 1.0
# Codex classifies a fast synthetic character burst as a paste and suppresses
# Enter for 120 ms. Let slash-command text settle before pressing Enter so the
# TUI dispatches it instead of leaving it as a draft.
CONTROL_SUBMIT_GAP_S = 0.2
#: OpenCode 1.18's full TUI aborts while creating a session when its pane is
#: narrower than this layout width (38 layout columns are 40 PTY columns in
#: the bordered Herdr pane tested here). Refuse before ``/exit`` so a cramped
#: layout never turns a healthy member into a crashed shell.
OPENCODE_FRESH_TUI_MIN_WIDTH = 38
#: How often a team's manager cursor is checked against the messages another
#: team's manager sent it, so the sender's console can show ``read by``.
LINK_RECEIPT_POLL_S = 5.0
#: How often a half-finished cross-team send is looked for (``links.flush_outbox``).
LINK_OUTBOX_POLL_S = 10.0
#: How often debated disputes are checked for their escalation deadline.
DISPUTE_POLL_S = 30.0
#: A restart (``model --apply restart``) exits the agent and resumes its
#: session with new flags. These bound each half so a member cannot sit in
#: limbo: the exit keystroke must empty the pane, and the resumed agent must
#: come back and re-report its session.
RESTART_EXIT_S = 30.0
RESTART_START_S = 90.0
#: How long a restart keeps starting its agent again while Herdr still holds
#: the exited agent's name on the same pane (``launch.name_held_by_own_pane``).
RESTART_NAME_WAIT_S = 10.0
#: Minimum gap between two swept nudges for one member. A broadcast never
#: interrupts on its own, so this is the pace at which a chatty team's
#: announcements reach an idle teammate: one nudge, not one per post.
IDLE_SWEEP_AFTER_S = 180.0
#: Floor between two rewrites of a team's ``board.md`` snapshot. The board can
#: move many times a minute and the file is the whole archive, so it is written
#: on change but no more often than this.
BOARD_SNAPSHOT_MIN_INTERVAL_S = 60.0
#: Floor between two rewrites of a team's ``canvas.md``/``canvas.json`` mirror.
#: Much shorter than the board's: the canvas is what a new team inherits, a
#: drawing session moves it in bursts, and reading the version to find out
#: whether it moved at all is one cheap lock-free tail read of the event log.
CANVAS_SNAPSHOT_MIN_INTERVAL_S = 10.0
#: How each system event is proactively delivered. Every system record remains
#: visible board awareness; this table alone may turn one into a wake or toast:
#: ``wake: all`` nudges every member when the record is ``urgent``, ``wake:
#: named`` gives each named member an ordinary (gated) nudge, ``toast`` reaches
#: the operator's toast queue. One table, because the two lists this replaced
#: were maintained by hand and the manager announcement shipped on neither --
#: written to the board, delivered to no one.
SYSTEM_EVENT_DELIVERY: Dict[str, Dict[str, Any]] = {
    "charter_updated": {"wake": "all"},
    "member_joined": {"wake": "all"},
    "knowledge_updated": {"wake": "all"},
    "instructions_updated": {"wake": "all"},
    "manager_changed": {"wake": "all", "toast": True},
    "context_high": {"wake": "named"},
    "model_changed": {"wake": "named"},
    "profile_changed": {"wake": "named"},
    "link_established": {"wake": "named"},
    "link_broken": {"wake": "named"},
    "link_read": {},  # a receipt for the sending console; nobody is woken
    # A park on an operator-held gate, as one structured ask: the owner is woken to
    # post/verify it, and the auto-reply answers the record itself.
    "operator_ask": {"wake": "named"},
    "board_cleared": {},  # visible on the board and in hook context; nobody is woken
    "work_orphan": {"wake": "named"},  # work whose owner is human/absent/terminal-less: manager + lead must reassign it
    "work_ready": {"wake": "named"},  # a dependency settled: the owner can start
    "work_review": {"wake": "named"},  # a settled item is waiting for a named reviewer
    # The reviewer did not act on the first wake: reminded on a ladder until it
    # does, with the exact `work review` command and a lead escalation.
    "work_review_waiting": {"wake": "named"},
    # De-stall: the manager is woken with the decision; a closure is awareness only.
    "de_stall": {"wake": "named"},
    "de_stall_closed": {},
    "work_changes": {"wake": "named"},  # a reviewer asked for changes: the owner must act
    "work_blocked": {"wake": "named"},  # an item is blocked: the owner must unblock or get a ruling
    "work_quiet": {"wake": "named"},  # an item has been quiet >5 min: the owner must post progress
    "work_awaiting_review_stalled": {"wake": "named"},  # an awaiting-review item stalled >5 min: trigger adversarial dialogue
    "work_decide": {"wake": "named"},  # a blocked item is the manager's/lead's to rule, reassign or cancel: never the operator's
    "manager_nudge": {"wake": "named"},  # the manager's queue needs judgement: only the manager can assign
    "leader_pending": {"wake": "named"},  # the lead's pending list: items that cannot move on their own
    "manager_sweep": {"wake": "named"},  # the manager's look at the whole team
    "manager_formalize_nudge": {"wake": "named"},  # the 15-minute formalize beat for ONE manager
    "manager_formalize_unresolved": {"wake": "all"},  # no manager/lead to nudge: say it once
    "idle_agent": {"wake": "named"},  # a seat sitting idle while its work waits on someone else
    # A peer's ask was read and not answered: the target gets the reminder, and
    # the sender gets an escalation lane when it stays open.
    "peer_ask": {"wake": "named"},
    "peer_ask_escalate": {"wake": "named"},
    "peer_ask_unread": {"wake": "named"},
    # A seat working with no work item: the tracker cannot see what it is doing.
    "work_offbook": {"wake": "named"},
    "work_cancelled": {},
    # The cache a seat reads disagrees with beads and the daemon could not fix
    # it. Awareness, not a wake: the record is addressed to ``all``, so it lands
    # in every seat's unread count and hook context -- the surface a seat
    # actually reads -- while staying out of the toast queue. Deliberately not
    # urgent: the tick re-posts a *steady* divergence hourly, and waking twenty
    # seats an hour for a fault they cannot individually clear is how a notice
    # becomes noise and then gets ignored.
    "work_cache_diverged": {},
    # 0.24.1: direct_prompt delivery receipt -- operator awareness only,
    # addressed to human, no agent wake (opencode-1-7vi).
    "direct_prompt": {},
    "fact_added": {},  # peer notes: awareness, never a wake
    "fact_retired": {},
    "fact_disputed": {},  # ``observe``: addressed to the human only, so no agent sees it
    "fact_conflict": {"wake": "named", "toast": True},  # ``debate`` names the authors, ``escalate`` the manager or you
    "fact_resolved": {},
    "contradictions_changed": {},
    "schedule_failed": {"toast": True},
    "schedule_missed": {},
    "canvas_changed": {},  # one coalesced line per author per minute: awareness, drawing never wakes
    "canvas_sent": {"wake": "named", "toast": True},  # a canvas @mention or the operator's "send to member"
    "whiteboard_state": {},  # the layer, a team's canvas or its viz switched: awareness, except a canvas that came on (canvas_came_on)
}
URGENT_SYSTEM_EVENTS = tuple(e for e, d in SYSTEM_EVENT_DELIVERY.items() if d.get("wake") == "all")
NAMED_SYSTEM_EVENTS = tuple(e for e, d in SYSTEM_EVENT_DELIVERY.items() if d.get("wake") == "named")
TOAST_SYSTEM_EVENTS = tuple(e for e, d in SYSTEM_EVENT_DELIVERY.items() if d.get("toast"))
#: Unanswered asks the daemon keeps in memory per team (``TeamState.open_asks``).
OPEN_ASKS_MAX = 400

#: Bounded retries for the automated operator reply: a board write can lose a
#: lock race, and a lost reply leaves the sender waiting on a human.
AUTO_REPLY_ATTEMPTS = 3
#: A change is announced only once the tree has stopped moving for one whole
#: poll, so a build or a data dump yields one record instead of one every ten
#: seconds. That costs a single drop up to ``2 * ARTIFACTS_POLL_S`` of latency,
#: which is free in practice: a member reads the board at its next turn anyway.
#: A tree that never settles is still announced this often.
ARTIFACTS_MAX_WAIT_S = 300.0
#: Floor between two records for one team, applied only after one has posted,
#: so the first drop is never delayed.
ARTIFACTS_MIN_INTERVAL_S = 60.0
RECONCILE_POLL_BOUND_S = 300.0
JOBS_POLL_S = 0.5
WHO_COALESCE_S = 1.0
HOLD_REEVALUATE_S = 5.0
TRANSIENT_BACKOFF_MIN_S = 3.0
TRANSIENT_BACKOFF_MAX_S = 60.0
PANE_STUCK_S = 60.0
STALLED_READ_DELAY_S = 1.5
LANDED_FAST_MS = 250.0
#: ``say`` (a human line typed into a member now, docs/cli.md section 7): the socket timeout of its one
#: ``agent.prompt`` (sent without ``wait``, so a stall costs at most this per tick), the asynchronous
#: confirmation window, and the age past which a job left over from a dead daemon is refused as stale.
SAY_PROMPT_TIMEOUT_S = 5.0
SAY_CONFIRM_S = 5.0
SAY_MAX_AGE_S = 10.0
#: Origins whose ``direct`` records the daemon types: the verified console only (``cmd_board.SAY_VIAS``).
SAY_VIAS = ("console",)
#: Kinds verified live to queue text typed into a running turn (``!!``); other kinds are typed but flagged.
FORCE_VERIFIED_KINDS = ("claude", "codex", "opencode", "pi")
RENUDGE_AFTER_S = (120.0, 300.0, 600.0)
#: A post batch that arrived *after* a landing is new information, so it earns one
#: immediate attempt instead of inheriting the previous post's place on
#: ``RENUDGE_AFTER_S``. This bounds how many such attempts one landing schedule may
#: spend; the *time* floor is deliberately not duplicated here -- gate 11's
#: ``min_interval_ms`` (20 s by default, per team) is the one floor between two
#: nudges, it already has its own single-use exception, and a second floor next to
#: it would hide the gate's own reason for waiting.
FOLLOW_UP_MAX = 3
# The post TTL (plan 8.3, 30 min of target-active time) is ``gate.POST_TTL_MS``, per team via ``config.gate.post_ttl_ms``.
BRIEF_ACK_S = 90.0
DIALOG_TOAST_AFTER_S = 600.0
#: Holds that can last until someone acts. They share one stall clock (see ``_note_hold``)
#: so an interleaved idle-stability hold cannot keep resetting the escalation.
#: ``focused`` is not here: gate 10 has its own 5 min max-hold and proceeds after it.
ESCALATE_HOLDS = frozenset({"dialog", "draft_present", "blocked"})
#: A swap operation stuck in one phase this long is escalated: the member cannot receive
#: anything until someone runs ``swap --retry`` or ``swap --cancel``.
SWAP_STALL_AFTER_S = 600.0
TOAST_RETRY_BUSY_S = 1.1
TOAST_GIVE_UP_S = 30.0
#: How long the ``disabled`` verdict is trusted before one more ``notification.show`` probe.
TOAST_DISABLED_RECHECK_S = 60.0
TOAST_RETRY_NO_CLIENT_S = 15.0
TOAST_GLOBAL_INTERVAL_S = 1.0
KIND_UNVERIFIED_TOAST_S = 3600.0
LOG_ROTATE_BYTES = 1024 * 1024
LOG_ROTATE_KEEP = 3
PING_FAILURES_BEFORE_RECONNECT = 3
STATUS_PIPE_TIMEOUT_S = LOCK_TAKEOVER_WAIT_S * 2 + 10.0
#: A Claude Stop-hook block for seqs at or above the pending ones suppresses nudges this long (plan 12, SK-08).
STOP_BLOCK_SUPPRESS_S = 600.0
#: ``team_task`` is restamped when its value changed or this long after the last stamp (TTL 120 s; plan 5.3, register).
TASK_RESTAMP_S = 90.0
#: A kind becomes ``verified`` in kinds.json after this many round trips at ``KIND_VERIFY_CLEAN_RATE`` (plan 8.3).
KIND_VERIFY_WINDOW = 20
KIND_VERIFY_CLEAN_RATE = 0.9

_MANIFEST_VERSION_RE = re.compile(r'^version\s*=\s*"([^"\n]*)"', re.M)


# --------------------------------------------------------------------------
# small helpers


def _now_ms(clock: Callable[[], float]) -> float:
    return clock() * 1000.0


def _short_age(seconds: float) -> str:
    """A short human age for a nudge text: ``4m``, ``1h05m``."""
    minutes = max(0, int(seconds // 60))
    if minutes < 60:
        return "{}m".format(minutes)
    return "{}h{:02d}m".format(minutes // 60, minutes % 60)


def _parse_iso(value: Optional[str]) -> Optional[float]:
    """Seconds since the epoch for an ISO-8601 UTC timestamp (``Z`` or an offset), else None.

    Timezone-aware throughout: a ``Z`` suffix is UTC and a naive timestamp
    is taken as UTC, never as local time (the daemon's TTLs, heartbeat age,
    and mute expiries all go through here, so this must not depend on the
    host zone).
    """
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        parsed = None
    if parsed is None:
        # ``fromisoformat`` on 3.9 accepts only 3 or 6 fractional digits; fall back to a strict parse.
        match = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(?:([+-]\d{2}):?(\d{2})|\+00:00)?$", text)
        if not match:
            return None
        try:
            base = calendar.timegm(time.strptime(match.group(1) + "T" + match.group(2), "%Y-%m-%dT%H:%M:%S"))
        except (ValueError, OverflowError):
            return None
        frac = float("0." + match.group(3)) if match.group(3) else 0.0
        offset = 0
        if match.group(4) is not None:
            sign = -1 if match.group(4).startswith("-") else 1
            offset = sign * (abs(int(match.group(4))) * 3600 + int(match.group(5)) * 60)
        return base + frac - offset
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _document_sync_quote(word: str) -> str:
    from . import document_sync as _document_sync

    return _document_sync.quote(word)


def _inherited_line(record: Dict[str, Any]) -> str:
    """The operator's one board record about a hold or a checked copy in the team folder.

    Delegation, so the board and ``project render`` can never word one record two ways: both registers live beside
    the record, in ``document_sync.describe_inherited``.
    """
    from . import document_sync as _document_sync

    return _document_sync.describe_inherited(record)


def _inherited_extra(record: Dict[str, Any]) -> Dict[str, Any]:
    """The record as board-record detail. ``kind`` is the record's own field, so it is renamed: passed through, it
    raised ``record_invalid`` inside ``system_record`` and took the whole workdir refresh down with it."""
    out = {"document": record.get("path"), "document_kind": record.get("kind")}
    for key in ("held", "reason", "snapshot", "regenerated", "member", "command"):
        if record.get(key) not in (None, [], ""):
            out[key] = record[key]
    return out


def _short_text(text: Any, limit: int) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def read_manifest_version(root: Optional[Path] = None) -> Optional[str]:
    """``version = "..."`` from ``herdr-plugin.toml``; None when unreadable or unparseable."""
    path = (root or plugin_root()) / "herdr-plugin.toml"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = _MANIFEST_VERSION_RE.search(text)
    if not match:
        return None
    return match.group(1)


def read_code_digest() -> str:
    """Identify installed Python source once at startup, even without a version bump."""
    import hashlib
    digest = hashlib.sha256()
    for path in sorted((plugin_root() / "herdr_team").glob("*.py")):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


def socket_inode(path: Path) -> Optional[int]:
    try:
        return os.stat(path).st_ino
    except OSError:
        return None


# --------------------------------------------------------------------------
# daemon.json and process identity


@dataclass
class DaemonInfo:
    pid: int
    start_time: str
    beat_at: str
    socket: str
    socket_inode: Optional[int]
    version: str
    herdr_version: Optional[str]
    protocol: Optional[int]
    manifest_version: Optional[str] = None
    last_ping_at: Optional[str] = None
    started_at: Optional[str] = None
    identity_env_unset: Optional[bool] = None
    capabilities: Optional[Dict[str, Optional[bool]]] = None
    code_digest: Optional[str] = None

    def to_json(self) -> Dict[str, Any]:
        obj: Dict[str, Any] = {
            "pid": int(self.pid),
            "start_time": self.start_time,
            "beat_at": self.beat_at,
            "socket": self.socket,
            "socket_inode": self.socket_inode,
            "version": self.version,
            "herdr_version": self.herdr_version,
            "protocol": self.protocol,
        }
        if self.manifest_version is not None:
            obj["manifest_version"] = self.manifest_version
        if self.code_digest is not None:
            obj["code_digest"] = self.code_digest
        if self.last_ping_at is not None:
            obj["last_ping_at"] = self.last_ping_at
        if self.started_at is not None:
            obj["started_at"] = self.started_at
        if self.identity_env_unset is not None:
            obj["identity_env_unset"] = self.identity_env_unset
        if self.capabilities is not None:
            obj["capabilities"] = dict(self.capabilities)
        return obj

    @classmethod
    def from_json(cls, obj: Dict[str, Any]) -> "DaemonInfo":
        def _int(value: Any) -> Optional[int]:
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        pid = _int(obj.get("pid"))
        if pid is None:
            raise ValueError("daemon.json has no pid")
        return cls(
            pid=pid,
            start_time=str(obj.get("start_time") or "").strip(),
            beat_at=str(obj.get("beat_at") or ""),
            socket=str(obj.get("socket") or ""),
            socket_inode=_int(obj.get("socket_inode")),
            version=str(obj.get("version") or ""),
            herdr_version=obj.get("herdr_version") if isinstance(obj.get("herdr_version"), str) else None,
            protocol=_int(obj.get("protocol")),
            manifest_version=obj.get("manifest_version") if isinstance(obj.get("manifest_version"), str) else None,
            code_digest=obj.get("code_digest") if isinstance(obj.get("code_digest"), str) else None,
            last_ping_at=obj.get("last_ping_at") if isinstance(obj.get("last_ping_at"), str) else None,
            started_at=obj.get("started_at") if isinstance(obj.get("started_at"), str) else None,
            identity_env_unset=obj.get("identity_env_unset") if isinstance(obj.get("identity_env_unset"), bool) else None,
            capabilities=dict(obj["capabilities"]) if isinstance(obj.get("capabilities"), dict) else None,
        )


def process_start_time(pid: int) -> Optional[str]:
    """The identity token of a live process, or None when it is gone.

    unix: ``ps -o lstart=`` trimmed. Windows: the process creation time as
    ``YYYY-MM-DDTHH:MM:SSZ`` (UTC, second precision). The Windows event
    hook computes the same token through ``Get-Process``; see
    ``herdr_team.platform_compat``.
    """
    return _compat.process_start_time(pid)


def pid_alive(pid: int) -> bool:
    """True when a process with this pid exists.

    Windows note: ``os.kill(pid, 0)`` would TERMINATE the process there, so
    the Windows branch asks the kernel for the exit code instead.
    """
    return _compat.pid_alive(pid)


def read_daemon_info(session: SessionPaths) -> Optional[DaemonInfo]:
    obj = store.read_json(session.daemon_json, default=None)
    if not isinstance(obj, dict):
        return None
    try:
        return DaemonInfo.from_json(obj)
    except ValueError:
        return None


def write_daemon_info(session: SessionPaths, info: DaemonInfo) -> None:
    store.write_json(session.daemon_json, info.to_json(), fsync=False)


def info_alive(info: Optional[DaemonInfo]) -> bool:
    if info is None or info.pid <= 0 or not info.start_time:
        return False
    if not pid_alive(info.pid):
        return False
    live = process_start_time(info.pid)
    return live is not None and live == info.start_time


def daemon_alive(session: SessionPaths) -> bool:
    """Live pid whose start time matches ``daemon.json`` (same rule as ``bin/hook``)."""
    return info_alive(read_daemon_info(session))


def beat_age_s(session: SessionPaths) -> Optional[float]:
    info = read_daemon_info(session)
    if info is None:
        return None
    beat = _parse_iso(info.beat_at)
    if beat is None:
        return None
    return max(0.0, time.time() - beat)


def stop_file(session: SessionPaths) -> Path:
    """The Windows stop-request file.

    Windows delivers no ``SIGTERM`` to a detached, console-less process, so
    the daemon polls this file instead; ``taskkill`` is the hard fallback.
    """
    return session.root / "daemon.stop"


def stop_daemon(session: SessionPaths, timeout_s: float = 10.0) -> bool:
    """Stop the pid in ``daemon.json`` only after the start time matches; True when it is gone."""
    info = read_daemon_info(session)
    if not info_alive(info):
        return False
    assert info is not None
    if _compat.IS_WINDOWS:
        try:
            with open(stop_file(session), "w", encoding="utf-8") as handle:
                handle.write(str(info.pid))
        except OSError:
            return False
        deadline = time.monotonic() + max(0.0, timeout_s)
        while time.monotonic() < deadline:
            if not pid_alive(info.pid) or process_start_time(info.pid) != info.start_time:
                return True
            time.sleep(0.05)
        # The daemon did not leave on its own; take the process down.
        _compat.terminate_pid(info.pid, force=True)
        return not pid_alive(info.pid)
    try:
        os.kill(info.pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    deadline = time.monotonic() + max(0.0, timeout_s)
    while time.monotonic() < deadline:
        if not pid_alive(info.pid) or process_start_time(info.pid) != info.start_time:
            return True
        time.sleep(0.05)
    return not pid_alive(info.pid)


# --------------------------------------------------------------------------
# detach


def _close_fds_except(keep: Sequence[int]) -> None:
    keep_set = set(int(fd) for fd in keep)
    if _compat.IS_WINDOWS:
        # Windows has no fork and no inherited-fd sweep worth doing here:
        # the detached child is spawned with ``close_fds=True`` and the
        # standard handles are replaced explicitly.
        return
    try:
        limit = os.sysconf("SC_OPEN_MAX")
    except (ValueError, OSError, AttributeError):
        limit = 1024
    if limit <= 0 or limit > 65536:
        limit = 65536
    start = 3
    for fd in sorted(keep_set):
        if fd >= start:
            if fd > start:
                os.closerange(start, fd)
            start = fd + 1
    if start < limit:
        os.closerange(start, limit)


def _open_log_fd(session: SessionPaths) -> int:
    return store.secure_open(session.daemon_log, os.O_WRONLY | os.O_APPEND | os.O_CREAT)


def rotate_log(path: Path, keep: int = LOG_ROTATE_KEEP, limit: int = LOG_ROTATE_BYTES) -> bool:
    """Rename ``path`` to ``.1`` (``.1`` to ``.2`` ...) when it exceeds ``limit``; True when rotated."""
    try:
        size = os.lstat(path).st_size
    except OSError:
        return False
    if size <= limit:
        return False
    for index in range(keep, 0, -1):
        src = Path(os.fspath(path) + ("" if index == 1 else ".{}".format(index - 1)))
        dst = Path(os.fspath(path) + ".{}".format(index))
        try:
            if index == keep:
                try:
                    os.unlink(dst)
                except FileNotFoundError:
                    pass
            os.replace(src, dst)
        except FileNotFoundError:
            continue
        except OSError:
            return False
    return True


def _identity_env_unset() -> bool:
    return not any(name in os.environ for name in IDENTITY_ENV_VARS)


def _session_env_unset() -> bool:
    """``HERDR_SESSION`` and ``HERDR_CLIENT_SOCKET_PATH`` gone: only the pinned socket selects a server."""
    return not any(name in os.environ for name in DAEMON_DROPPED_ENV_VARS if name not in IDENTITY_ENV_VARS)


def _stdio_description(session: SessionPaths) -> str:
    """Where fds 0-2 point, by device/inode comparison (no ``fcntl`` outside ``store``)."""
    names = []
    try:
        null_st = os.stat(_compat.DEV_NULL)
    except OSError:
        null_st = None
    try:
        log_st = os.stat(session.daemon_log)
    except OSError:
        log_st = None
    for fd in (0, 1, 2):
        try:
            st = os.fstat(fd)
        except OSError:
            names.append("fd{}=closed".format(fd))
            continue
        if null_st is not None and (st.st_dev, st.st_ino) == (null_st.st_dev, null_st.st_ino):
            names.append("fd{}=/dev/null".format(fd))
        elif log_st is not None and (st.st_dev, st.st_ino) == (log_st.st_dev, log_st.st_ino):
            names.append("fd{}=daemon.log".format(fd))
        else:
            names.append("fd{}=other".format(fd))
    return " ".join(names)


def _write_status(fd: Optional[int], obj: Dict[str, Any]) -> None:
    if fd is None:
        return
    data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        while data:
            written = os.write(fd, data)
            data = data[written:]
    except OSError:
        pass


def _write_status_file(path: Optional[Path], obj: Dict[str, Any]) -> None:
    """Report the daemon's start to a file.

    The unix daemon reports through an inherited pipe fd. Windows has no
    fork, so the detached child writes the same JSON line to a file the
    parent polls.
    """
    if path is None:
        return
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(obj, ensure_ascii=False) + "\n")
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
    except OSError:
        pass


def acquire_daemon_lock(session: SessionPaths, socket_path: Path, replace: bool, wait_s: float = LOCK_TAKEOVER_WAIT_S, log: Optional[Callable[[str], None]] = None) -> Tuple[Optional[store.FileLock], Dict[str, Any]]:
    """Take ``daemon.lock`` with the plan 8.1 takeover rules.

    Returns ``(lock, info)``; ``lock`` is None when another daemon keeps it and
    no takeover applies (``info['already_running']``). Takeover happens with
    ``replace`` or when the holder's recorded identity (socket path or socket
    inode) differs from ours; the holder is SIGTERMed only when its start
    time matches ``daemon.json``.
    """
    say = log or (lambda _m: None)
    lock = store.daemon_lock(session)
    if lock.try_acquire():
        return lock, {"replaced": False}
    say("daemon.lock held; waiting up to {:g}s".format(wait_s))
    try:
        lock.acquire(wait_s)
        return lock, {"replaced": False}
    except LockTimeout:
        pass
    holder = read_daemon_info(session)
    identity_differs = False
    if holder is not None:
        current_inode = socket_inode(socket_path)
        if holder.socket and os.path.realpath(holder.socket) != os.path.realpath(os.fspath(socket_path)):
            identity_differs = True
        elif holder.socket_inode is not None and current_inode is not None and holder.socket_inode != current_inode:
            identity_differs = True
    if not replace and not identity_differs:
        return None, {"already_running": True, "replaced": False, "holder": holder.to_json() if holder else None}
    if holder is not None and info_alive(holder):
        say("taking over from pid {} (replace={}, identity_differs={})".format(holder.pid, replace, identity_differs))
        _request_stop(session, holder.pid)
    try:
        lock.acquire(wait_s)
    except LockTimeout:
        if holder is not None and info_alive(holder):
            say("holder ignored the stop request; killing pid {}".format(holder.pid))
            _compat.terminate_pid(holder.pid, force=True)
            try:
                lock.acquire(2.0)
            except LockTimeout:
                return None, {"already_running": True, "replaced": False, "error": "daemon_lock_held"}
        else:
            return None, {"already_running": True, "replaced": False, "error": "daemon_lock_held"}
    return lock, {"replaced": True, "holder": holder.to_json() if holder else None}


def _request_stop(session: SessionPaths, pid: int) -> None:
    """Ask a running daemon to stop, the way this platform can.

    unix: ``SIGTERM``. Windows: the stop-request file the daemon polls
    (``taskkill`` cannot deliver a catchable signal to a detached,
    console-less process).
    """
    if _compat.IS_WINDOWS:
        try:
            with open(stop_file(session), "w", encoding="utf-8") as handle:
                handle.write(str(int(pid)))
        except OSError:
            pass
        return
    try:
        os.kill(int(pid), signal.SIGTERM)
    except OSError:
        pass


#: ``request_stop`` reason of the version watcher; the one exit that restarts itself.
STOP_MANIFEST_CHANGED = "manifest version changed"


def restart_argv(daemon: "Daemon") -> Optional[List[str]]:
    """The command a detached daemon execs after an upgrade exit, or None to stay down.

    Only the version watcher's exit restarts: a plugin updated by ``git pull``
    or ``herdr plugin install`` without ``daemon start --replace`` used to
    leave the session with no notifier and nothing typed anywhere until
    somebody noticed. ``daemon stop`` (the emergency stop), a disabled plugin,
    a Herdr version refusal and an unreachable server all stay down; Herdr's
    startup hook starts a fresh one when the server comes back.
    """
    if not getattr(daemon, "detached", False) or daemon.stop_reason != STOP_MANIFEST_CHANGED:
        return None
    if os.environ.get("HERDR_TEAM_NO_SELF_RESTART") == "1":
        return None
    if _compat.IS_WINDOWS:
        # A ``.cmd`` launcher cannot be exec'd; the interpreter is used and
        # the plugin root is put on PYTHONPATH so ``-m`` finds the package.
        return [sys.executable, "-m", "herdr_team.cli", "daemon", "start"]
    launcher = plugin_root() / "bin" / "herdr-synapse"
    if not _compat.is_executable(launcher):
        return None
    return [os.fspath(launcher), "daemon", "start"]


def forget_self(session: SessionPaths) -> None:
    """Drop ``daemon.json`` before the upgrade exec.

    ``execv`` keeps the pid and the process start time, so the ``daemon start``
    it becomes would find this very process "alive" in ``daemon.json`` and
    report the notifier already running: the upgrade then left the session with
    none at all (E2E, 2026-09-23). The lock is already released; nothing else
    reads the file as authority.
    """
    try:
        os.unlink(session.daemon_json)
    except OSError:
        pass


def _grandchild_main(
    layout: Layout,
    env: Dict[str, str],
    replace: bool,
    status_fd: Optional[int],
    allow_version: bool,
    dry_nudge: bool,
    status_path: Optional[Path] = None,
) -> None:
    """Runs in the detached grandchild; never returns.

    On Windows this is the detached child process itself (there is no
    fork): it reports through ``status_path`` instead of an inherited pipe
    fd.
    """
    session = layout.session
    exit_code = 1

    def report(obj: Dict[str, Any]) -> None:
        _write_status(status_fd, obj)
        _write_status_file(status_path, obj)

    try:
        os.chdir(os.fspath(session.root))
        null_fd = os.open(_compat.DEV_NULL, os.O_RDWR)
        rotate_log(session.daemon_log)
        log_fd = _open_log_fd(session)
        os.dup2(null_fd, 0)
        os.dup2(log_fd, 1)
        os.dup2(log_fd, 2)
        keep = [0, 1, 2]
        if status_fd is not None:
            keep.append(status_fd)
        _close_fds_except(keep)
        # 3..n are closed now; the lock fd is opened *after* this point.
        # ``env`` is the scrubbed copy from ``detach_and_run``; overlaying it on ``os.environ``
        # keeps whatever the caller inherited, so the dropped names are removed here as well
        # (observed live in S-07: ``HERDR_SESSION`` survived into the daemon before this pop).
        for name in DAEMON_DROPPED_ENV_VARS:
            os.environ.pop(name, None)
        for key, value in env.items():
            if key not in DAEMON_DROPPED_ENV_VARS:
                os.environ[key] = value
        sys.stdout = os.fdopen(1, "w", buffering=1, encoding="utf-8", errors="replace", closefd=False)
        sys.stderr = os.fdopen(2, "w", buffering=1, encoding="utf-8", errors="replace", closefd=False)

        def log(message: str) -> None:
            sys.stderr.write("{} [{}] {}\n".format(now_iso(), os.getpid(), message))
            sys.stderr.flush()

        # A stop request left over from a previous run must not stop this one.
        # ``stop_requested`` is only a restart-reason hint: a stop file on disk at start means
        # the previous daemon was told to stop (``daemon stop``), not that it crashed.
        stop_requested = stop_file(session).exists()
        try:
            stop_file(session).unlink()
        except OSError:
            pass
        try:
            wait_s = float(os.environ.get("HERDR_TEAM_LOCK_WAIT_S") or LOCK_TAKEOVER_WAIT_S)
        except ValueError:
            wait_s = LOCK_TAKEOVER_WAIT_S
        lock, lock_info = acquire_daemon_lock(session, layout.socket, replace, wait_s=wait_s, log=log)
        if lock is None:
            lock_info.setdefault("status", "already_running")
            report({"status": "already_running", "daemon": lock_info.get("holder")})
            log("another daemon holds the lock; exiting")
            exit_code = 0
            return
        api = HerdrApi(layout.socket, env=os.environ)
        daemon = Daemon(layout, dict(os.environ), api, dry_nudge=dry_nudge, allow_version=allow_version)
        daemon.lock = lock
        daemon.detached = True
        try:
            daemon.connect_server()
        except HerdrTeamError as err:
            if err.code == "herdr_version_mismatch":
                report({"status": "error", "error": err.to_json()})
                log("refusing to run: {}".format(err))
                lock.release()
                return
            log("server not reachable at start ({}); will retry".format(err))
        info = daemon.write_info(started=True)
        reason = attribution.classify_restart_reason(
            replace=replace,
            replaced=bool(lock_info.get("replaced")),
            holder=lock_info.get("holder"),
            stop_file_present=stop_requested,
        )
        attribution.record_restart(
            session,
            pid=info.pid,
            start_time=info.start_time,
            code_digest=info.code_digest,
            manifest_version=info.manifest_version,
            reason=reason,
            replaced_pid=(lock_info.get("holder") or {}).get("pid") if isinstance(lock_info.get("holder"), dict) else None,
            socket=info.socket,
            plugin_root=os.fspath(plugin_root()),
        )
        log("restart recorded: reason={} digest={} version={}".format(reason, info.code_digest, info.manifest_version))
        plugins_json = paths.config_dir(dict(os.environ)) / "plugins.json"
        violation = attribution.check_plugin_root(os.fspath(plugin_root()), plugins_json)
        if violation is not None:
            # Reports only. A roaming duplicate root is the stale-code condition in its real
            # form; it is never deleted from here, only surfaced for the operator.
            log("WARNING: active plugin root is the roaming duplicate: {} (marker {})".format(violation.get("plugin_root"), violation.get("marker")))
        log("started pid {} start_time {!r} socket {} {}".format(info.pid, info.start_time, layout.socket, _stdio_description(session)))
        log("identity env unset: {}; session env unset: {}".format(_identity_env_unset(), _session_env_unset()))
        report({"status": "started", "replaced": bool(lock_info.get("replaced")), "daemon": info.to_json()})
        if status_fd is not None:
            os.close(status_fd)
            status_fd = None
        exit_code = daemon.run()
        argv = restart_argv(daemon)
        if argv is not None:
            # The lock is released; the new code starts its own notifier and this process ends.
            log("restarting on the new code: {}".format(" ".join(argv)))
            forget_self(session)
            os.chdir(os.fspath(plugin_root()))
            if _compat.IS_WINDOWS:
                # ``os.execv`` cannot exec a ``.cmd``; the restart is a
                # detached child of the interpreter instead.
                restart_env = dict(os.environ)
                root = os.fspath(plugin_root())
                existing = restart_env.get("PYTHONPATH")
                restart_env["PYTHONPATH"] = root + (os.pathsep + existing if existing else "")
                restart_env["HERDR_TEAM_ROOT"] = root
                subprocess.Popen(argv, cwd=os.fspath(plugin_root()), env=restart_env,
                                 stdin=subprocess.DEVNULL, stdout=None, stderr=None)
            else:
                os.execv(argv[0], argv)
    except BaseException as err:  # noqa: BLE001 - the grandchild must never unwind into the parent's code
        try:
            report({"status": "error", "error": {"code": "daemon_start_failed", "message": "{}: {}".format(type(err).__name__, err)}})
            sys.stderr.write("{} daemon crashed: {}: {}\n".format(now_iso(), type(err).__name__, err))
            sys.stderr.flush()
        except Exception:  # noqa: BLE001
            pass
        exit_code = 1
    finally:
        if status_fd is not None:
            try:
                os.close(status_fd)
            except OSError:
                pass
        os._exit(exit_code)


def run_detached_child(
    layout: Layout,
    env: Mapping[str, str],
    replace: bool,
    status_path: Optional[Path],
    allow_version: bool,
    dry_nudge: bool,
) -> None:
    """Entry point of the Windows detached child (no fork on this platform)."""
    scrubbed = scrub_env(env, DAEMON_DROPPED_ENV_VARS)
    scrubbed["HERDR_SOCKET_PATH"] = os.fspath(layout.socket)
    _grandchild_main(layout, dict(scrubbed), replace, None, allow_version, dry_nudge, status_path=status_path)


def _detach_and_run_windows(
    layout: Layout,
    env: Mapping[str, str],
    replace: bool,
    allow_version: bool,
    dry_nudge: bool,
) -> Dict[str, Any]:
    """Windows daemonization: a detached child that reports through a file.

    There is no ``fork`` on Windows, so the daemon is spawned as a detached
    process (``DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP |
    CREATE_NO_WINDOW``) and the parent polls the status file the child
    writes. The protocol and the result shape are the unix ones.
    """
    session = layout.session
    status_path = session.root / "daemon.start.json"
    try:
        status_path.unlink()
    except OSError:
        pass
    argv = [
        sys.executable,
        "-m",
        "herdr_team.cli",
        "daemon",
        "start",
        "--detach-child",
        "--status-file",
        os.fspath(status_path),
    ]
    if replace:
        argv.append("--replace")
    if allow_version:
        argv.append("--allow-version")
    if dry_nudge:
        argv.append("--dry-nudge")
    child_env = dict(os.environ)
    child_env.update(scrub_env(env, DAEMON_DROPPED_ENV_VARS))
    child_env["HERDR_SOCKET_PATH"] = os.fspath(layout.socket)
    root = os.fspath(plugin_root())
    existing = child_env.get("PYTHONPATH")
    child_env["PYTHONPATH"] = root + (os.pathsep + existing if existing else "")
    child_env["HERDR_TEAM_ROOT"] = root
    t0 = time.monotonic()
    try:
        _compat.spawn_detached(argv, env=child_env, cwd=os.fspath(session.root))
    except OSError as err:
        return {
            "status": "error",
            "error": {"code": "daemon_start_failed", "message": "could not spawn the daemon: {}".format(err)},
            "intermediate_exit_ms": (time.monotonic() - t0) * 1000.0,
            "replaced": False,
        }
    result: Dict[str, Any] = {"status": "error", "error": {"code": "daemon_start_failed", "message": "daemon reported nothing"}}
    deadline = time.monotonic() + STATUS_PIPE_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            text = status_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            text = ""
        if text:
            try:
                parsed = json.loads(text.splitlines()[0])
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                result = parsed
            else:
                result = {"status": "error", "error": {"code": "daemon_start_failed", "message": "unparseable daemon report"}}
            break
        time.sleep(0.05)
    result["intermediate_exit_ms"] = (time.monotonic() - t0) * 1000.0
    result.setdefault("replaced", False)
    return result


def detach_and_run(layout: Layout, env: Mapping[str, str], replace: bool = False, allow_version: bool = False, dry_nudge: bool = False) -> Dict[str, Any]:
    """The double fork; returns in the original parent once the grandchild reported.

    The result is ``{"status": "started"|"already_running"|"error", "daemon": {...},
    "replaced": bool, "intermediate_exit_ms": float, "error": {...}}``.

    Windows has no ``fork``: the detached child is spawned as a process and
    reports through a status file instead of a pipe.
    """
    if _compat.IS_WINDOWS:
        return _detach_and_run_windows(layout, env, replace, allow_version, dry_nudge)
    session = layout.session
    ensure_session_dirs(session)
    scrubbed = scrub_env(env, DAEMON_DROPPED_ENV_VARS)
    scrubbed["HERDR_SOCKET_PATH"] = os.fspath(layout.socket)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    read_fd, write_fd = os.pipe()
    t0 = time.monotonic()
    pid = os.fork()
    if pid == 0:
        # intermediate child
        try:
            os.close(read_fd)
            os.setsid()
            grandchild = os.fork()
            if grandchild == 0:
                _grandchild_main(layout, scrubbed, replace, write_fd, allow_version, dry_nudge)
        except BaseException:  # noqa: BLE001
            _write_status(write_fd, {"status": "error", "error": {"code": "daemon_start_failed", "message": "fork failed"}})
        finally:
            os._exit(0)
    os.close(write_fd)
    _, _status = os.waitpid(pid, 0)
    intermediate_exit_ms = (time.monotonic() - t0) * 1000.0
    result: Dict[str, Any] = {"status": "error", "error": {"code": "daemon_start_failed", "message": "daemon reported nothing"}}
    buffer = b""
    deadline = time.monotonic() + STATUS_PIPE_TIMEOUT_S
    try:
        while time.monotonic() < deadline:
            remaining = max(0.0, deadline - time.monotonic())
            ready, _, _ = select.select([read_fd], [], [], remaining)
            if not ready:
                result = {"status": "error", "error": {"code": "daemon_start_failed", "message": "timed out waiting for the daemon to report"}}
                break
            chunk = os.read(read_fd, 65536)
            if not chunk:
                break
            buffer += chunk
            if b"\n" in buffer:
                break
    finally:
        os.close(read_fd)
    line = buffer.split(b"\n", 1)[0].strip()
    if line:
        try:
            parsed = json.loads(line.decode("utf-8", "replace"))
            if isinstance(parsed, dict):
                result = parsed
        except ValueError:
            result = {"status": "error", "error": {"code": "daemon_start_failed", "message": "unparseable daemon report"}}
    result["intermediate_exit_ms"] = intermediate_exit_ms
    result.setdefault("replaced", False)
    return result


def ensure_daemon(layout: Layout, env: Mapping[str, str]) -> bool:
    """Start the daemon when none is alive; True when one is running afterwards.

    Honours ``allowed-sockets`` exactly like ``daemon start`` (plan 4.1 /
    PK-07): a socket the rig has not listed never gets a daemon forked
    against it, whichever command asked (``create``, ``add``, ``bind``,
    the team-up action).
    """
    if daemon_alive(layout.session):
        return True
    try:
        if not socket_allowed(layout.config_dir, layout.socket):
            return False
    except HerdrTeamError:
        return False
    try:
        result = detach_and_run(layout, env)
    except OSError:
        return False
    if result.get("status") not in ("started", "already_running"):
        return False
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if daemon_alive(layout.session):
            return True
        time.sleep(0.05)
    return daemon_alive(layout.session)


# --------------------------------------------------------------------------
# fallbacks for modules owned by other implementers


def _artifacts_watch_enabled(doc: Dict[str, Any]) -> bool:
    """``config.artifacts.watch``: an operator can turn the watcher off per team."""
    config = doc.get("config") if isinstance(doc, dict) else None
    artifacts = config.get("artifacts") if isinstance(config, dict) else None
    if not isinstance(artifacts, dict):
        return True
    return artifacts.get("watch") is not False


def _queue_team_enabled(doc: Dict[str, Any]) -> bool:
    """``config.queue.enabled``: an operator can turn the drain off per team.

    Absent means on - a team that never configures the queue and never uses it
    pays one empty read per tick (the store returns nothing for a missing file).
    """
    config = doc.get("config") if isinstance(doc, dict) else None
    queue_cfg = config.get("queue") if isinstance(config, dict) else None
    if not isinstance(queue_cfg, dict):
        return True
    return queue_cfg.get("enabled") is not False


DEFAULT_WORK_FALLBACK_AFTER_S = 300
MIN_WORK_FALLBACK_AFTER_S = 1
MAX_WORK_FALLBACK_AFTER_S = 3600


def _work_config(team: Any) -> Dict[str, Any]:
    doc = getattr(team, "roster", None)
    if not isinstance(doc, dict):
        return {}
    config = doc.get("config") if isinstance(doc.get("config"), dict) else None
    work = config.get("work") if isinstance(config, dict) else None
    return work if isinstance(work, dict) else {}


def _work_assigner(team: Any) -> str:
    """``config.work.assigner``: ``"manager"`` (default), ``"supervisor"`` or ``"both"``.

    Ownership rule 7 of the supervisor design: with ``"supervisor"`` the daemon
    stops telling the manager about ready-but-unassigned items; the supervisor's
    ``work assign`` replaces it. ``"both"`` keeps the manager's nudge (the
    manager assigns first) and lets the supervisor step in only as a fallback
    after ``config.work.fallback_after`` seconds -- see
    ``_nudge_manager_for_team`` and ``_work_fallback_after``. Unset, empty or
    unknown values keep today's behaviour (the manager).
    """
    value = _work_config(team).get("assigner")
    return value if value in ("manager", "supervisor", "both") else "manager"


def _work_fallback_after(team: Any) -> int:
    """``config.work.fallback_after`` seconds the manager gets under ``"both"``.

    Clamped to a sane window so a typo cannot hand out work instantly or wait
    for a day. Only meaningful when ``_work_assigner`` returns ``"both"``.
    """
    value = _work_config(team).get("fallback_after")
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return DEFAULT_WORK_FALLBACK_AFTER_S
    return max(MIN_WORK_FALLBACK_AFTER_S, min(MAX_WORK_FALLBACK_AFTER_S, seconds))


def _load_roster_doc(team: TeamPaths) -> Optional[Dict[str, Any]]:
    doc = store.read_json(team.team_json, default=None)
    if not isinstance(doc, dict) or not isinstance(doc.get("members"), list):
        return None
    return doc


def update_roster(team: TeamPaths, mutate: Callable[[Dict[str, Any]], Any]) -> Optional[Dict[str, Any]]:
    """Lock, load, ``mutate(doc)`` in place, bump ``revision``, write; None when the team is gone."""
    try:
        return store.RosterStore(team).update(mutate)
    except HerdrTeamError as err:
        if err.code == "team_not_found":
            return None
        raise


def read_board_records(team: TeamPaths, since_seq: int = 0) -> List[Dict[str, Any]]:
    """Records with ``seq > since_seq`` from the active board, sorted and deduped; never locks."""
    return list(store.BoardStore(team).read(since_seq=since_seq))


def _board_max_seq(team: TeamPaths) -> int:
    """Highest seq known to the store (board.seq hint, tail scan, archives)."""
    return int(store.BoardStore(team).max_seq())


#: Fields ``system_record`` owns outright: who wrote it, who it is for, what it
#: says, and what the appender assigns. ``extra`` may not name one of these.
#: The rest of the schema (``reply_to``, ``refs``, ``urgent``, ``ttl_ms`` and
#: the like) is detail a caller legitimately sets, so it stays open: a ``typed``
#: outcome, for one, replies to the record it reports on.
RESERVED_RECORD_FIELDS = frozenset({
    "v", "seq", "ts", "from", "from_label", "from_kind", "from_pane", "from_terminal", "from_gen",
    "origin", "to", "kind", "text", "event", "team",
})


def system_record(team_name: str, event: str, text: str, to: Sequence[str], socket: str, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """A plan 6.1 ``system`` record without ``seq``/``ts`` (the appender assigns them)."""
    rec: Dict[str, Any] = {
        "v": 1, "seq": None, "ts": None, "from": "system", "from_label": None, "from_kind": None,
        "from_pane": None, "from_terminal": None, "from_gen": None,
        "origin": {"via": "system", "verified": True, "pid": os.getpid(), "ppid": os.getppid(), "workspace_id": None, "tab_id": None, "socket": socket},
        "to": list(to) or ["all"], "to_role": None, "kind": "system", "text": text, "refs": [], "reply_to": None,
        "retracts": None, "supersedes": None, "urgent": False, "ttl_ms": None, "truncated": False, "event": event, "relayed_for": None,
    }
    for key, value in (extra or {}).items():
        # ``extra`` carries a record's own detail, never its structure. A key
        # like ``from`` or ``to`` used to overwrite the field of that name:
        # here it turned a system record into one claiming a filesystem path
        # as its author, which the store then refused. A silent collision on
        # ``text`` would not have been refused at all.
        if key in RESERVED_RECORD_FIELDS:
            raise HerdrTeamError("record_invalid", "{!r} is a record field, not extra detail".format(key), EXIT_REFUSED,
                                 {"field": key, "event": event})
        rec[key] = value
    rec["team"] = team_name
    return rec


def say_source_problem(rec: Any, member: str, console_terminal: Any) -> Optional[str]:
    """Why the daemon must not type ``rec`` for a ``say`` job, or None when it is the console's own ``direct`` record.

    The job file carries only a seq; the text comes from the board record,
    and the record must be a verified console author's ``direct`` line to
    exactly this member (plan: agents must never gain this power).
    """
    if not isinstance(rec, dict):
        return "no board record at that seq"
    if rec.get("kind") != "direct":
        return "record #{} is a {} record, not direct".format(rec.get("seq"), rec.get("kind"))
    if rec.get("from") != "human":
        return "record is from {!r}, not the human".format(rec.get("from"))
    if list(rec.get("to") or []) != [member]:
        return "record is addressed to {}, not {}".format(rec.get("to"), member)
    origin = rec.get("origin") if isinstance(rec.get("origin"), dict) else {}
    if origin.get("verified") is not True or origin.get("via") not in SAY_VIAS:
        return "record origin is {} {}".format(origin.get("via"), "verified" if origin.get("verified") else "unverified")
    # ``console_terminal`` is every live console terminal, not one: a session may
    # have a console open per team, and any of them may have typed this line.
    # A single string is still accepted so the signature stays usable directly.
    known = {console_terminal} if isinstance(console_terminal, str) else set(console_terminal or ())
    if not known or rec.get("from_terminal") not in known:
        return "record terminal {!r} is not a live console's {}".format(rec.get("from_terminal"), sorted(known) or "(none open)")
    if not isinstance(rec.get("text"), str) or not rec["text"].strip():
        return "record has no text"
    return None


def append_board_record(team: TeamPaths, record: Dict[str, Any]) -> int:
    """Append one record through ``store.BoardStore`` (plan 6.2 sequence under ``team.lock``)."""
    record = dict(record)
    record.pop("team", None)
    return int(store.BoardStore(team).append(record))


def read_cursor_state(team: TeamPaths, reader: str) -> Tuple[int, Set[int]]:
    """``(cursor seq, seqs above it read individually by a filtered board --new)``."""
    try:
        obj = store.Cursors(team).get(reader)
    except HerdrTeamError:
        return 0, set()
    try:
        seq = max(0, int(obj.get("seq") or 0))
    except (TypeError, ValueError, AttributeError):
        seq = 0
    seen = {int(s) for s in (obj.get("seen") or []) if isinstance(s, int) and not isinstance(s, bool)}
    return seq, seen


def read_cursor_seq(team: TeamPaths, reader: str) -> int:
    return read_cursor_state(team, reader)[0]


_TOAST_SECTION_RE = re.compile(r"^\s*\[ui\.toast\]\s*$")
_TOML_SECTION_RE = re.compile(r"^\s*\[")
_TOAST_DELIVERY_RE = re.compile(r"^\s*delivery\s*=\s*[\"']([A-Za-z_]+)[\"']")


def read_toast_delivery(config_dir: Any) -> str:
    """``[ui.toast] delivery`` from ``<config_dir>/config.toml`` (compiled default ``off``; plan 7.2)."""
    try:
        text = (Path(config_dir) / "config.toml").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "off"
    in_section = False
    for line in text.splitlines():
        if _TOAST_SECTION_RE.match(line):
            in_section = True
            continue
        if _TOML_SECTION_RE.match(line):
            in_section = False
            continue
        if in_section:
            match = _TOAST_DELIVERY_RE.match(line)
            if match:
                return match.group(1)
    return "off"


def read_mute(team: TeamPaths) -> Dict[str, Optional[float]]:
    """``{"*"|name: until_epoch_s | None}``; a key present with null means muted indefinitely."""
    obj = store.read_json(team.mute_json, default=None)
    out: Dict[str, Optional[float]] = {}
    if not isinstance(obj, dict):
        return out
    for key, value in obj.items():
        if not isinstance(key, str):
            continue
        if value is None:
            out[key] = None
        elif isinstance(value, str):
            parsed = _parse_iso(value)
            if parsed is not None:
                out[key] = parsed
    return out


def muted_until(mute: Dict[str, Optional[float]], name: str, now_s: float) -> Optional[float]:
    """Epoch seconds until which ``name`` is muted, ``float('inf')`` for indefinitely, None when not muted."""
    best: Optional[float] = None
    for key in ("*", name):
        if key not in mute:
            continue
        until = mute[key]
        value = float("inf") if until is None else until
        if value > now_s and (best is None or value > best):
            best = value
    return best


def headline_for(text: str, columns: int = 24) -> str:
    return sanitize.headline(text, columns)


_KIND_GLYPH = {"request": "→", "done": "✓", "blocked": "!", "question": "?"}


TASK_MAX_AGE_S = 1800.0


def read_task_file(team_paths: TeamPaths, member_name: str) -> Optional[Dict[str, Any]]:
    """The member's ``tasks/<name>.json`` written by ``herdr-synapse task`` (plan 5.3), or None.

    RS-01/RS-04 regression: the CLI stores the task in the team dir, not on
    the roster member, so the heartbeat must read this file to stamp
    ``team_task``. Unsafe names and unreadable files yield None.
    """
    if not isinstance(member_name, str) or not _FILE_STEM_RE.match(member_name):
        return None
    try:
        doc = store.read_json(team_paths.root / "tasks" / (member_name + ".json"))
    except HerdrTeamError:
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("text"), str):
        return None
    return doc


def task_headline(member: Dict[str, Any], last_post: Optional[Dict[str, Any]], now_s: float, task: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """``team_task`` value: the member's ``task`` if younger than 30 min, else its last post headline.

    ``task`` is the ``tasks/<name>.json`` document (``read_task_file``);
    a ``task`` key on the member dict is honoured as a fallback.
    """
    if task is None:
        task = member.get("task")
    if isinstance(task, dict) and isinstance(task.get("text"), str):
        set_at = _parse_iso(task.get("set_at")) if isinstance(task.get("set_at"), str) else None
        if set_at is None or now_s - set_at < TASK_MAX_AGE_S:
            return headline_for(task["text"], 24) or None
    if last_post is not None:
        glyph = _KIND_GLYPH.get(str(last_post.get("kind") or ""), "")
        text = headline_for(str(last_post.get("text") or ""), 24 - (2 if glyph else 0))
        if text:
            return (glyph + " " + text) if glyph else text
    return None


def canvas_came_on(rec: Dict[str, Any]) -> bool:
    """A ``whiteboard_state`` record saying the team's canvas just came on (``features.announce`` records before and after)."""
    change = rec.get("whiteboard")
    if not isinstance(change, dict):
        return False
    before, after = change.get("before"), change.get("after")
    return isinstance(after, dict) and bool(after.get("on")) and not (isinstance(before, dict) and bool(before.get("on")))


def nudge_text_for(name: str, seqs: Sequence[int], nonce: int,
                   spans: Optional[Sequence[Sequence[int]]] = None) -> str:
    return nudge.nudge_text(name, list(seqs), nonce, spans=spans)


def interrupt_text_for(name: str, seqs: Sequence[int], nonce: int, sender: str) -> str:
    return nudge.interrupt_text(name, list(seqs), nonce, sender)


def interrupt_sender(pending: "Pending") -> str:
    """Who the interrupt line names: the human when the operator joined it, else the first interrupting agent."""
    if "human" in pending.interrupt_authors:
        return "human"
    agents = sorted(pending.interrupt_authors)
    return agents[0] if agents else "human"


def briefing_lines_for(name: str, role: str, team: str, charter_headline: Optional[str], teammates: List[Tuple[str, str]], brief: Optional[str], cli_path: str,
                       canvas: bool = False) -> List[str]:
    return list(nudge.briefing_lines(name, role, team, charter_headline, teammates, brief, cli_path, canvas=canvas))


def new_nonce() -> int:
    return int(nudge.new_nonce())


def probe_text_for(nonce: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9]", "", str(nonce))[:32] or "0"
    return nudge.probe_text(safe)


# -- gate wrappers ------------------------------------------------------------


def gate_is_weak_idle(explain: Optional[Dict[str, Any]]) -> bool:
    return bool(gate.is_weak_idle(explain))


def gate_dialog_line(detection_text: Optional[str], kind: str) -> Optional[str]:
    return gate.dialog_line(detection_text, kind)


def gate_prompt_line_empty(detection_text: Optional[str], kind: str) -> bool:
    return bool(gate.prompt_line_empty(detection_text, kind))


def gate_evaluate(snapshot: Any, pending: Any, now_ms: float, global_last_nudge_ms: Optional[float], pair_exchanges: int, config: Any = None) -> Any:
    """Plan 8.2 gates through ``gate.evaluate``; ``config`` is a ``gate.GateConfig`` or an override mapping."""
    return gate.evaluate(snapshot, pending, now_ms, global_last_nudge_ms, pair_exchanges, config=config)


def gate_config_from_roster(doc: Optional[Dict[str, Any]]) -> Tuple[gate.GateConfig, Optional[Dict[str, Any]], Optional[str]]:
    """``(config, overrides, error)`` from ``team.json`` ``config.gate`` (docs/cli.md section 10).

    A non-numeric ``*_ms`` / ``pair_budget`` value or a ``nudge_focused`` that
    is not a string yields ``DEFAULT_CONFIG`` plus the error text, so one bad
    roster field can never change every gate. An *unknown* key is skipped and
    reported by ``gate_config_from_roster_detailed``; it used to reject the
    whole mapping, which is how a typo switched every override off at once.
    """
    config, applied, error, _skipped = gate_config_from_roster_detailed(doc)
    return config, applied, error


def gate_config_from_roster_detailed(doc: Optional[Dict[str, Any]]) -> Tuple[gate.GateConfig, Optional[Dict[str, Any]], Optional[str], List[str]]:
    """``gate_config_from_roster`` plus the unknown keys that were skipped."""
    config = doc.get("config") if isinstance(doc, dict) and isinstance(doc.get("config"), dict) else None
    overrides = config.get("gate") if config is not None else None
    if overrides is None:
        return gate.DEFAULT_CONFIG, None, None, []
    if not isinstance(overrides, dict):
        return gate.DEFAULT_CONFIG, None, "config.gate is not an object", []
    try:
        built, skipped = gate.GateConfig.from_mapping_lenient(overrides)
    except ValueError as err:
        return gate.DEFAULT_CONFIG, None, str(err), []
    for key, value in overrides.items():
        if key in skipped:
            continue
        if key == "nudge_focused":
            if not isinstance(value, str):
                return gate.DEFAULT_CONFIG, None, "nudge_focused must be a string", []
            if value not in gate.NUDGE_FOCUSED_VALUES:
                # Gate 10 compares against the exact word: "Never" or "no" would silently drop the focus hold.
                return gate.DEFAULT_CONFIG, None, "nudge_focused must be one of {}".format("|".join(gate.NUDGE_FOCUSED_VALUES)), []
        elif key == "interrupt_kinds":
            if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
                return gate.DEFAULT_CONFIG, None, "interrupt_kinds must be a list of kind names", []
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            return gate.DEFAULT_CONFIG, None, "{} must be a non-negative number".format(key), []
    return built, {k: v for k, v in overrides.items() if k not in skipped}, None, skipped


# --------------------------------------------------------------------------
# daemon state


@dataclass
class Pending:
    """Undelivered work for one member: a nudge for board seqs or a briefing."""

    seqs: List[int] = field(default_factory=list)
    urgent: bool = False
    #: Delivery order across members: 3 interrupt, 2 ask addressed to me,
    #: 1 work/system nudge, 0 awareness. The gate is shared, so the
    #: highest-priority pending goes first.
    priority: int = 0
    authors: Set[str] = field(default_factory=set)
    first_ms: float = 0.0
    kind: str = "nudge"  # nudge | brief | probe | control
    lines: Optional[List[str]] = None
    probe: Optional[Dict[str, Any]] = None
    #: For a ``control`` pending: the action, the keystroke, and who asked.
    control: Optional[Dict[str, Any]] = None
    force: bool = False
    attempts: int = 0
    landed_ms: Optional[float] = None
    landed_seq_max: int = 0
    next_eligible_ms: float = 0.0
    active_ms: float = 0.0
    last_tick_ms: Optional[float] = None
    attempt_id: Optional[str] = None
    gate_seq: Optional[int] = None
    hold: Optional[str] = None
    hold_since_ms: Optional[float] = None
    hold_toasted: bool = False
    #: First time an escalatable hold was seen for this pending. Unlike ``hold_since_ms`` it is
    #: NOT reset by the idle-stability holds that interleave with it, so an obstruction that
    #: sits for ten minutes is escalated once. Cleared when a later gate passes or it lands.
    stall_since_ms: Optional[float] = None
    stall_gate: Optional[int] = None
    stall_toasted: bool = False
    transient_failures: int = 0
    renudges: int = 0
    turn_completed_since_landing: bool = False
    #: First ``focused`` hold for this work (gate 10 max-hold clock); reset by any other hold or a landing.
    focus_hold_since_ms: Optional[float] = None
    #: Posts arrived after a landing: one immediate follow-up nudge is allowed (plan 8.2 gate 11).
    follow_up_due: bool = False
    #: The one immediate follow-up of this landing schedule was spent (gate 11); a regular landing resets it.
    follow_up_used: bool = False
    #: How many immediate follow-ups this landing schedule has spent (``FOLLOW_UP_MAX``).
    follow_ups_used: int = 0
    #: The highest seq that has already earned a follow-up, so one batch of new posts
    #: earns one attempt however many records arrive in it.
    follow_up_batch_max: int = 0
    #: Board seqs addressed to the member while this briefing was pending (HP-10, 2026-09-05: they were
    #: dropped and never nudged); they become a nudge when the briefing is acknowledged or given up.
    deferred_seqs: List[int] = field(default_factory=list)
    deferred_authors: Set[str] = field(default_factory=set)
    deferred_urgent: bool = False
    #: The member's cursor as re-read right before the last ``agent.prompt`` (becomes ``last_nudge_cursor_seq``).
    gate_cursor: Optional[int] = None
    #: When the newest seq joined this nudge; the send waits ``burst_window_ms`` after it so a same-second
    #: burst becomes one nudge covering the range (plan 12; M5 ND-03: five posts used to yield "1 new post").
    last_added_ms: Optional[float] = None
    #: Cursor file state at the briefing's landing; an ack is a *later* cursor write at or past ``brief_seq``.
    brief_cursor_updated: Optional[str] = None
    #: A probe that jumped the queue keeps the briefing or nudge it displaced here and puts it back when done.
    resume: Optional["Pending"] = None
    #: A teammate's ``post --interrupt`` is among the seqs: the daemon may type the nudge into a running
    #: turn when the kind allows it and the sender is out of cooldown (``interrupt_state`` says which).
    interrupt: bool = False
    interrupt_authors: Set[str] = field(default_factory=set)
    interrupt_state: Optional[str] = None  # armed | cooldown | kind_not_allowed
    interrupt_sent: bool = False  # the last attempt was typed into a running turn
    deferred_interrupt: bool = False


@dataclass
class MemberRuntime:
    last_nudge_ms: Optional[float] = None
    in_flight: bool = False
    pane_stuck_until_ms: Optional[float] = None
    last_seen_present_ms: Optional[float] = None
    last_headline: Optional[str] = None
    last_post: Optional[Dict[str, Any]] = None
    kind_unverified_toast_ms: Optional[float] = None
    #: Last toast for a gate 3 / gate 11 hold (``kind_mismatch``, ``pair_budget``): one per (member, reason) per hour.
    hold_toast_ms: Dict[str, float] = field(default_factory=dict)
    brief_landed_ms: Optional[float] = None
    brief_seq: Optional[int] = None
    rebriefed: bool = False
    #: Cursor seq at the last landed nudge; gate 11 allows one immediate follow-up once the cursor moved past it.
    last_nudge_cursor_seq: Optional[int] = None
    #: Terminal id of the fingerprint candidate last logged for an unbound member (rehydration step e).
    unbound_candidate: Optional[str] = None
    #: Launch flags the live command line lacks (``models.missing_launch_flags``), and the
    #: terminal that was audited, so the notice is raised once per adoption and not per poll.
    missing_launch_flags: List[str] = field(default_factory=list)
    flags_audited_terminal: Optional[str] = None
    #: Pane id of the member's own empty pane last reported (rehydration step f).
    empty_pane: Optional[str] = None
    #: Detection-read digest and when it last changed (gate 10: unchanged for 3 s after the max-hold).
    detection_hash: Optional[str] = None
    detection_stable_since_ms: Optional[float] = None
    #: Last ``team_task`` value and stamp time (restamp only on change or TTL refresh).
    last_task_value: Optional[str] = None
    last_task_stamp_ms: Optional[float] = None
    #: Last context reading and the severity already announced for it. The
    #: severity is what gives the warning hysteresis: a crossing is news once,
    #: not every fifteen seconds for as long as the member stays full.
    context: Optional[Dict[str, Any]] = None
    context_read_ms: Optional[float] = None
    context_mtime: Optional[float] = None
    context_severity: Optional[str] = None
    context_stamp_value: Optional[str] = None
    context_stamp_ms: Optional[float] = None
    #: An operator-requested ``compact``/``clear`` that has been typed and whose
    #: effect has not been seen yet: ``{action, requested_by, typed_ms, used}``.
    control_pending: Optional[Dict[str, Any]] = None
    #: An open restart: ``{"phase": exiting|starting|started, "since_ms", "argv", "kind", "pane_id", ...}``.
    #: While set, a pane with no agent is a member on its way back, not one gone missing.
    restart: Optional[Dict[str, Any]] = None
    #: A clear whose fresh session is first reported after its bootstrap work.
    #: Codex does not mint/report ``/new`` until the first prompt; OpenCode's
    #: fresh-process clear can likewise report after its variant/briefing.
    #: The later session report must not brief twice.
    clear_bootstrap: bool = False
    #: A swap operation's last phase and when that phase started (stuck-swap escalation).
    swap_phase: Optional[str] = None
    swap_phase_since_ms: Optional[float] = None
    swap_stall_toasted: bool = False
    #: Harness session the last context reading belonged to. A reading from a
    #: different session is a different history, so it is a new baseline rather
    #: than a fall in the old one.
    context_session: Optional[Any] = None
    #: ``(pane_id, label)`` last written by ``_apply_label``. A reconcile that
    #: converges over several ticks re-reaches that call with an unchanged
    #: label; comparing here is what keeps the operator's title bar still.
    label_applied: Optional[Tuple[str, str]] = None
    #: ``(pane_id, name, monotonic_seconds)`` of the last ``agent.rename``
    #: re-application. A pane Herdr reports with no name reaches ``_apply_name``
    #: on every tick until the rename lands; without this the daemon renames the
    #: same agent every few seconds, which is visible in the harness itself.
    name_applied: Optional[Tuple[str, str, float]] = None


@dataclass
class Stability:
    state_change_seq: int = -1
    since_ms: Optional[float] = None
    status: Optional[str] = None
    idle_since_ms: Optional[float] = None
    turns: int = 0  # increments on every idle/done -> working transition


@dataclass
class SayState:
    """A human line typed into a member, waiting for the next agent poll to confirm it landed."""

    seq: int
    attempt_id: str
    sent_ms: float
    gate_seq: int
    status_before: str
    force: bool
    text: str
    kind: str
    pane_id: str
    requested_by: Any = None
    prompt_ms: float = 0.0


@dataclass
class TeamState:
    name: str
    paths: TeamPaths
    ledger: Ledger
    roster: Dict[str, Any] = field(default_factory=dict)
    #: Roster revision whose generated creation documents were checked. A busy
    #: team lock leaves this unset so the next scan retries the safe migration.
    scaffold_repair_revision: Optional[int] = None
    tailer: Optional[store.BoardTailer] = None  # plan 6.3 contract, state in notifier/state.json
    watermark: int = 0
    pending: Dict[str, Pending] = field(default_factory=dict)
    runtime: Dict[str, MemberRuntime] = field(default_factory=dict)
    #: Last duplicate-name set announced (``_note_duplicate_names``), so a roster
    #: that needs a human is said once per set instead of once per reconcile.
    duplicate_names: Optional[str] = None
    #: Last live rename refused because another member holds the name
    #: (``_refuse_adopted_name``); ``"<old>->"<new>"``, said once per pair.
    rename_refused: Optional[str] = None
    human_queue: List[Dict[str, Any]] = field(default_factory=list)
    retracted: Set[int] = field(default_factory=set)
    #: ``seq -> reply_to`` for every ingested record, so a thread's root can be
    #: found without re-reading the board. Bounded (the oldest half is dropped).
    reply_to: Dict[int, int] = field(default_factory=dict)
    #: ``{asker: {reply seqs}}`` from ``peer_asks.replies_closing_asks``, cached
    #: until a board record is ingested: priority mail for the gate.
    ask_replies: Optional[Dict[str, Set[int]]] = None
    open_intents: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    #: Asks still waiting on the operator, by seq; seeded from the board once,
    #: then kept current by ``_track_ask`` as records are ingested.
    open_asks: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    #: ``seq -> expiry epoch`` of a signed disposition mirrored to the operator;
    #: filled on ingest, drained once by ``_expire_dispositions`` (W-122).
    disposition_expiry: Dict[int, float] = field(default_factory=dict)
    #: Superuser designation for ask reroute: pane/session verified against server.
    superuser_pane: Optional[str] = None
    superuser_session: Optional[str] = None
    #: ``(mtime, seqs)`` of ``dismissed-asks.json`` at the last read.
    dismissed_cache: Optional[Tuple[Optional[float], List[int]]] = None
    #: Messages delivered here across a link and not yet read by this team's
    #: manager, by seq; ``_track_link`` fills it, ``poll_link_receipts`` drains it.
    link_inbox: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    link_receipt_ms: Optional[float] = None
    #: Last seen ``artifacts/`` fingerprint, or None before the first scan (which only seeds it).
    artifacts_seen: Optional[Dict[str, Tuple[int, int, int]]] = None
    #: When that scan last ran; the walk is throttled to ``ARTIFACTS_POLL_S``.
    artifacts_scanned_ms: Optional[float] = None
    #: The state the board was last told about; the diff baseline, so deferring is lossless.
    artifacts_announced: Optional[Dict[str, Tuple[int, int, int]]] = None
    #: When the currently pending change was first seen.
    artifacts_pending_since_ms: Optional[float] = None
    #: When a record was last posted for this team.
    artifacts_posted_ms: Optional[float] = None
    #: Member file -> digest of the edit already announced, so one edit is
    #: reported once however many times the mirror is re-rendered.
    adopt_announced: Dict[str, str] = field(default_factory=dict)
    #: When the unread sweep last created a pending for each member.
    swept_ms: Dict[str, float] = field(default_factory=dict)
    #: Unread seqs whose automatic delivery expired or was abandoned, by
    #: member. They remain readable; only automatic retry is terminal.
    delivery_terminal: Dict[str, Set[int]] = field(default_factory=dict)
    #: When the sweep last ran for this team.
    sweep_scanned_ms: Optional[float] = None
    #: Board watermark last written to ``board.md``, and when.
    snapshot_seq: Optional[int] = None
    snapshot_ms: Optional[float] = None
    #: Canvas version last written to ``canvas.md``/``canvas.json``, and when.
    canvas_snapshot_version: Optional[int] = None
    canvas_snapshot_ms: Optional[float] = None
    #: Foreign generated files already reported to the operator, so a checkout that
    #: permanently holds somebody else's ``README.md`` posts about it once.
    foreign_announced: Set[str] = field(default_factory=set)
    #: The last reason the canvas mirror was not written, so a permanent one is said once and not every tick.
    canvas_mirror_announced: Optional[str] = None
    #: The ``reason`` the last skipped canvas snapshot logged (``snapshot_canvas``).
    #: The snapshot is retried every ``CANVAS_SNAPSHOT_MIN_INTERVAL_S`` and the
    #: reason is steady while nothing is drawn on, so an unguarded line is 4
    #: teams x 6/min = ~34,000 lines a day of one sentence (live 2026-12-05).
    canvas_skip_logged: Optional[str] = None
    #: The ``board.md`` refusal last announced (a file without the marker at the view's name), so it is said once.
    board_view_announced: Optional[str] = None
    #: Member documents for names this team does not use, already reported once each.
    foreign_members_announced: Set[str] = field(default_factory=set)
    #: Paths whose skip was already logged, so a folder that permanently holds a
    #: file the mirror will not touch says so once instead of twice a second.
    foreign_logged: Set[str] = field(default_factory=set)
    #: ``say`` lines typed and awaiting confirmation, by member name (``confirm_says``).
    say_inflight: Dict[str, SayState] = field(default_factory=dict)
    #: Monotonic ms of the last interrupt typed per ``(sender, target)``: the ``interrupt_cooldown_ms`` clock.
    interrupts_sent: Dict[Tuple[str, str], float] = field(default_factory=dict)
    #: Plan 8.2 tunables from ``team.json`` ``config.gate`` (``gate.DEFAULT_CONFIG`` without overrides).
    gate_config: gate.GateConfig = gate.DEFAULT_CONFIG
    #: The raw ``config.gate`` value the current ``gate_config`` was built from (change detection).
    gate_overrides: Any = None
    gate_loaded: bool = False
    #: ``schedules.Runner`` for this team's timetable, created at the first ``run_schedules``.
    schedules: Any = None

    def members(self) -> List[Dict[str, Any]]:
        return [m for m in self.roster.get("members", []) if isinstance(m, dict)]

    def member(self, name: str) -> Optional[Dict[str, Any]]:
        for m in self.members():
            if m.get("name") == name:
                return m
        return None

    def manager_names(self) -> List[str]:
        """Every member designated to coordinate this team, in roster order."""
        return [str(m.get("name")) for m in self.members()
                if m.get("manager") and m.get("kind") != "human" and m.get("status") != "left" and isinstance(m.get("name"), str)]

    def manager_name(self) -> Optional[str]:
        """The primary manager, when there is one: the name a one-target nudge wakes."""
        holders = self.manager_names()
        return holders[0] if holders else None

    def member_by_terminal(self, terminal_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not terminal_id:
            return None
        for m in self.members():
            if m.get("terminal_id") == terminal_id:
                return m
        return None

    def member_by_retired_name(self, name: str) -> Optional[Dict[str, Any]]:
        """The member that carried ``name`` before an adopted rename (plan 5.5: old names resolve for 10 min)."""
        now = time.time()
        for m in self.members():
            for old in m.get("previous_names") or []:
                if isinstance(old, dict) and old.get("name") == name:
                    retired = _parse_iso(old.get("retired_at")) if isinstance(old.get("retired_at"), str) else None
                    if retired is None or now - retired <= 600.0:
                        return m
        return None

    def rt(self, name: str) -> MemberRuntime:
        return self.runtime.setdefault(name, MemberRuntime())

    @property
    def pane_labels(self) -> bool:
        """May this team's panes carry a Synapse label? ``config.pane_labels``, on unless false."""
        config = self.roster.get("config")
        if isinstance(config, dict) and config.get("pane_labels") is False:
            return False
        return True

    @property
    def agent_names(self) -> bool:
        """May the reconcile rewrite an agent's own name? ``config.agent_names``, off unless true.

        Off is the default and the safe answer: the agent's name is the
        operator's, and the reconcile only adopts it. See ``Team.agent_names``.
        """
        config = self.roster.get("config")
        return bool(isinstance(config, dict) and config.get("agent_names") is True)


@dataclass
class Notification:
    team: str
    seqs: List[int]
    title: str
    body: str
    sound: str
    created_ms: float
    next_ms: float
    reason: Optional[str] = None
    kind: str = "post"  # post | outcome | roster


class Daemon:
    """Event loop: subscribe, poll ``agent.list``, tail boards, run the gate, deliver."""

    def __init__(self, layout: Layout, env: Dict[str, str], api: Any, dry_nudge: bool = False, allow_version: bool = False, clock: Optional[Callable[[], float]] = None, sleep: Optional[Callable[[float], None]] = None) -> None:
        self.layout = layout
        self.env = scrub_env(env)
        self.api = api
        self.dry_nudge = bool(dry_nudge) or self.env.get("HERDR_TEAM_DRY_NUDGE") == "1"
        self.allow_version = allow_version
        self.clock = clock or time.monotonic
        self.sleep = sleep or time.sleep
        #: Schedules fire on the calendar, so they need the wall clock; ``clock`` stays monotonic (tests swap both).
        self.wall_clock: Callable[[], float] = time.time
        self.session = layout.session
        self.lock: Optional[store.FileLock] = None
        self.detached = False
        self.stop_requested = False
        self.stop_reason: Optional[str] = None
        self.exit_code = EXIT_OK
        self.backoff = RECONNECT_BACKOFF_S
        self.give_up_s = RECONNECT_GIVE_UP_S
        self.registry_poll_s = REGISTRY_POLL_S
        self.version_watch_s = VERSION_WATCH_S
        self.tick_s = TAIL_TICK_S
        self.manager_nudge_interval_ticks = MANAGER_NUDGE_INTERVAL_TICKS
        self.operator_unblock_interval_s = OPERATOR_UNBLOCK_INTERVAL_S
        self._operator_unblock_last: Dict[str, float] = {}
        self.ticks_since_manager_nudge = 0
        self.manager_assign_interval_ticks = MANAGER_ASSIGN_INTERVAL_TICKS
        self.ticks_since_manager_assign = 0
        self.leader_pending_interval_ticks = LEADER_PENDING_INTERVAL_TICKS
        self.ticks_since_leader_pending = 0
        #: When the lead-question escalation scan last ran. It reads a large
        #: board window per team, so it runs on its own slow cadence rather
        #: than with every tick (``LEAD_ESCALATE_POLL_S``).
        self.lead_escalate_ms: Optional[float] = None
        #: Team name -> {question seq: daemon-clock milliseconds of the last
        #: toast}. Monotonic, like every other interval in the loop: a wall
        #: clock jump must not replay (or mute) an escalation. Keeps the scan
        #: from re-toasting the same unanswered question on every walk
        #: (``LEAD_ESCALATE_REPEAT_S``); pruned to the questions still open.
        self.lead_escalated: Dict[str, Dict[int, float]] = {}
        self.manager_sweep_interval_ticks = MANAGER_SWEEP_INTERVAL_TICKS
        self.ticks_since_manager_sweep = 0
        self.idle_agent_interval_ticks = IDLE_AGENT_INTERVAL_TICKS
        self.ticks_since_idle_agent = 0
        self.held_work_interval_ticks = HELD_WORK_INTERVAL_TICKS
        self.ticks_since_held_work = 0
        # Tier 4 Parallel Mode verify state
        self.last_verify_ms: Optional[float] = None
        self.verify_interval_ms = 5 * 60 * 1000  # 5 minutes
        #: Per-team ``(fingerprint, wallclock_ms)`` of the last divergence
        #: board post. ``verify`` runs every five minutes, so posting on every
        #: critical tick would bury the board under the same twenty rows. A
        #: post goes out when the set of diverged ids *changes*, and a steady
        #: set is re-posted only after ``VERIFY_NOTICE_REPEAT_MS`` so a team
        #: that stays broken is not silently forgotten either.
        self.verify_notice_state: Dict[str, Tuple[str, int]] = {}
        #: Per-team fingerprint of the queue the last manager nudge reported, so a steady
        #: queue does not append a board record every minute.
        self.manager_nudge_state: Dict[str, Dict[str, Any]] = {}
        #: Last direct-nudge send per ``team|target|event`` (wall seconds), so the direct voice
        #: repeats at most once per ``MANAGER_NUDGE_REWAKE_S`` for the same owner and event.
        self.direct_nudge_state: Dict[str, float] = {}
        #: Off-book tracking: ``team|member`` -> accumulated active ms (a turn
        #: boundary pauses it, a long idle gap resets it), the last tick, the
        #: last busy tick, and the last time it was nudged.
        self.offbook_active_ms: Dict[str, float] = {}
        self.offbook_last_ms: Dict[str, float] = {}
        self.offbook_last_busy_ms: Dict[str, float] = {}
        self.offbook_nudged: Dict[str, float] = {}
        #: Peer-ask nudges: ``team|seq|member|target|escalate`` -> (count, last ms).
        self.peer_ask_nudges: Dict[str, Tuple[int, float]] = {}
        #: manager_formalize_nudge per team: {"next_at": wall s, "last_seq": int,
        #: "no_seat_reported": bool}. Wall-clock, never a tick count.
        self.formalize_state: Dict[str, Dict[str, Any]] = {}
        #: ``item|reviewer|kind`` -> (count, last_ms): the reviewer reminder ladder.
        self.review_nudges: Dict[str, Tuple[int, float]] = {}
        #: De-stall sweep pacing and per-digest escalation state.
        self.de_stall_last_ms: Dict[str, float] = {}
        self.de_stall_seen: Dict[str, int] = {}
        self.de_stall_escalated: Dict[str, float] = {}
        #: Track when each agent became idle: {team_name: {agent_name: timestamp_ms}}
        #: Used to enforce IDLE_NUDGE_AFTER_S before nudging truly idle agents.
        self.idle_since: Dict[str, Dict[str, float]] = {}
        self.server_version: Optional[str] = None
        self.server_protocol: Optional[int] = None
        #: ``None`` until the live server has answered the zero-write probe.
        self.atomic_idle_prompt: Optional[bool] = None
        self.socket_inode: Optional[int] = socket_inode(layout.socket)
        self.started_at = now_iso()
        self.start_time = process_start_time(os.getpid()) or ""
        self.manifest_version = read_manifest_version()
        self.code_digest = read_code_digest()
        #: Naming sends in a sliding window. Observation only: it decides whether to write a
        #: burst capture after a send has gone out, never whether to send.
        self.burst_counter = attribution.BurstCounter()
        self.manifest_seen: Optional[str] = None
        self.teams: Dict[str, TeamState] = {}
        self.agents: Dict[str, Dict[str, Any]] = {}
        self.agents_by_pane: Dict[str, Dict[str, Any]] = {}
        #: ``{target: daemon-clock ms}`` of the last ``agent.get`` that answered "no such
        #: agent", for the callers that asked with ``cached=True`` (the queue's member
        #: selection). Invalidated by content, not by age alone: ``poll_agents`` drops an
        #: entry the moment a listing shows that target again, so this never outlives a
        #: reappearance. PANE-RENAME-20261209-02.
        self.agent_misses: Dict[str, float] = {}
        #: ``pane.list`` rows by terminal id, fetched lazily once per reconcile (rehydration step b).
        self.panes_by_terminal: Dict[str, Dict[str, Any]] = {}
        self._panes_fetched_ms: Optional[float] = None
        self.reconnect_requested = False
        self.last_agent_list_ms: Optional[float] = None
        self.stability: Dict[str, Stability] = {}
        self.global_last_nudge_ms: Optional[float] = None
        self.link_outbox_ms: Optional[float] = None
        self.disputes_ms: Optional[float] = None
        self.pair_exchanges: Dict[Tuple[str, str], List[float]] = {}
        self.notifications: List[Notification] = []
        self.toasts_disabled = False
        #: When ``notification.show`` answered ``disabled``: the latch time and the ``[ui.toast] delivery``
        #: read then. HP-14 (2026-09-05): the latch was permanent, so ``herdr server reload-config`` that
        #: turned toasts back on was never noticed; now a changed delivery or 60 s lifts it for one probe.
        self.toasts_disabled_ms: Optional[float] = None
        self.toasts_disabled_delivery: Optional[str] = None
        self.next_toast_ms = 0.0
        #: When the asks phase may next look; also the popup back-off.
        self.ask_next_ms: Optional[float] = None
        #: Phone reach (``herdr_team.remote``): idle and I/O-free until ``remote.json`` exists.
        self.remote = _remote.RemoteRelay(layout, log=self.log)
        #: Watch (0.21): when the ``team_doing`` refresh last ran, the tokens this daemon set
        #: (``{terminal_id: (pane_id, value, stamped_ms)}``), and when the read caches were last swept.
        self.watch_ms: Optional[float] = None
        self.watch_stamps: Dict[str, Tuple[str, Optional[str], float]] = {}
        self.watch_prune_ms: Optional[float] = None
        self.canvas_notice_ms: Optional[float] = None
        self.who_dirty = True
        self.last_who_ms: Optional[float] = None
        self.last_heartbeat_ms: Optional[float] = None
        self.last_ping_at: Optional[str] = None
        self.connected_ms: Optional[float] = None
        # When the last full pass (``tick``) ran: it runs at the tick's pace, not once per pane event.
        self.last_pass_ms: Optional[float] = None
        self.reconcile_due = True
        self.console_check_due = False  # a pane.closed event: is the console's terminal still listed?
        self.console_reconcile_at_ms: Optional[float] = None  # deferred RT-05 pass after a connect
        self.console_reconcile_attempts = 0
        self.last_reconcile_ms: Optional[float] = None
        self.last_registry_ms: Optional[float] = None
        self.last_version_ms: Optional[float] = None
        self.last_jobs_ms: Optional[float] = None
        self.last_teams_scan_ms: Optional[float] = None
        self.ping_failures = 0
        self.counters: Dict[str, int] = {"events": 0, "polls": 0, "reconnects": 0, "nudges": 0, "toasts": 0, "wrong_target": 0, "jobs": 0, "unverified_skipped": 0, "phase_errors": 0, "says": 0}
        self.iterations = 0
        self.max_iterations: Optional[int] = None
        # The briefing tells members to RUN this path. It must name the launcher
        # this platform can execute (paths.cli_launcher_path): on Windows the
        # extensionless bin/herdr-synapse is a POSIX sh script, and naming it
        # made every injected briefing a dead end (board #438).
        self.cli_path = os.fspath(cli_launcher_path())
        self._signals_installed = False
        self._previous_signals: Dict[int, Any] = {}
        #: An ``agent.prompt`` whose wait returns faster than this was already inside a turn (plan 8.3).
        self.landed_fast_ms = LANDED_FAST_MS
        #: Tests may append a callable here to capture log lines.
        self.log_sinks: List[Callable[[str], None]] = []
        #: Set False to keep log lines out of stderr (tests with a sink).
        self.log_stderr = True
        # Prompt queue (bead .16): the daemon is the session's sole deliverer, so
        # the queue is drained here and nowhere else. The queue stamps wall-clock
        # dates that outlive the process (leases, TTL, aging), so its clock is
        # ``queue_now`` - not the monotonic ``self.clock``. It is read through a
        # lambda so a test can swap ``d.queue_now`` and move every queue
        # component with one assignment.
        self.queue_now: Callable[[], float] = time.time
        self.queue_delivery = _queue_delivery.QueueDelivery(self, now=lambda: self.queue_now())
        self.queue_ack = _queue_ack.QueueAck(self, now=lambda: self.queue_now())
        self.queue_aging = _queue_aging.QueueAging(now=lambda: self.queue_now())
        self.queue_archive = _queue_archive.QueueArchive(now=lambda: self.queue_now())
        self.queue_webhook = _queue_webhook.QueueWebhook(now=lambda: self.queue_now())
        #: Per team, the queue log line the webhook last consumed (``notify_transitions``'s cursor).
        self.queue_webhook_seq: Dict[str, int] = {}

    # -- logging ---------------------------------------------------------------

    def log(self, message: str) -> None:
        for sink in self.log_sinks:
            try:
                sink(message)
            except Exception:  # noqa: BLE001 - a test sink must not break the loop
                pass
        if not self.log_stderr:
            return
        try:
            sys.stderr.write("{} [{}] {}\n".format(now_iso(), os.getpid(), message))
            sys.stderr.flush()
        except (OSError, ValueError):
            pass

    def now_ms(self) -> float:
        return _now_ms(self.clock)

    # -- daemon.json -------------------------------------------------------------

    def info(self) -> DaemonInfo:
        return DaemonInfo(
            pid=os.getpid(),
            start_time=self.start_time,
            beat_at=now_iso(),
            socket=os.fspath(self.layout.socket),
            socket_inode=self.socket_inode,
            version=VERSION,
            herdr_version=self.server_version,
            protocol=self.server_protocol,
            manifest_version=self.manifest_version,
            code_digest=self.code_digest,
            last_ping_at=self.last_ping_at,
            started_at=self.started_at,
            identity_env_unset=_identity_env_unset() and not any(name in self.env for name in IDENTITY_ENV_VARS),
            capabilities=dict(capabilities.capability_map(self.atomic_idle_prompt), autonomous_staffing_v1=True),
        )

    def write_info(self, started: bool = False) -> DaemonInfo:
        info = self.info()
        write_daemon_info(self.session, info)
        return info

    # -- server connection ---------------------------------------------------------

    def connect_server(self) -> Dict[str, Any]:
        """Ping, record version and protocol, refuse an unsupported major.minor without ``allow_version``."""
        pong = self.api.ping(timeout=5.0)
        version = str(pong.get("version") or "")
        protocol = pong.get("protocol")
        self.server_version = version or None
        self.server_protocol = int(protocol) if isinstance(protocol, int) else None
        self.last_ping_at = now_iso()
        self.ping_failures = 0
        self.reconnect_requested = False
        major_minor = ".".join(version.split(".")[:2])
        if version and major_minor not in SUPPORTED_HERDR_MAJOR_MINORS and not self.allow_version:
            supported = ", ".join("{}.x".format(item) for item in SUPPORTED_HERDR_MAJOR_MINORS)
            raise HerdrTeamError(
                "herdr_version_mismatch",
                "Herdr {} is not supported ({}); pass --allow-version to run anyway".format(version, supported),
                EXIT_REFUSED,
                {"herdr_version": version, "supported": list(SUPPORTED_HERDR_MAJOR_MINORS)},
            )
        self.atomic_idle_prompt = capabilities.probe_atomic_idle_prompt(self.api)
        self.socket_inode = socket_inode(self.layout.socket)
        return pong

    def _install_signals(self) -> None:
        if self._signals_installed or threading.current_thread() is not threading.main_thread():
            return

        def _stop(signum: int, _frame: Any) -> None:
            self.request_stop("signal {}".format(signum))

        previous: Dict[int, Any] = {}
        # ``SIGHUP`` does not exist on Windows; the signals that do exist
        # are still installed so a console CTRL_C stops the daemon cleanly.
        signums = [signal.SIGTERM, signal.SIGINT]
        sighup = getattr(signal, "SIGHUP", None)
        if sighup is not None:
            signums.append(sighup)
        try:
            for signum in signums:
                previous[signum] = signal.signal(signum, _stop)
        except (ValueError, OSError):
            self._restore_signals(previous)
            return
        self._previous_signals = previous
        self._signals_installed = True

    def _restore_signals(self, previous: Optional[Dict[int, Any]] = None) -> None:
        """Put back the handlers ``_install_signals`` replaced.

        The daemon owns its process, so this only matters when ``run`` is
        called in-process (tests): on Linux a forked child inherits Python-level
        handlers, and a leftover ``_stop`` would turn its SIGTERM into a no-op.
        """
        handlers = self._previous_signals if previous is None else previous
        for signum, handler in handlers.items():
            try:
                signal.signal(signum, signal.SIG_DFL if handler is None else handler)
            except (ValueError, OSError, TypeError):
                pass
        self._previous_signals = {}
        self._signals_installed = False

    def request_stop(self, reason: str) -> None:
        self.stop_requested = True
        if self.stop_reason is None:
            self.stop_reason = reason

    def _stop_requested_by_file(self) -> bool:
        """True when a stop request for this daemon is on disk.

        Windows delivers no ``SIGTERM`` to a detached, console-less
        process, so ``daemon stop`` writes ``<session>/daemon.stop`` and
        the daemon polls it (unix keeps using the signal).
        """
        if not _compat.IS_WINDOWS:
            return False
        try:
            text = stop_file(self.session).read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return False
        if not text:
            return False
        try:
            wanted = int(text)
        except ValueError:
            return True
        return wanted == os.getpid()

    def _interruptible_sleep(self, seconds: float) -> None:
        deadline = self.clock() + seconds
        while not self.stop_requested:
            if self._stop_requested_by_file():
                self.request_stop("stop file")
                return
            remaining = deadline - self.clock()
            if remaining <= 0:
                return
            self.sleep(min(0.1, remaining))

    # -- main loop --------------------------------------------------------------------

    def run(self) -> int:
        self._install_signals()
        self.log("run: socket {} inode {} dry_nudge={}".format(self.layout.socket, self.socket_inode, self.dry_nudge))
        try:
            while not self.stop_requested:
                if self._stop_requested_by_file():
                    self.request_stop("stop file")
                    break
                if not self._connect_with_backoff():
                    break
                self._serve_subscription()
                if self.stop_requested:
                    break
                self.counters["reconnects"] += 1
                inode = socket_inode(self.layout.socket)
                if inode is not None and self.socket_inode is not None and inode != self.socket_inode:
                    self.log("subscription ended and the socket inode changed ({} -> {}): server replaced".format(self.socket_inode, inode))
                else:
                    self.log("subscription ended; reconnecting")
        finally:
            try:
                self._shutdown()
            finally:
                self._restore_signals()
        return self.exit_code

    def _connect_with_backoff(self) -> bool:
        """Ping until the server answers; give up after ``give_up_s`` of failures."""
        first_failure: Optional[float] = None
        attempt = 0
        while not self.stop_requested:
            try:
                self.connect_server()
                return True
            except HerdrTeamError as err:
                if err.code == "herdr_version_mismatch":
                    self.log("exiting: {}".format(err))
                    self.exit_code = EXIT_REFUSED
                    self.request_stop("version mismatch")
                    return False
                now = self.clock()
                if first_failure is None:
                    first_failure = now
                if now - first_failure >= self.give_up_s:
                    self.log("server unreachable for {:g}s; exiting and releasing the lock".format(self.give_up_s))
                    self.exit_code = EXIT_UNREACHABLE
                    self.request_stop("server unreachable")
                    return False
                if not self._session_dir_present():
                    self.log("session state dir removed; exiting and releasing the lock")
                    self.exit_code = EXIT_UNREACHABLE
                    self.request_stop("session dir removed")
                    return False
                delay = self.backoff[min(attempt, len(self.backoff) - 1)]
                attempt += 1
                self.log("ping failed ({}); retrying in {:g}s".format(err.code, delay))
                self.write_info()
                self._interruptible_sleep(delay)
        return False

    def _session_dir_present(self) -> bool:
        """False once ``<session>/`` was removed under us (teardown, gc, a test's temp dir).

        ``write_info`` would otherwise recreate the directory just to drop a
        ``daemon.json`` nobody reads; the right move is to stop.
        """
        try:
            return os.path.isdir(self.session.root)
        except OSError:
            return False

    def _serve_subscription(self) -> None:
        """One subscription lifetime: cold start, then events and ticks until EOF or stop."""
        try:
            stream = self.api.subscribe(list(SUBSCRIPTIONS), tick_timeout=self.tick_s, connect_timeout=5.0)
        except HerdrTeamError as err:
            self.log("subscribe failed: {}".format(err))
            self._interruptible_sleep(self.backoff[0])
            return
        try:
            self.on_connected()
            while not self.stop_requested:
                if self._stop_requested_by_file():
                    self.request_stop("stop file")
                    return
                try:
                    event = next(stream)
                except StopIteration:
                    return
                except HerdrTeamError as err:
                    self.log("subscription error: {}".format(err))
                    return
                if event is not None:
                    self._phase("event", lambda: self.handle_event(event))
                # The pass below is expensive - every team's board tail, every pending member's cursor, re-read from
                # disk - and a pane's updates arrive many times a second (each line an agent draws is one event).
                # Run at the pace of the busiest pane, the daemon lives inside it and costs most of a core. It runs
                # at the tick's own pace instead; the event itself is still handled at once, above.
                if self.last_pass_ms is None or self.now_ms() - self.last_pass_ms >= self.tick_s * 1000.0:
                    self.last_pass_ms = self.now_ms()
                    self.tick()
                self.iterations += 1
                if self.max_iterations is not None and self.iterations >= self.max_iterations:
                    self.request_stop("max iterations")
                if self.reconnect_requested:
                    # Plan 8.1: three failed pings end the subscription; ``run`` reconnects with backoff.
                    self.log("{} failed API calls in a row; closing the subscription to reconnect".format(self.ping_failures))
                    return
        finally:
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass

    def on_connected(self) -> None:
        """Every (re)connect is a cold start: drop caches, reconcile, restart the grace window."""
        now = self.now_ms()
        self.agents = {}
        self.agents_by_pane = {}
        self.agent_misses = {}
        self.panes_by_terminal = {}
        self._panes_fetched_ms = None
        self.stability = {}
        self.reconnect_requested = False
        self.last_agent_list_ms = None
        self.connected_ms = now
        self.last_pass_ms = None  # a fresh subscription ticks at once, then at the tick's own pace
        self.console_reconcile_at_ms = self.now_ms() + CONSOLE_RECONCILE_DELAY_S * 1000.0
        self.console_reconcile_attempts = 0
        self.reconcile_due = True
        self.last_reconcile_ms = None
        self.socket_inode = socket_inode(self.layout.socket)
        # The same boundary as ``tick`` (plan 10, F-07): a ``board_locked`` from a rebind while an
        # ``add``/``rename`` holds ``team.lock``, or one bad roster file, must not unwind ``run`` at
        # connect time. A failed reconcile is retried by the 10 s reconcile poll of the grace window.
        self._phase("scan_teams", lambda: self.scan_teams(force=True))
        self._phase("poll_agents", lambda: self.poll_agents(force=True))
        self._phase("reconcile", self.reconcile)
        self.write_info()
        self.who_dirty = True

    def _shutdown(self) -> None:
        self.log("stopping: {}".format(self.stop_reason or "unknown"))
        if self._session_dir_present():
            try:
                self.write_info()
            except Exception as err:  # noqa: BLE001
                self.log("final daemon.json write failed: {}".format(err))
        else:
            self.log("session state dir removed; skipping the final daemon.json")
        if self.lock is not None:
            try:
                self.lock.release()
            except OSError:
                pass
            self.lock = None

    # -- events ---------------------------------------------------------------------

    def handle_event(self, envelope: Dict[str, Any]) -> None:
        """Global events only wake the evaluator; every decision re-reads the API."""
        self.counters["events"] += 1
        kind = str(envelope.get("event") or "")
        data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
        if kind in ("pane_agent_detected", "pane_closed", "pane_exited", "pane_moved"):
            self.reconcile_due = True
            self.last_agent_list_ms = None  # poll on the next tick
            if kind in ("pane_closed", "pane_exited"):
                self.console_check_due = True  # the event has no terminal id; the tick asks pane.list (cmd_ui.mark_console_closed_if_pane_gone)
                pane_id = data.get("pane_id")
                if isinstance(pane_id, str):
                    self._mark_pane_gone(pane_id, kind)
        elif kind == "pane_focused":
            now = self.now_ms()
            for note in self.notifications:
                if note.reason == "no_foreground_client":
                    note.next_ms = now
        elif kind == "pane_updated":
            pane = data.get("pane") if isinstance(data.get("pane"), dict) else None
            if pane and isinstance(pane.get("terminal_id"), str):
                cached = self.agents.get(pane["terminal_id"])
                if cached is not None:
                    for key in ("agent_status", "focused", "tokens", "terminal_title_stripped", "agent"):
                        if key in pane:
                            cached[key] = pane[key]
                    self.who_dirty = True

    def _mark_pane_gone(self, pane_id: str, why: str) -> None:
        for team in self.teams.values():
            for member in team.members():
                if member.get("pane_id") == pane_id and member.get("terminal_id") and member.get("status") in ("active", "starting"):
                    name = str(member.get("name"))
                    if self._restarting(team, name):
                        continue
                    self.log("{}: member {} pane {} {}".format(team.name, name, pane_id, why))
                    # Plan 5.3: the three tokens are cleared on agent exit, including a pane that no longer hosts one.
                    self._set_member_status(team, name, "missing", clear_tokens=True)

    def _reconcile_console_after_connect(self) -> None:
        """RT-05: close the dead ``Team console`` shell a cold restart left behind, reopen when ``open:true``.

        The startup hook does the same pass but runs before restored panes
        have spawned their shells (``pane.process_info`` foreground empty), so
        the dead shell survives it; this pass runs ``CONSOLE_RECONCILE_DELAY_S``
        after connect and repeats while ``reconcile_console`` reports an
        unresolved labelled pane, up to ``CONSOLE_RECONCILE_ATTEMPTS`` times.
        """
        from herdr_team import cmd_ui as _cmd_ui

        self.console_reconcile_attempts += 1
        result = _cmd_ui.reconcile_console(self.layout, self.api, dict(self.env), reopen=True)
        for pane_id in result.get("closed") or []:
            self.log("closed dead console shell {} left by a restart".format(pane_id))
        if result.get("reopened"):
            self.log("reopened the console ({}): console.json says open".format(result["reopened"]))
        if result.get("unresolved") and self.console_reconcile_attempts < CONSOLE_RECONCILE_ATTEMPTS:
            self.console_reconcile_at_ms = self.now_ms() + CONSOLE_RECONCILE_DELAY_S * 1000.0
        else:
            self.console_reconcile_at_ms = None

    def _check_console_pane(self) -> None:
        """UI-05: a console pane closed while the server is up is recorded ``open:false`` so it is not reopened."""
        self.console_check_due = False
        from herdr_team import cmd_ui as _cmd_ui

        if _cmd_ui.mark_console_closed_if_pane_gone(self.session, self.api):
            self.log("console pane closed while the server is up; console.json open:false")

    # -- tick --------------------------------------------------------------------------

    def _phase(self, name: str, fn: Callable[[], None]) -> None:
        """Run one tick phase or event; any ``Exception`` is logged and survived (plan 10, F-07).

        ``HerdrTeamError`` covers the API and store (a held ``team.lock`` is
        ``board_locked``), ``ValueError`` a bad job or roster field reaching
        ``nudge``, ``OSError`` a full disk; the rest is a bug in one phase.
        The daemon is the sole deliverer for every team in the session, so
        a single bad file or event must never unwind ``run``. Only
        ``SystemExit`` and ``KeyboardInterrupt`` pass (``BaseException``).
        """
        try:
            start = self.now_ms()
            fn()
        except Exception as err:  # noqa: BLE001 - F-07: the daemon must outlive one bad file/event
            self.counters["phase_errors"] += 1
            self.log("tick phase {} failed: {}: {}".format(name, type(err).__name__, err))
        else:
            dur_ms = self.now_ms() - start
            if dur_ms >= PHASE_SLOW_MS:
                self.log("tick phase {} slow: {:.1f}ms".format(name, dur_ms))

    def manager_nudge_tick(self) -> None:
        """Wake the members whose work is stuck, on two cadences.

        The owners of unclaimed work and the reviewers of settled work are woken every
        ``MANAGER_NUDGE_INTERVAL_TICKS`` ticks: their queue is what makes the tracker move,
        and a minute of silence is a minute of nothing happening. The manager -- who
        judges and assigns -- is woken every ``MANAGER_ASSIGN_INTERVAL_TICKS`` ticks
        instead: a judgement call is not a per-minute event, and a manager pinged every
        minute learns to ignore the ping.

        The daemon never assigns. It reports the queue and wakes the one member who can
        act on it, as ordinary named system events, so the existing nudge ladder (gate,
        follow-up, re-nudge) applies to them unchanged.
        """
        self.ticks_since_manager_nudge += 1
        self.ticks_since_manager_assign += 1
        self.ticks_since_leader_pending += 1
        self.ticks_since_manager_sweep += 1
        self.ticks_since_idle_agent += 1
        self.ticks_since_held_work += 1
        owners_due = self.ticks_since_manager_nudge >= self.manager_nudge_interval_ticks
        assign_due = self.ticks_since_manager_assign >= self.manager_assign_interval_ticks
        leader_due = self.ticks_since_leader_pending >= self.leader_pending_interval_ticks
        sweep_due = self.ticks_since_manager_sweep >= self.manager_sweep_interval_ticks
        idle_due = self.ticks_since_idle_agent >= self.idle_agent_interval_ticks
        held_due = self.ticks_since_held_work >= self.held_work_interval_ticks
        if not (owners_due or assign_due or leader_due or sweep_due or idle_due or held_due):
            return
        if owners_due:
            self.ticks_since_manager_nudge = 0
        if assign_due:
            self.ticks_since_manager_assign = 0
        if leader_due:
            self.ticks_since_leader_pending = 0
        if sweep_due:
            self.ticks_since_manager_sweep = 0
        if idle_due:
            self.ticks_since_idle_agent = 0
        if held_due:
            self.ticks_since_held_work = 0
        for team in list(self.teams.values()):
            try:
                self._nudge_manager_for_team(team, owners=owners_due, assign=assign_due)
            except Exception as err:  # noqa: BLE001 - F-07: one bad team must not stop the others
                self.log("manager_nudge for {} failed: {}".format(team.name, err))
            if assign_due:
                try:
                    self._nudge_lead_for_assignment_gaps(team)
                except Exception as err:  # noqa: BLE001 - one bad team must not stop the others
                    self.log("leader_assignment_gaps for {} failed: {}".format(team.name, err))
            if leader_due:
                try:
                    self._nudge_leader_for_team(team)
                except Exception as err:  # noqa: BLE001 - one bad team must not stop the others
                    self.log("leader_pending for {} failed: {}".format(team.name, err))
            if sweep_due:
                try:
                    self._nudge_manager_sweep_for_team(team)
                except Exception as err:  # noqa: BLE001 - one bad team must not stop the others
                    self.log("manager_sweep for {} failed: {}".format(team.name, err))
            if held_due:
                try:
                    self._nudge_idle_agents_for_team(team, held_only=True)
                except Exception as err:  # noqa: BLE001 - one bad team must not stop the others
                    self.log("held_work for {} failed: {}: {}".format(team.name, type(err).__name__, err))
            if idle_due:
                try:
                    self._nudge_idle_agents_for_team(team, no_items_only=True)
                except Exception as err:  # noqa: BLE001 - one bad team must not stop the others
                    self.log("idle_agent for {} failed: {}".format(team.name, err))
            if owners_due:
                # The two states the item nudges cannot see: an ask that was
                # read and not answered, and a seat working with no item.
                try:
                    self._nudge_peer_asks_for_team(team)
                except Exception as err:  # noqa: BLE001 - one bad team must not stop the others
                    self.log("peer_asks for {} failed: {}".format(team.name, err))
                try:
                    self._nudge_operator_asks_for_team(team)
                except Exception as err:  # noqa: BLE001 - one bad team must not stop the others
                    self.log("operator_asks for {} failed: {}".format(team.name, err))
                try:
                    self._nudge_reviewers_for_team(team)
                except Exception as err:  # noqa: BLE001 - one bad team must not stop the others
                    self.log("review_waiting for {} failed: {}".format(team.name, err))
                try:
                    self._nudge_de_stall_for_team(team)
                except Exception as err:  # noqa: BLE001 - one bad team must not stop the others
                    self.log("de_stall for {} failed: {}".format(team.name, err))
                try:
                    self._nudge_offbook_work(team)
                except Exception as err:  # noqa: BLE001 - one bad team must not stop the others
                    self.log("offbook for {} failed: {}".format(team.name, err))
            # Tier 4a -- check the merge slot for the git team
            try:
                self._nudge_merge_slot_for_team(team)
            except Exception as err:  # noqa: BLE001 - one bad team must not stop the others
                self.log("merge_slot for {} failed: {}".format(team.name, err))

    def _nudge_manager_for_team(self, team: TeamState, owners: bool = True, assign: bool = True) -> None:
        """Wake the owners, the reviewers and the manager whose work items are stuck."""
        from herdr_team import work as _work

        managers = team.manager_names()
        manager = managers[0] if managers else None
        items = self._load_work(team)
        if not items:
            return
        to_claim: Dict[str, List[Any]] = {}
        to_review: Dict[str, List[Any]] = {}
        unassigned: List[Any] = []
        for item in _work.sorted_items(items):
            if item.status == _work.STATUS_OPEN:
                # An anchor is ownerless BY DESIGN (an epic anchor): nudging an
                # assignment for it every cycle is the noise this skips.
                if _work.is_ready(item, items) and not getattr(item, "anchor", False):
                    unassigned.append(item)
            elif item.status == _work.STATUS_ASSIGNED and item.attempt is None:
                # Assigned but never claimed: its owner is the only one who can start it.
                if item.owner and _work.is_ready(item, items):
                    to_claim.setdefault(str(item.owner), []).append(item)
            elif item.status == _work.STATUS_IN_REVIEW:
                for reviewer in item.review_by:
                    name = str(reviewer)
                    if name == "human":
                        # Nothing waits on the operator: the verdict goes to a seat that
                        # can give it. The manager takes it, unless the manager owns the
                        # item -- a seat never reviews its own work -- and then the lead
                        # takes it.
                        holder = next((name for name in managers if name != item.owner), None) or self._leader_name(team)
                        if holder and holder != item.owner:
                            to_review.setdefault(holder, []).append(item)
                        continue
                    to_review.setdefault(name, []).append(item)
        now = time.time()
        if owners:
            # An owner told to claim and did not is woken first: the manager cannot adjudicate
            # a claim it has not been told about.
            for owner, owned in sorted(to_claim.items()):
                ids = [i.id for i in owned]
                text = ("WORK NUDGE (claim): {n} item(s) are assigned to you but NOT CLAIMED: {ids}.\n"
                        "Run: herdr-synapse --team {t} work claim <W-ID>\n"
                        "Then work it; the brief is in: herdr-synapse --team {t} work show <W-ID>").format(
                            n=len(ids), ids=", ".join(ids), t=team.name)
                self._emit_manager_nudge(team, owner, "work_ready", text,
                                         {"work": {"ids": ids, "op": "claim"}}, now)
            for reviewer, pending in sorted(to_review.items()):
                ids = [i.id for i in pending]
                forwarded = [i for i in pending if "human" in i.review_by]
                if forwarded:
                    # The forwarded case: the operator is named, but the verdict is an
                    # agent's to give.
                    text = ("WORK NUDGE (review): {n} item(s) are settled and waiting for a verdict: {ids}.\n"
                            "The named reviewer is the operator, so the verdict is yours. Nothing here waits "
                            "on the operator.\n"
                            "Run: herdr-synapse --team {t} work show <W-ID>\n"
                            "Approve: herdr-synapse --team {t} work review <W-ID> --approve\n"
                            "Changes: herdr-synapse --team {t} work review <W-ID> --changes \"what to fix\"").format(
                                n=len(forwarded), ids=", ".join(i.id for i in forwarded), t=team.name)
                else:
                    text = ("WORK NUDGE (review): {n} item(s) are settled and waiting for YOUR verdict: {ids}.\n"
                            "Run: herdr-synapse --team {t} work show <W-ID>\n"
                            "Approve: herdr-synapse --team {t} work review <W-ID> --approve\n"
                            "Changes: herdr-synapse --team {t} work review <W-ID> --changes \"what to fix\"").format(
                                n=len(ids), ids=", ".join(ids), t=team.name)
                self._emit_manager_nudge(team, reviewer, "work_review", text,
                                         {"work": {"ids": ids, "op": "review"}}, now)

            # Direct nudges for CHANGES: the reviewer asked for changes, so the owner needs to act
            to_changes_owner: Dict[str, List[Any]] = {}
            for item in _work.sorted_items(items):
                if item.status == _work.STATUS_CHANGES and item.owner:
                    to_changes_owner.setdefault(str(item.owner), []).append(item)
            for owner, pending in sorted(to_changes_owner.items()):
                ids = [i.id for i in pending]
                text = ("WORK NUDGE (changes): {n} item(s) were sent back to you: {ids}.\n"
                        "Run: herdr-synapse --team {t} work show <W-ID>\n"
                        "Fix the feedback, then: herdr-synapse --team {t} work done <W-ID> --outcome succeeded --summary \"...\"\n"
                        "Cannot? Block it: herdr-synapse --team {t} work block <W-ID> \"why\"").format(
                            n=len(ids), ids=", ".join(ids), t=team.name)
                nudge_seq = self._emit_manager_nudge(team, owner, "work_changes", text,
                                               {"work": {"ids": ids, "op": "changes"}}, now)
                # The direct voice speaks only when no fresh board record went out this tick:
                # a fresh record becomes a gated pending nudge on the next tail tick.
                if nudge_seq is None:
                    self._send_direct_nudge(team, owner, ids, "work_changes", "Changes requested: fix the feedback, then `work done <W-ID> --outcome ... --summary ...`. Cannot? `work block <W-ID> \"why\"`; the lead can reassign.")

            # Direct nudges for BLOCKED: the owner needs to unblock or get a ruling
            to_unblock: Dict[str, List[Any]] = {}
            for item in _work.sorted_items(items):
                if item.status == _work.STATUS_BLOCKED and item.owner:
                    to_unblock.setdefault(str(item.owner), []).append(item)
            for owner, pending in sorted(to_unblock.items()):
                ids = [i.id for i in pending]
                # Always a real id, never the literal placeholder: the command
                # has to be runnable as printed (2026-12-02 wording defect).
                example = ids[0]
                text = ("WORK NUDGE (blocked): {n} item(s) of yours are blocked: {ids}.\n"
                        "Clear it: herdr-synapse --team {t} work unblock {ex}\n"
                        "Or get a ruling from the lead: post it with herdr-synapse --team {t} post --kind question --to <lead> \"...\" --reply-to <seq>\n"
                        "If you cannot continue, ask the lead to reassign.").format(
                            n=len(ids), ids=", ".join(ids), t=team.name, ex=example)
                nudge_seq = self._emit_manager_nudge(team, owner, "work_blocked", text,
                                               {"work": {"ids": ids, "op": "unblock"}}, now)
                if nudge_seq is None:
                    self._send_direct_nudge(team, owner, ids, "work_blocked", "Blocked: clear it with `work unblock <W-ID>`, or ask the lead for a ruling. If you cannot continue, ask the lead to reassign.")

            # A block is a decision, not a waiting room. The owner can clear a
            # block it controls, but a reason outside its authority -- an
            # external gate, a missing input, "the operator has not answered" --
            # is the manager's to rule on. Without this lane the item only told
            # its owner to wait, and the owner told the human (W-423 "blocked on
            # external T024 gate", 2026-12-05). The lead takes it when the
            # manager owns the item, because a seat never rules its own work.
            to_decide: Dict[str, List[Any]] = {}
            for item in _work.sorted_items(items):
                if item.status != _work.STATUS_BLOCKED:
                    continue
                holder = next((name for name in managers if name != item.owner), None) or self._leader_name(team)
                if holder and holder != item.owner:
                    to_decide.setdefault(str(holder), []).append(item)
            for holder, pending in sorted(to_decide.items()):
                ids = [i.id for i in pending]
                example = ids[0]
                text = ("MANAGER NUDGE (decide): {n} item(s) are blocked on a decision that is not the owner's: {ids}.\n"
                        "Rule: herdr-synapse --team {t} work rule {ex} --outcome <slug> --status <status> --summary \"...\"\n"
                        "Reassign: herdr-synapse --team {t} work assign {ex} <member>\n"
                        "Cancel: herdr-synapse --team {t} work cancel {ex} \"why\"\n"
                        "Nothing here waits on the operator; the reason is in: herdr-synapse --team {t} work show {ex}").format(
                            n=len(ids), ids=", ".join(ids), t=team.name, ex=example)
                self._emit_manager_nudge(team, holder, "work_decide", text,
                                         {"work": {"ids": ids, "op": "decide"}}, now)

            # Direct nudges for quiet IN_PROGRESS: owner has been quiet > 5 min
            to_quiet: Dict[str, List[Any]] = {}
            for item in _work.sorted_items(items):
                if item.status == _work.STATUS_IN_PROGRESS and item.attempt is not None:
                    claimed = _work.store_parse_iso(item.attempt.claimed_at)
                    last = _work.store_parse_iso(item.updated_at) or claimed
                    # A status line the owner posted after the claim is activity, not
                    # a stall (git-deep #162850 after its claim): the owner's newest
                    # post counts as the item's last sign of life when it is newer.
                    owner_rt = team.rt(str(item.owner or "")) if item.owner else None
                    post = getattr(owner_rt, "last_post", None)
                    post_at = _parse_iso(post.get("ts")) if isinstance(post, dict) else None
                    if post_at is not None and (last is None or post_at > last):
                        last = post_at
                    if last is not None and now - last > _work.QUIET_AFTER_S:
                        if item.owner:
                            to_quiet.setdefault(str(item.owner), []).append(item)
            for owner, pending in sorted(to_quiet.items()):
                ids = [i.id for i in pending]
                # The recipient is the OWNER: the text has to tell the owner what
                # to run. It used to say "nudge the owner" to the owner itself and
                # named no command, so ten-minute owner nudges drove nothing.
                # Always a real id, never the literal placeholder.
                example = ids[0]
                text = ("WORK NUDGE (quiet): {n} item(s) have had no update for >5 minutes: {ids}.\n"
                        "Finished? Settle it: herdr-synapse --team {t} work done {ex} --outcome succeeded --summary \"what you did\" (add --deliverable/--evidence)\n"
                        "Still working? Post one line: herdr-synapse --team {t} post --kind note \"...\" --reply-to <seq>\n"
                        "Blocked? Clear it: herdr-synapse --team {t} work unblock {ex} -- or block it with the reason\n"
                        "Cannot continue? Ask the lead to reassign.").format(
                            n=len(ids), ids=", ".join(ids), t=team.name, ex=example)
                nudge_seq = self._emit_manager_nudge(team, owner, "work_quiet", text,
                                               {"work": {"ids": ids, "op": "quiet"}}, now)
                if nudge_seq is None:
                    self._send_direct_nudge(team, owner, ids, "work_quiet", "Quiet: finished? `work done <W-ID> --outcome succeeded --summary ...`. Otherwise post one line. Blocked? Say what it is, `work unblock`, or get a ruling from the lead. Cannot continue? Ask the lead to reassign.")

            # Adversarial dialogue trigger for items awaiting review >5 min
            # Items awaiting review include:
            # - in_progress/assigned with review_by (owner says done, waiting for reviewer)
            # - in_review with review_by (submitted for review, waiting for reviewer)
            to_awaiting_review: Dict[str, List[Any]] = {}
            for item in _work.sorted_items(items):
                # Only a SETTLED item awaits review. An in_progress item with a
                # named reviewer has not been submitted yet -- the owner still
                # has to `work done` it. Including in_progress/assigned here
                # told the owner it was "awaiting review" instead of telling it
                # to settle, which is exactly the W-425 stall (2026-12-05).
                if item.review_by and item.status == _work.STATUS_IN_REVIEW:
                    # Check if item has been quiet > threshold
                    last_update = _work.store_parse_iso(item.updated_at)
                    if last_update is not None and now - last_update > ADVERSARIAL_DIALOGUE_AFTER_S:
                        for reviewer in item.review_by:
                            if str(reviewer) != "human" and item.owner:
                                key = "{}|{}".format(str(item.owner), str(reviewer))
                                to_awaiting_review.setdefault(key, []).append(item)

            for key, pending in sorted(to_awaiting_review.items()):
                # key format: "owner|reviewer"
                parts = key.split("|", 1)
                if len(parts) == 2:
                    owner, reviewer = parts[0], parts[1]
                    ids = [i.id for i in pending]
                    # Trigger adversarial dialogue for each item
                    for item in pending:
                        self._trigger_adversarial_dialogue(team, item, reviewer, owner, now)

        if not assign:
            return
        # Ownership rule 7: with ``work.assigner = "supervisor"`` the supervisor
        # is the only assigner, and this unassigned-list nudge would give the
        # manager a second voice and a race with the supervisor's `work assign`.
        # Under ``"both"`` the manager assigns first and the supervisor is the
        # fallback, so the manager's nudge stays. The owner, reviewer, changes,
        # quiet and orphan lanes stay in every mode: they carry no assignment
        # decision.
        if _work_assigner(team) == "supervisor":
            return
        if not managers or not unassigned:
            return
        ids = [i.id for i in unassigned]
        text = ("MANAGER NUDGE (assign): {n} item(s) are ready but unassigned: {ids}.\n"
                "Run: herdr-synapse --team {t} work assign <W-ID> <member>\n"
                "Queue: herdr-synapse --team {t} work list --ready --json").format(
                    n=len(ids), ids=", ".join(ids), t=team.name)
        self._emit_manager_nudge(team, managers, "manager_nudge", text,
                                 {"work": {"ids": ids, "op": "assign"}}, now)

    def _leader_name(self, team: TeamState) -> Optional[str]:
        """The member who leads this team (the roster role ``lead``), when there is one.

        The manager is the fallback: a team with no lead still has one seat that can
        judge, and a digest with nowhere to go is a digest that is not sent.
        """
        for m in team.members():
            if m.get("role") == "lead" and m.get("kind") != "human" and m.get("status") != "left":
                name = m.get("name")
                return str(name) if isinstance(name, str) else None
        return team.manager_name()

    def _plan_name(self, team: TeamState) -> Optional[str]:
        """The member with the plan role, when there is one."""
        for m in team.members():
            if m.get("role") == "plan" and m.get("kind") != "human" and m.get("status") != "left":
                name = m.get("name")
                return str(name) if isinstance(name, str) else None
        return None

    def _questioner_names(self, team: TeamState) -> List[str]:
        """Names of members who typically post questions to the operator (lead, plan, pm)."""
        names = []
        lead = self._leader_name(team)
        if lead:
            names.append(lead)
        plan = self._plan_name(team)
        if plan and plan not in names:
            names.append(plan)
        # Also include every manager that is not already named (a team may have co-managers)
        for manager in team.manager_names():
            if manager not in names:
                names.append(manager)
        return names

    def _load_work(self, team: TeamState) -> Dict[str, Any]:
        """Work items from the authoritative store (beads in beads mode).

        The JSON log is a cache in beads mode. Reading it for manager decisions
        replays stale statuses — a closed bead still looks "assigned" — and
        produces endless nudge storms.
        """
        from herdr_team import work as _work
        from herdr_team import work_store as _ws
        mode = _ws.get_mode(team)
        try:
            if _ws.is_beads_mode(mode):
                store = _ws.get_store(team)
                if isinstance(store, _ws.BeadsWorkStore):
                    # P0-1: native review/change state lives in `bd state` +
                    # comments, not in the fast bead projection. Without the
                    # overlay, in_review looks in_progress and no review nudge
                    # is ever generated. The helper caches for 120 s (2 min) to
                    # cover all nudge intervals (60s, 300s) so the beads query
                    # runs once per manager cycle instead of every call.
                    loaded = _ws.load_beads_for_nudges(team)
                    if loaded:
                        self._log_work_source(team, mode, "beads-native" if _ws.native_enabled(team) else "beads", len(loaded))
                        return loaded
                # Beads is authoritative: if the read failed, send no work
                # nudges at all rather than acting on a stale JSON cache.
                self._log_work_source(team, mode, "beads-unavailable", 0)
                self._notify_work_unavailable(team)
                return {}
        except Exception:  # noqa: BLE001 - fail closed on any store error
            self._log_work_source(team, mode, "beads-unavailable", 0)
            self._notify_work_unavailable(team)
            return {}
        loaded = _work.load(team.paths)
        self._log_work_source(team, mode, "json", len(loaded))
        return loaded

    def _log_work_source(self, team: TeamState, mode: str, source: str, count: int) -> None:
        """One diagnostic per team per daemon run — makes backend drift visible."""
        seen = getattr(self, "_work_source_logged", None)
        if seen is None:
            seen = set()
            self._work_source_logged = seen
        if team.name in seen:
            return
        seen.add(team.name)
        self.log("work source for {}: {} (mode={}, {} items)".format(
            team.name, source, mode, count))

    def _notify_work_unavailable(self, team: TeamState) -> None:
        """P2-11: fail closed silently is safe but invisible; report it once."""
        seen = getattr(self, "_work_unavailable_reported", None)
        if seen is None:
            seen = set()
            self._work_unavailable_reported = seen
        if team.name in seen:
            return
        seen.add(team.name)
        holders = list(team.manager_names()) + [self._leader_name(team)]
        recipients = [h for h in dict.fromkeys(holders) if h and h != "human"]
        if not recipients:
            recipients = ["human"]
        self._append_system(team, "beads_unavailable",
                            "Beads is unavailable for team {}: all work nudges are paused until it "
                            "answers. Check `herdr-synapse --team {} work backend` and `bd ping`; "
                            "no stale cache is used.".format(team.name, team.name),
                            recipients, {"team": team.name})
        self.log("{}: reported beads-unavailable to {}".format(team.name, recipients))

    def _owner_reachable(self, team: TeamState, owner: Any) -> bool:
        """P0-3: can this owner actually be woken and act on the item?"""
        name = str(owner or "")
        if not name or name == "human":
            return False
        member = team.member(name)
        if member is None or member.get("kind") == "human":
            return False
        if str(member.get("status") or "") == "left":
            return False
        return bool(member.get("terminal_id"))

    @staticmethod
    def _dep_cycle(start: str, items: Dict[str, Any]) -> bool:
        """P1-4: is `start` part of a dependency cycle?"""
        if start not in items:
            return False
        seen = set()

        def walk(wid: str) -> bool:
            if wid == start:
                return True
            if wid in seen:
                return False
            seen.add(wid)
            item = items.get(wid)
            return bool(item) and any(walk(str(d)) for d in (getattr(item, "deps", None) or []))

        return any(walk(str(d)) for d in (getattr(items[start], "deps", None) or []))

    def _member_not_working(self, team: TeamState, member: Dict[str, Any]) -> bool:
        """Holding work but not actively working on it (idle/done/blocked/unknown).

        ``_member_idle`` is deliberately narrower: it lists seats free for new
        assignment. A blocked seat is not free, but it is also not making
        progress on the item it already holds, so it needs the held-work nudge.
        """
        if member.get("kind") == "human" or member.get("status") != "active":
            return False
        terminal_id = member.get("terminal_id")
        agent = self.agents.get(terminal_id) if terminal_id else None
        if not agent:
            return False
        return str(agent.get("agent_status") or "").lower() in ("idle", "done", "blocked", "unknown")

    def _pending_items(self, items: Dict[str, Any], now: float,
                       team: Optional[TeamState] = None) -> List[Tuple[Any, str, str, str]]:
        """Every item that cannot move on their own: why it waits, what moves it, whose job.

        The lane is the split the team runs on: **routing and approvals are the
        manager's** (assign it, re-assign it, give the verdict, re-point a
        verdict, nudge an owner who has gone quiet), and **decisions and
        planning are the lead's** (rule on it, cancel it, drop a dead
        dependency, take it and give it a solution path). An item lands in one
        lane, and each seat is told about its own lane only -- so neither seat
        is doing the other's job.
        """
        from herdr_team import work as _work

        epic_ids = {i.epic for i in items.values() if getattr(i, "epic", None)}
        out: List[Tuple[Any, str, str, str]] = []
        for item in _work.sorted_items(items):
            # W-647 defence in depth: every verb resolves a work id through
            # `parse_id` -> WORK_ID_RE (work.py:45), so an id that fails the
            # grammar cannot be claimed, shown or assigned at all -- advertising
            # one is advertising a verb that returns RC=2. The projection
            # refuses it (work_store._bead_to_item), so reaching this line
            # means a future edit dropped that guard: route it, never advertise
            # it. NOTE `item.id in epic_ids` does NOT cover this -- a phantom
            # bead carries no `synapse-epic:` label, so its `.epic` is None and
            # it is absent from `epic_ids` (measured 2026-12-13).
            work_id_re = getattr(_work, "WORK_ID_RE", None)
            if work_id_re is not None and not work_id_re.match(str(item.id)):
                out.append((item, "carries no work id, so no verb can act on it",
                            "label it or close it in the bead store; no work verb accepts a bead id (maintainer)",
                            "manager"))
                continue
            # P1-4: a missing or circular dependency leaves an item permanently
            # unready, so neither `is_ready` nor the dead-dependency branch ever
            # reports it. Surface it to the lead for a ruling.
            missing_deps = [d for d in item.deps if d not in items]
            cyclic = self._dep_cycle(item.id, items)
            if (missing_deps or cyclic) and item.status not in _work.FINAL \
                    and item.status != _work.STATUS_IN_PROGRESS:
                why = "waits on {}dependency: {} (missing={}, cycle={})".format(
                    "a missing " if missing_deps else "a circular ", ", ".join(item.deps),
                    ",".join(missing_deps) or "-", "yes" if cyclic else "no")
                out.append((item, why,
                            "drop the bad dependency (`work update {} --deps ...`) or cancel the item".format(item.id),
                            "lead"))
                continue
            # P0-3: an item whose owner cannot be woken has no actor at all.
            # Report it on both lanes: the manager reassigns, the lead rules.
            if (team is not None and item.status in (_work.STATUS_ASSIGNED, _work.STATUS_IN_PROGRESS,
                                                     _work.STATUS_BLOCKED, _work.STATUS_CHANGES,
                                                     _work.STATUS_IN_REVIEW)
                    and not self._owner_reachable(team, item.owner)):
                why = "owner {} is human, absent, left, or has no live terminal".format(item.owner or "nobody")
                out.append((item, why,
                            "re-assign to a live seat (`work assign {} <member>`)".format(item.id),
                            "manager"))
                out.append((item, why,
                            "rule on this orphan (`work rule {}`) or cancel it".format(item.id),
                            "lead"))
                continue
            dead = [d for d in item.deps
                    if items.get(d) is not None and items[d].status in (_work.STATUS_CANCELLED, _work.STATUS_FAILED)]
            if dead and item.status in (_work.STATUS_OPEN, _work.STATUS_ASSIGNED):
                out.append((
                    item,
                    "waits on {} which ended {}".format(
                        ", ".join(dead), "/".join(sorted({items[d].status for d in dead}))),
                    "drop the dead dependency (work update {} --deps ...) or cancel it".format(item.id),
                    "lead"))
                continue
            if item.status == _work.STATUS_OPEN:
                if _work.is_ready(item, items):
                    out.append((item, "ready and nobody owns it",
                                "assign it (work assign {} <member>)".format(item.id),
                                "manager"))
                continue
            if item.status == _work.STATUS_ASSIGNED and item.attempt is None:
                if item.id in epic_ids or not _work.is_ready(item, items):
                    continue  # a container, or still waiting on dependencies
                out.append((
                    item,
                    "assigned to {} and never claimed".format(item.owner or "nobody"),
                    "the owner claims it (work claim {}), or re-assign it".format(item.id),
                    "manager"))
                continue
            if item.status == _work.STATUS_IN_REVIEW:
                out.append((
                    item,
                    "settled and waiting for review by {}".format(", ".join(item.review_by) or "nobody named"),
                    "review it (work review {} --approve) or ask for changes "
                    "(work review {} --changes ...)".format(item.id, item.id),
                    "manager"))
                continue
            if item.status == _work.STATUS_BLOCKED:
                out.append((
                    item,
                    "blocked: {}".format(item.block_reason or "no reason given"),
                    "the owner clears it (work unblock {}), or you rule it "
                    "(work rule {} --outcome <slug> --status <status> --summary ...)".format(item.id, item.id),
                    "lead"))
                continue
            if item.status == _work.STATUS_CHANGES:
                # The reviewer asked for changes, so the REVIEWER is waiting on the
                # owner to act and settle again. The reviewer is the seat that
                # asked, and the seat that asked is the one that has to chase --
                # that is routing, and routing is the manager's. Putting it in
                # the lead's lane gave the lead a digest entry whose only action
                # was one the lead cannot take: only the owner can settle an
                # item. The lead rules on an item that needs a decision, and this
                # one does not need one yet; it needs the owner to move. If the
                # owner cannot move it, it becomes a decision -- the owner blocks
                # it with the reason, and it lands in the lead's lane.
                out.append((
                    item,
                    "the reviewer asked for changes and is waiting on the owner",
                    "the owner acts on it and settles it (board --from {} --last 5, work show {}); "
                    "if the owner cannot, it needs a ruling - the owner blocks it with the reason".format(
                        item.owner or "the owner", item.id),
                    "manager"))
                continue
            if item.status == _work.STATUS_IN_PROGRESS and item.attempt is not None:
                # In flight, but nobody is moving it: the work module's own quiet rule.
                claimed = _work.store_parse_iso(item.attempt.claimed_at)
                last = _work.store_parse_iso(item.updated_at) or claimed
                if last is not None and now - last > _work.QUIET_AFTER_S:
                    # Say whether the owner has an outside reason to be quiet. An
                    # owner whose dependency is still unfinished is waiting for
                    # something; an owner whose dependency is done has no reason
                    # but its own, and saying so turns the nudge from a question
                    # into an instruction. Without this, a seat reads the open
                    # list, does not see its dependency among the open items,
                    # calls itself blocked, and the cycle repeats.
                    waiting = [d for d in item.deps
                               if items.get(d) is not None and items[d].status not in _work.FINAL]
                    missing = [d for d in item.deps if d not in items]
                    if waiting:
                        why = ("in progress but quiet for {:.0f} h under {}, and {} is not finished"
                               .format((now - last) / 3600.0, item.attempt.owner, ", ".join(waiting)))
                    elif missing:
                        why = ("in progress but quiet for {:.0f} h under {}, and it waits on {}, "
                               "which is not a tracked work item"
                               .format((now - last) / 3600.0, item.attempt.owner, ", ".join(missing)))
                    else:
                        why = ("in progress but quiet for {:.0f} h under {}, and nothing it depends "
                               "on is unfinished"
                               .format((now - last) / 3600.0, item.attempt.owner))
                    out.append((
                        item,
                        why,
                        "nudge the owner (board --from {} --last 5) or re-assign it".format(
                            item.attempt.owner),
                        "manager"))
                continue
            # P1-6: settled with a failed/partial outcome needs a decision.
            # Without a branch here, neither digest ever named it.
            if item.status in (_work.STATUS_FAILED, _work.STATUS_PARTIAL):
                out.append((item,
                            "settled with outcome {} and needs a decision".format(item.status),
                            "rule, reopen or close it (`work rule {}` / `work reopen {}` / `work close {}`)".format(
                                item.id, item.id, item.id),
                            "manager"))
        return out

    def _nudge_idle_agents_for_team(self, team: TeamState,
                                    held_only: bool = False,
                                    no_items_only: bool = False) -> None:
        """Wake the seats that are sitting idle, so they drive their own work.

        An idle agent that holds an item nobody can move is the shape that quietly
        stalls a team: it waits for a stakeholder instead of asking one. The nudge
        says what to do instead of waiting -- ping the person it is waiting on, do
        what can be done, and ask the team manager for items to claim when there is
        nothing.

        The manager is the one who assigns, so the manager is the one an idle seat
        asks: a seat that wants work pings the manager, and the manager's sweep
        (the same five-minute beat) tells it who is idle.
        """
        from herdr_team import work as _work

        lead = self._leader_name(team)
        managers = team.manager_names()
        manager = managers[0] if managers else None
        items = self._load_work(team)
        # The nudge names its own remedy: `work list --ready`, then `work assign`.
        # That verb has an argument only when the ready queue is non-empty, so an
        # empty ready queue makes the nudge noise. The guard used to test the whole
        # team instead, so a team that had work but nothing READY was nudged every
        # five minutes with a remedy that had no argument. The predicate below is
        # the one `work list --ready` itself uses, so the guard and the command it
        # points at cannot drift apart.
        # (Charter ruling, 2026-11-07: no-op when work list --ready is empty.)
        ready = [i for i in _work.sorted_items(items) if _work.is_ready(i, items)]
        # An empty ready queue suppresses only the "go claim something" nudge.
        # It must NOT suppress the held-item branch: an idle seat holding a
        # claimed in_progress item is stalled work even when nothing is ready.
        now = self.now_ms()
        for member in team.members():
            name = str(member.get("name"))
            held = [i for i in _work.sorted_items(items)
                    if i.owner == name and i.status in (_work.STATUS_ASSIGNED, _work.STATUS_IN_PROGRESS,
                                                        _work.STATUS_BLOCKED, _work.STATUS_CHANGES)]
            if held:
                if no_items_only:
                    continue  # the 5-minute beat handles idle seats with nothing to do
                if not self._member_not_working(team, member):
                    continue  # an actively working owner is left alone
            else:
                if held_only:
                    continue  # no held work on the 1-minute beat
                if not self._member_idle(team, member):
                    continue
            if not held:
                # Idle with nothing in flight: the manager decides what this seat takes next.
                if not ready:
                    continue  # no argument for the remedy -- nothing is claimable
                if self._recently_asked(team, name, managers, self.wall_clock()):
                    continue  # it already asked; the manager's sweep names it as idle
                if name in managers:
                    text = ("IDLE NUDGE (manager): you are idle and hold no work item.\n"
                            "Ready queue: herdr-synapse --team {t} work list --ready --json\n"
                            "Assign: herdr-synapse --team {t} work assign <W-ID> <member>\n"
                            "If a seat is waiting to have items to claim, answer it.").format(t=team.name)
                else:
                    text = ("IDLE NUDGE: you are idle and hold no work item.\n"
                            "Ready queue: herdr-synapse --team {t} work list --ready --json\n"
                            "Ask the team manager ({m}) for items to claim: herdr-synapse --team {t} post --to {m} --kind request \"I can take ...\"\n"
                            "Do it now rather than waiting to be asked.").format(
                                t=team.name, m=manager or lead or "the manager")
                self._emit_manager_nudge(team, name, "idle_agent", text,
                                         {"work": {"ids": [], "op": "idle"}}, now,
                                         signature=["idle:no-items"])
                continue
            lines = []
            signature = []
            agent = self.agents.get(str(member.get("terminal_id") or ""))
            pane_status = str((agent or {}).get("agent_status") or "idle").lower()
            resolve_ref = self._ref_resolver(team)
            for item in held:
                waiting = self._waiting_on(item, items, manager)
                cmd = "herdr-synapse --team {} ".format(team.name)
                if item.status == _work.STATUS_ASSIGNED and item.attempt is None:
                    # Assigned but never claimed: the owner is the only seat that
                    # can start it. This is the one-minute claim beat's held-side
                    # twin, so a claim nudge is never lost to the review ladder.
                    if _work.is_ready(item, items, resolve_ref):
                        signature.append("{}:assigned:claim".format(item.id))
                        lines.append("- {} is assigned to you but NOT CLAIMED: claim it now with "
                                     "`{}work claim {}`, then work it and settle with `{}work done {}`".format(
                                         item.id, cmd, item.id, cmd, item.id))
                    else:
                        deps = [d for d in item.deps
                                if d not in items or items[d].status != _work.STATUS_DONE]
                        # A blocking cross-team ref is a dependency with no local
                        # copy of the status: name it as team/id (W-147).
                        deps += _work.waiting_on_refs(item, resolve_ref)
                        signature.append("{}:assigned:deps".format(item.id))
                        lines.append("- {} is assigned to you but its dependencies are not done ({}): "
                                     "do not claim yet; clear them or tell the manager on the board".format(
                                         item.id, ", ".join(deps) or "unknown"))
                    continue
                if waiting is None and item.status == _work.STATUS_IN_PROGRESS:
                    # Claimed and in progress, but this pane is idle/done/blocked/
                    # unknown: the item is stalled and needs an explicit work nudge.
                    signature.append("{}:in_progress:finish".format(item.id))
                    lines.append("- {} is claimed/in_progress but your pane is {}: work it now -- run "
                                 "`{}work done {}` with outcome, summary, deliverables and evidence; if "
                                 "something blocks you, post --kind blocked naming who can unblock it".format(
                                     item.id, pane_status, cmd, item.id))
                elif waiting is None and item.status == _work.STATUS_CHANGES:
                    signature.append("{}:changes:respond".format(item.id))
                    lines.append("- {} has requested changes: address them now and settle again with "
                                 "`{}work done {}`; if the review is wrong, post --kind blocked naming "
                                 "the reviewer".format(item.id, cmd, item.id))
                elif waiting is None and item.status == _work.STATUS_ASSIGNED and item.attempt is not None:
                    signature.append("{}:assigned:continue".format(item.id))
                    lines.append("- {} is assigned with an attempt open: continue it and settle with "
                                 "`{}work done {}`".format(item.id, cmd, item.id))
                elif waiting is not None:
                    signature.append("{}:{}:{}".format(item.id, item.status, waiting))
                    lines.append("- {} is {} and waits on {}: ping {} on the board, do the part you can, "
                                 "and if it is truly blocked say so".format(item.id, item.status,
                                                                           waiting, waiting))
            if not lines:
                continue
            text = ("HELD-WORK NUDGE (pane {pane}): you hold {n} item(s) that are not moving.\n"
                    "{lines}\n"
                    "If you have nothing else: ask the manager ({m}) for work.\n"
                    "Ready queue: herdr-synapse --team {t} work list --ready --json").format(
                        pane=pane_status, n=len(lines), lines="\n".join(lines),
                        m=manager or lead or "the manager", t=team.name)
            self._emit_manager_nudge(team, name, "idle_agent", text,
                                     {"work": {"ids": [i.id for i in held], "op": "idle"}}, now,
                                     signature=signature)

    def _nudge_operator_asks_for_team(self, team: TeamState) -> None:
        """Turn a park on an operator-held gate into one structured ask to the operator.

        A team that parks stops asking, so the operator queue is empty and the
        auto-reply has nothing to answer (measured 2026-12-13: four git packets
        held, ``asks --json`` empty). This posts the ask once per measured state
        (dedupe by digest over the board), always with the safe default, and it
        never lifts a gate itself. ``config.operator_ask`` tunes the age and TTL.
        """
        from herdr_team import operator_unblock as _ou
        from herdr_team import work as _work

        items = self._load_work(team)
        if not items:
            return
        open_digests = _ou.open_ask_digests(read_board_records(team.paths))
        config = _ou.config_of(((team.roster or {}).get("config") or {}).get("operator_ask"))
        now_ms = self.wall_clock() * 1000.0  # the item stamps are wall clock, not monotonic
        for item in items.values():
            if getattr(item, "status", None) in _work.FINAL:
                continue
            reason = str(getattr(item, "block_reason", "") or "")
            gate_name = _ou.classify(reason)
            if gate_name is None:
                continue
            body = _ou.compose(str(item.id), team.name, gate_name, reason, now_iso())
            since_s = _parse_iso(getattr(item, "updated_at", None))
            if not _ou.needs_ask(body, open_digests, now_ms, None if since_s is None else since_s * 1000.0, config=config):
                continue
            open_digests.add(str(body["state_digest"]))
            self._append_system(team, _ou.OPERATOR_ASK_EVENT, _ou.render(body),
                                ["human", str(item.owner or "all")],
                                {"operator_ask": body, "member": item.owner})
            self.log("{}: operator ask posted for {}/{} ({})".format(team.name, team.name, item.id, gate_name))

    @staticmethod
    def _peer_ask_reminder_text(team: Any, ask: Dict[str, Any], sender: str, age: float) -> str:
        """The explicit reminder: what was asked, and the exact command that answers it."""
        quoted = " ".join(str(ask.get("text") or "").split())
        if len(quoted) > 160:
            quoted = quoted[:157] + "..."
        seq = int(ask.get("seq") or 0)
        return ("PEER ASK (read, unanswered): {sender} asked you seq {seq} ({kind}) {age} ago:\n"
                "  \"{quoted}\"\n"
                "Answer it: herdr-synapse --team {t} board post --to {sender} --kind answer --reply-to {seq} \"your answer\"\n"
                "Or decline it: ... --kind answer --reply-to {seq} \"not mine: <owner>\".").format(
                    sender=sender or "a teammate", seq=seq, kind=ask.get("kind") or "ask",
                    age=_short_age(age), quoted=quoted or "(no text)", t=team.name)

    def _say_superuser_source(self, rec: Any, member: str) -> bool:
        """True when ``rec`` is a direct line to ``member`` typed by a pane that IS a designated superuser now.

        The console-terminal rule trusts a live console; this trusts a live
        designation instead, read from the registry at type time -- never a
        self-asserted marker on the record.
        """
        if not isinstance(rec, dict) or rec.get("kind") != "direct" or rec.get("from") != "human":
            return False
        if list(rec.get("to") or []) != [member]:
            return False
        if not isinstance(rec.get("text"), str) or not rec["text"].strip():
            return False
        origin = rec.get("origin") if isinstance(rec.get("origin"), dict) else {}
        pane = origin.get("pane_id")
        if not isinstance(pane, str) or not pane:
            return False
        from herdr_team import superuser_designations as _designations
        try:
            entries = _designations.DesignationRegistry(self.session).list_designations()
        except Exception:  # noqa: BLE001 - an unreadable registry grants nothing
            return False
        return any(isinstance(e, dict) and e.get("active", True) and e.get("pane_id") == pane for e in entries)

    def _nudge_reviewers_for_team(self, team: TeamState) -> None:
        """Remind a named reviewer that a settled item waits on its verdict, until it acts.

        A settled item wakes its reviewer once (``work_review``). If the reviewer
        is busy or ignores it, the item used to get only the adversarial-dialogue
        prompt, which names no review command and is posted once. This ladder is
        the missing loop: the exact ``work review`` command, fast reminders at
        first, then slow ones forever, and a lead escalation once the fast ones
        are spent. It stops the moment the item leaves ``in_review``.
        """
        items = self._load_work(team)
        if not items:
            return
        from herdr_team import work as _work

        now_s = self.wall_clock()
        now_ms = self.now_ms()
        for item in items.values():
            if item.status != _work.STATUS_IN_REVIEW or not item.review_by:
                continue
            at = _parse_iso(item.updated_at) or _parse_iso(item.created_at)
            if at is None or now_s - at < REVIEW_WAITING_AFTER_S:
                continue
            age = now_s - at
            for reviewer in item.review_by:
                reviewer = str(reviewer)
                if reviewer == "human":
                    continue
                member = team.member(reviewer)
                if member is None or not member.get("terminal_id"):
                    continue
                key = "{}|{}|review".format(item.id, reviewer)
                count, last = self.review_nudges.get(key, (0, 0.0))
                interval = REVIEW_RENUDGE_S if count < REVIEW_RENUDGE_FAST else REVIEW_RENUDGE_LONG_S
                if count and now_ms - last < interval * 1000.0:
                    continue
                text = ("REVIEW WAITING: {item} has waited {age} for your verdict.\n"
                        "Approve: herdr-synapse --team {t} work review {item} --approve\n"
                        "Or ask for changes: ... --changes \"what must change\"\n"
                        "If it is not yours to judge: say so on the board and name who should.").format(
                            item=item.id, age=_short_age(age), t=team.name)
                written = self._append_system(team, "work_review_waiting", text, [reviewer],
                                              {"work": {"ids": [item.id], "op": "review_waiting"}, "member": reviewer})
                if written is None:
                    continue
                self.review_nudges[key] = (count + 1, now_ms)
                if count + 1 == REVIEW_RENUDGE_FAST:
                    # The fast reminders are spent: the lead is told, and told again
                    # on the re-wake interval while the verdict is still missing.
                    for manager in team.manager_names():
                        if manager == reviewer:
                            continue
                        esc_key = "{}|{}|escalate".format(item.id, manager)
                        esc_count, esc_last = self.review_nudges.get(esc_key, (0, 0.0))
                        if esc_count and now_ms - esc_last < REVIEW_MANAGER_REWAKE_S * 1000.0:
                            continue
                        esc_text = ("REVIEW ESCALATION: {item} has waited {age} on {reviewer}'s verdict after {n} reminders.\n"
                                    "Route it: reassign the review, rule the item, or tell {reviewer} to review.").format(
                                        item=item.id, age=_short_age(age), reviewer=reviewer, n=count + 1)
                        if self._append_system(team, "work_review_waiting", esc_text, [manager],
                                               {"work": {"ids": [item.id], "op": "review_waiting"}, "member": manager,
                                                "lane": "manager"}) is not None:
                            self.review_nudges[esc_key] = (esc_count + 1, now_ms)

    def _nudge_de_stall_for_team(self, team: TeamState) -> None:
        """The de-stall sweep (W-243): detect waits, nudge the managers, close, escalate.

        One nudge per wait state digest (never per tick), a closure when the wait
        is gone or a verified disposition closes it, and a lead escalation after
        ``DE_STALL_ESCALATE_AFTER`` sweeps, re-woken at ``DE_STALL_REWAKE_S``.
        Reads the team's own board, work store and roster only; writes its own
        board records and nothing else (INV-DS-05). ``config.de_stall`` tunes the
        interval (default 900 s).
        """
        from herdr_team import operator_unblock as _ou

        config = _ou.config_of(((team.roster or {}).get("config") or {}).get("de_stall"))
        now_ms = self.now_ms()
        last = self.de_stall_last_ms.get(team.name)
        if last is not None and now_ms - last < float(config.get("interval_s", 900.0)) * 1000.0:
            return
        self.de_stall_last_ms[team.name] = now_ms
        items = self._load_work(team)
        records = store.BoardStore(team.paths).read(last=400)
        members = [dict(m) for m in team.members()]
        groups = _ou.detect_waits(items=items, records=records, members=members,
                                  cursors=lambda name: read_cursor_state(team.paths, name), now_ms=now_ms)
        open_by_digest: Dict[str, Dict[str, Any]] = {}
        closed: set = set()
        for rec in records:
            if not isinstance(rec, dict):
                continue
            body = rec.get("de_stall")
            if isinstance(body, dict) and isinstance(rec.get("seq"), int):
                open_by_digest[str(body.get("state_digest"))] = dict(body, seq=rec["seq"])
            marker = rec.get("de_stall_closed")
            if isinstance(marker, str):
                closed.add(marker)
        open_by_digest = {k: v for k, v in open_by_digest.items() if k not in closed}
        live = {str(w["state_digest"]) for g in groups for w in g["waits"]}
        managers = team.manager_names()
        candidates = [str(m.get("name")) for m in members
                      if m.get("manager") or str(m.get("role") or "").lower() == "lead"]
        # 1. prune a nudge whose wait is gone, and close one a verified disposition settled.
        for digest, body in open_by_digest.items():
            if digest not in live:
                self._append_system(team, "de_stall_closed",
                                    "DE-STALL closed: {} no longer waits".format(body.get("item") or body.get("member")),
                                    [str(body.get("member") or "all")], {"de_stall_closed": digest, "reason": "gone"})
                continue
            wait = body.get("wait") if isinstance(body.get("wait"), dict) else {}
            for rec in records:
                if (isinstance(rec.get("seq"), int) and rec["seq"] > int(body.get("seq") or 0)
                        and _ou.disposition_closes(wait, rec, candidates=candidates)):
                    self._append_system(team, "de_stall_closed",
                                        "DE-STALL closed: {} disposed with named verifiers".format(wait.get("item") or wait.get("member")),
                                        [str(body.get("member") or "all")], {"de_stall_closed": digest, "reason": "disposed"})
                    break
        # 2. a new wait nudges the managers, once per digest.
        for group in groups:
            for wait in group["waits"]:
                digest = str(wait["state_digest"])
                if digest in open_by_digest:
                    continue
                composed = _ou.compose_de_stall(wait, team=team.name, initiator=str(group.get("member") or ""))
                for manager in (managers or candidates or ["human"]):
                    written = self._append_system(
                        team, "de_stall", composed["text"], [manager],
                        {"de_stall": {"member": group.get("member"), "wait": wait, "state_digest": digest,
                                      "verifiers_required": composed["verifiers_required"]}})
                    if written is not None:
                        open_by_digest[digest] = {"state_digest": digest, "seq": written,
                                                  "member": group.get("member"), "wait": wait}
                        break
        # 3. escalation: nobody disposed it, so the lead is named, then named again.
        for digest, body in open_by_digest.items():
            if digest not in live:
                continue
            count = self.de_stall_seen.get(digest, 0) + 1
            self.de_stall_seen[digest] = count
            if count < DE_STALL_ESCALATE_AFTER:
                continue
            last_esc = self.de_stall_escalated.get(digest, 0.0)
            if last_esc and now_ms - last_esc < DE_STALL_REWAKE_S * 1000.0:
                continue
            for lead in (managers or candidates):
                written = self._append_system(
                    team, "de_stall",
                    "DE-STALL ESCALATION: {} has waited {} sweeps with no disposition.\n"
                    "Route it: rule it, reassign it, or name who must decide.".format(body.get("item") or body.get("member"), count),
                    [lead], {"de_stall": {"member": body.get("member"), "wait": body.get("wait") or {},
                                          "state_digest": digest, "lane": "escalation"}})
                if written is not None:
                    self.de_stall_escalated[digest] = now_ms
                    break
        for digest in list(self.de_stall_seen):
            if digest not in live:
                self.de_stall_seen.pop(digest, None)
                self.de_stall_escalated.pop(digest, None)

    def _nudge_peer_asks_for_team(self, team: TeamState) -> None:
        """Remind a peer's unanswered ask once it was read, and give the sender an exit.

        The unread mail nudge already covers "you have not read it". This
        covers the next state, which had no owner: the target read the ask and
        did not answer. The target gets a bounded reminder; the sender gets an
        escalation lane instead of waiting forever. Nothing is written for an
        ask that was answered or retracted -- ``peer_asks.pending`` derives
        that from the board, so there is no state to clean up.
        """
        from herdr_team import peer_asks as _peer_asks

        asks = _peer_asks.pending(team.paths)
        if not asks:
            self._prune_peer_ask_nudges(team, asks)
            return
        now_s = self.wall_clock()
        now_ms = self.now_ms()
        for ask in asks:
            seq = int(ask.get("seq") or 0)
            at = _parse_iso(ask.get("ts"))
            if not seq or at is None:
                continue
            age = now_s - at
            sender = str(ask.get("from") or "")
            addr = _peer_asks.targets(ask)
            role = ask.get("to_role")
            if isinstance(role, str) and role:
                # A role ask names the holders it had at post time; a holder
                # that joined since is still addressed by the role.
                for member in team.members():
                    name = str(member.get("name"))
                    if member.get("role") == role and name not in addr:
                        addr.append(name)
            read_by: List[bool] = []
            for target in addr:
                member = team.member(target)
                if member is None or not member.get("terminal_id"):
                    continue  # an absent seat cannot be reminded; the sender's line still can
                cursor, seen = read_cursor_state(team.paths, target)
                read = cursor >= seq or seq in seen
                read_by.append(read)
                if not read or age < PEER_ASK_TARGET_AFTER_S:
                    continue
                key = "{}|{}|{}|target".format(team.name, seq, target)
                count, last = self.peer_ask_nudges.get(key, (0, 0.0))
                if count >= PEER_ASK_MAX_TARGET_NUDGES:
                    # The reminder cap must not become silence: a target that
                    # read an ask and will not answer is exactly the stall this
                    # ladder exists for. The seat stops being spammed, but its
                    # MANAGERS are told, and told again every re-wake interval,
                    # until the ask is answered or retracted (the prune clears
                    # the key then).
                    managers = [m for m in team.manager_names() if m != target]
                    silent_key = "{}|{}|{}|silent".format(team.name, seq, target)
                    count_m, last_m = self.peer_ask_nudges.get(silent_key, (0, 0.0))
                    if managers and (not count_m or now_ms - last_m >= PEER_ASK_MANAGER_REWAKE_S * 1000.0):
                        text = ("PEER ASK TARGET SILENT: {target} read {sender}'s ask seq {seq} ({kind}) {age} ago "
                                "and has not answered after {n} reminders.\n"
                                "Manager: route it -- reassign it, rule it, or tell {target} to answer with: "
                                "herdr-synapse --team {t} board post --to {sender} --kind answer --reply-to {seq} \"...\"").format(
                                    target=target, sender=sender or "a teammate", seq=seq,
                                    kind=ask.get("kind") or "ask", age=_short_age(age), n=count, t=team.name)
                        written = self._append_system(team, "peer_ask_escalate", text, managers,
                                                      {"ask": seq, "member": target, "lane": "manager"})
                        if written is not None:
                            self.peer_ask_nudges[silent_key] = (count_m + 1, now_ms)
                    # Unbounded visibility: the seat itself keeps getting the explicit
                    # answer command, slowly, until the ask is answered or retracted.
                    if now_ms - last >= PEER_ASK_LONG_REWAKE_S * 1000.0:
                        written = self._append_system(team, "peer_ask",
                                                      self._peer_ask_reminder_text(team, ask, sender, age),
                                                      [target], {"ask": seq, "member": target, "lane": "target"})
                        if written is not None:
                            self.peer_ask_nudges[key] = (count + 1, now_ms)
                    continue
                if count and now_ms - last < PEER_ASK_RENUDGE_S * 1000.0:
                    continue
                text = self._peer_ask_reminder_text(team, ask, sender, age)
                written = self._append_system(team, "peer_ask", text, [target],
                                              {"ask": seq, "member": target, "lane": "target"})
                if written is not None:
                    self.peer_ask_nudges[key] = (count + 1, now_ms)
            if not sender or sender in ("human", "system"):
                continue
            sender_member = team.member(sender)
            if sender_member is None or not sender_member.get("terminal_id"):
                continue
            # The unread lane: the mail ladder is lossy (measured: 18% of the
            # synapse team's nudges expired unread in one week), so the sender
            # learns early that nobody has even looked, and can reach them
            # another way.
            if read_by and not any(read_by) and age >= PEER_ASK_UNREAD_AFTER_S:
                key = "{}|{}|{}|unread".format(team.name, seq, sender)
                count, last = self.peer_ask_nudges.get(key, (0, 0.0))
                if not count or now_ms - last >= PEER_ASK_ESCALATE_REWAKE_S * 1000.0:
                    text = ("PEER ASK UNREAD: your ask to {named} (seq {seq}) is still unread after {age}.\n"
                            "Reach them another way: herdr-synapse --team {t} post --to {first} --interrupt \"...\"\n"
                            "Or ask the manager to route it.").format(
                                named=", ".join(addr), seq=seq, age=_short_age(age), t=team.name, first=addr[0])
                    written = self._append_system(team, "peer_ask_unread", text, [sender],
                                                  {"ask": seq, "member": sender, "lane": "unread"})
                    if written is not None:
                        self.peer_ask_nudges[key] = (count + 1, now_ms)
            if age < PEER_ASK_ESCALATE_AFTER_S:
                continue
            key = "{}|{}|{}|escalate".format(team.name, seq, sender)
            count, last = self.peer_ask_nudges.get(key, (0, 0.0))
            if count and now_ms - last < PEER_ASK_ESCALATE_REWAKE_S * 1000.0:
                continue
            named = ", ".join(addr)
            if not named:
                linked = _peer_asks.team_targets(ask)
                if linked:
                    # A cross-team ask is addressed to a team, not a seat: name
                    # it so the sender knows who to escalate through (#T-6).
                    named = ", ".join("team " + t for t in linked)
                else:
                    named = "the team" if _peer_asks.is_broadcast(ask) else "a teammate"
            text = ("PEER ASK UNANSWERED: your ask to {named} (seq {seq}) is unanswered {age}.\n"
                    "Escalate: herdr-synapse --team {t} post --to <manager> --kind question \"...\" --reply-to {seq}\n"
                    "Or do the part you can without the answer.").format(
                        named=named, seq=seq, age=_short_age(age), t=team.name)
            written = self._append_system(team, "peer_ask_escalate", text, [sender],
                                          {"ask": seq, "member": sender, "lane": "escalate"})
            if written is not None:
                self.peer_ask_nudges[key] = (count + 1, now_ms)
        self._prune_peer_ask_nudges(team, asks)

    def _prune_peer_ask_nudges(self, team: TeamState, asks: Sequence[Dict[str, Any]]) -> None:
        """Drop the marks of asks that were answered or retracted."""
        live = {"{}|{}".format(team.name, int(a.get("seq") or 0)) for a in asks}
        for key in [k for k in self.peer_ask_nudges if k.startswith(team.name + "|")]:
            head = "|".join(key.split("|")[:2])
            if head not in live:
                del self.peer_ask_nudges[key]

    # -- manager formalize beat (W-245) ---------------------------------------

    def manager_formalize_tick(self, now_s: float) -> None:
        """The 15-minute formalize beat: ONE designated manager per team.

        Enabled by ``config.manager_formalize_nudge`` (on unless ``enabled:
        false``); ``interval_s`` defaults to 900. Wall-clock, not ticks. The
        daemon never creates, assigns or claims: it reads the store and the
        board and emits one ordinary named system event, so the existing nudge
        ladder (gate, follow-up, re-nudge) applies unchanged.
        """
        for team in list(self.teams.values()):
            try:
                self._manager_formalize_for_team(team, float(now_s))
            except Exception as err:  # noqa: BLE001 - one team must not stop the phase
                self.log("{}: manager_formalize pass failed: {}".format(team.name, err))

    def _formalize_seat(self, team: TeamState, cfg: Dict[str, Any]) -> Optional[str]:
        """The ONE seat to nudge: configured, else the only manager, else the lead."""
        managers = [m for m in team.members()
                    if m.get("manager") and m.get("status") != "left" and m.get("kind") != "human"]
        wanted = cfg.get("seat")
        if isinstance(wanted, str) and wanted:
            return wanted if any(str(m.get("name")) == wanted for m in managers) else None
        if len(managers) == 1:
            return str(managers[0].get("name"))
        if len(managers) > 1:
            lead = next((m for m in managers
                         if str(m.get("role") or "").strip().lower() == "lead"), None)
            return str(lead.get("name")) if lead is not None else None
        return None

    def _manager_formalize_for_team(self, team: TeamState, now_s: float) -> None:
        from herdr_team import cmd_board as _cb
        from herdr_team import nudge as _nudge
        from herdr_team import work as _work
        from herdr_team.roster import now_iso

        cfg = ((getattr(team, "roster", None) or {}).get("config") or {}).get("manager_formalize_nudge") or {}
        if cfg.get("enabled") is False:
            self.formalize_state.pop(team.name, None)
            return
        interval = float(cfg.get("interval_s") or 900.0)
        state = self.formalize_state.setdefault(team.name, {})
        if "next_at" not in state:
            state["next_at"] = now_s + interval  # a restart must not spam
            return
        if now_s < float(state["next_at"]):
            return
        state["next_at"] = now_s + interval

        seat = self._formalize_seat(team, cfg)
        items = self._load_work(team)
        open_items = [i for i in items.values() if i.status not in _work.FINAL]
        unassigned = [i for i in open_items if not i.owner]
        unclaimed = [i for i in open_items if i.owner and i.attempt is None]
        cursor, seen = read_cursor_state(team.paths, seat) if seat else (0, set())
        try:
            records = store.BoardStore(team.paths).read(include_retracted=False)
        except Exception:  # noqa: BLE001 - an unreadable board counts as quiet
            records = []
        unread = 0 if not seat else sum(
            1 for r in records
            if int(r.get("seq") or 0) > cursor and r.get("seq") not in seen
            and _cb.inbox_record(r, seat, False))
        metrics = {"at": now_iso(), "team": team.name, "seat": seat, "interval_s": interval,
                   "open": len(open_items), "unassigned": len(unassigned),
                   "unclaimed": len(unclaimed), "unread": unread,
                   "emitted": False, "seq": state.get("last_seq")}
        try:
            store.write_json(team.paths.notifier_dir / "manager_formalize_metrics.json", metrics)
        except Exception:  # noqa: BLE001 - metrics are never worth stopping the beat
            pass

        if seat is None:
            if not state.get("no_seat_reported"):
                managers = [m for m in team.members()
                            if m.get("manager") and m.get("status") != "left" and m.get("kind") != "human"]
                why = ("{} managers and no seat configured".format(len(managers))
                       if managers else "no manager")
                self._append_system(team, "manager_formalize_unresolved",
                                    "manager_formalize_nudge: {} to nudge in {}; "
                                    "set config.manager_formalize_nudge.seat".format(why, team.name),
                                    ["all"], {"seat": None})
                state["no_seat_reported"] = True
            return
        state.pop("no_seat_reported", None)
        if not (open_items or unassigned or unclaimed or unread):
            return  # nothing remains pending: metrics only, wake nobody
        last_seq = int(state.get("last_seq") or 0)
        if last_seq and cursor < last_seq:
            return  # the previous formalize nudge is still pending unread: never stack
        text = _nudge.manager_formalize_text(team.name, interval, len(open_items),
                                             len(unassigned), len(unclaimed))
        written = self._append_system(team, "manager_formalize_nudge", text, [seat],
                                      {"seat": seat, "open": len(open_items),
                                       "unassigned": len(unassigned),
                                       "unclaimed": len(unclaimed), "unread": unread})
        if written is not None:
            state["last_seq"] = int(written)

    def _nudge_offbook_work(self, team: TeamState) -> None:
        """Tell a seat that has been active with no work item for a while.

        Every other nudge iterates items, so a seat doing something that is
        not an item is invisible to all of them: no quiet nudge (it needs a
        claimed item), no idle nudge (it is not idle), no assignment gap
        (nothing is assigned). What the daemon can see is the pane plus the
        board: not idle, or posted recently, with no item held. That is either
        real work the tracker is missing or a side errand the team should hear
        about -- both need one line from the seat, which is what the nudge asks.

        The clock accumulates active time instead of remembering a start:
        an agent goes idle between turns, and a turn boundary must pause the
        clock, not restart it. Only an idle gap longer than
        ``OFFBOOK_IDLE_GRACE_S`` resets it, and one tick can add at most
        ``OFFBOOK_TICK_CAP_S`` so a daemon pause is not counted as work.
        """
        from herdr_team import work as _work

        items = self._load_work(team)
        now_ms = self.now_ms()
        held: set = set()
        for item in _work.sorted_items(items):
            if item.owner and item.status in (_work.STATUS_ASSIGNED, _work.STATUS_IN_PROGRESS,
                                              _work.STATUS_BLOCKED, _work.STATUS_CHANGES):
                held.add(str(item.owner))
        # A seat that posted recently is active even between turns.
        posted: Dict[str, float] = {}
        try:
            records = store.BoardStore(team.paths).read(last=200, include_retracted=False)
        except Exception:  # noqa: BLE001 - a board read must not stop the nudge
            records = []
        for record in records:
            author = record.get("from")
            stamp = _parse_iso(record.get("ts"))
            if not isinstance(author, str) or stamp is None or author in ("human", "system"):
                continue
            posted[author] = max(posted.get(author, 0.0), stamp)
        wall = self.wall_clock()
        for member in team.members():
            name = str(member.get("name"))
            if member.get("kind") == "human" or member.get("status") != "active":
                continue
            terminal_id = member.get("terminal_id")
            agent = self.agents.get(terminal_id) if terminal_id else None
            if not agent:
                continue
            key = "{}|{}".format(team.name, name)
            if name in held:
                self.offbook_active_ms.pop(key, None)
                self.offbook_last_ms.pop(key, None)
                self.offbook_last_busy_ms.pop(key, None)
                continue
            status = str(agent.get("agent_status") or "").lower()
            busy = status not in ("idle", "done")
            if not busy and wall - posted.get(name, 0.0) <= OFFBOOK_ACTIVITY_WINDOW_S:
                busy = True
            last = self.offbook_last_ms.get(key, now_ms)
            elapsed = min(max(0.0, now_ms - last), OFFBOOK_TICK_CAP_S * 1000.0)
            self.offbook_last_ms[key] = now_ms
            if busy:
                self.offbook_active_ms[key] = self.offbook_active_ms.get(key, 0.0) + elapsed
                self.offbook_last_busy_ms[key] = now_ms
            else:
                last_busy = self.offbook_last_busy_ms.get(key)
                if last_busy is None or now_ms - last_busy > OFFBOOK_IDLE_GRACE_S * 1000.0:
                    self.offbook_active_ms[key] = 0.0
            active = self.offbook_active_ms.get(key, 0.0)
            if active < OFFBOOK_AFTER_S * 1000.0:
                continue
            last_nudge = self.offbook_nudged.get(key)
            if last_nudge is not None and now_ms - last_nudge < OFFBOOK_REWAKE_S * 1000.0:
                continue
            text = ("WORK NUDGE (off-book): you are active but hold no work item.\n"
                    "Real work? Open it: herdr-synapse --team {t} work add \"...\"\n"
                    "or claim it: herdr-synapse --team {t} work claim <W-ID>\n"
                    "Side errand? Post one line: herdr-synapse --team {t} post --kind note \"...\"\n"
                    "Need a teammate? Post to them -- do not wait for them to notice.").format(t=team.name)
            written = self._append_system(team, "work_offbook", text, [name],
                                          {"member": name, "minutes": int(active / 60000)})
            if written is not None:
                self.offbook_nudged[key] = now_ms

    def _offbook_seats(self, team: TeamState) -> List[str]:
        """Seats tracked as active-with-no-item past the threshold, as ``name (Nm)``."""
        prefix = team.name + "|"
        out: List[str] = []
        for key, active in sorted(self.offbook_active_ms.items()):
            if not key.startswith(prefix) or active < OFFBOOK_AFTER_S * 1000.0:
                continue
            out.append("{} ({}m)".format(key[len(prefix):], int(active / 60000)))
        return out

    def _backlog_seats(self, team: TeamState) -> List[str]:
        """Seats with a backlog over the threshold: ``name: N unread, oldest Xh``.

        A count alone says a seat is behind; the age says whether it is a burst
        it will drain or a day it has stopped reading. One bounded board read
        serves every member, like the asks read next to it.
        """
        try:
            records = store.BoardStore(team.paths).read(last=400, include_retracted=False)
        except Exception:  # noqa: BLE001 - a board read must not stop the sweep
            return []
        wall = self.wall_clock()
        out: List[str] = []
        for member in team.members():
            name = str(member.get("name"))
            if member.get("kind") == "human" or member.get("status") == "left":
                continue
            cursor, seen = read_cursor_state(team.paths, name)
            unread = [r for r in records
                      if isinstance(r.get("seq"), int) and r["seq"] > cursor and r["seq"] not in seen
                      and store.is_member_mail(r, name) and self._counts_for_nudges(r)]
            if len(unread) < BACKLOG_SWEEP_AFTER:
                continue
            stamps = [s for s in (_parse_iso(r.get("ts")) for r in unread) if s is not None]
            oldest = _short_age(wall - min(stamps)) if stamps else "?"
            out.append("{}: {} unread, oldest {}".format(name, len(unread), oldest))
        return out

    def _nudge_merge_slot_for_team(self, team: TeamState) -> None:
        """Tier 4a — Check merge slot for git team and nudge if needed."""
        from herdr_team import work_store as WS
        from herdr_team import roster as _roster
        
        if team.name != "git":
            return  # Only for git team
        
        mode = WS.get_mode(team)
        if mode == WS.MODE_JSON:
            return
        
        store = WS.get_store(team)
        if not isinstance(store, WS.BeadsWorkStore):
            return
        
        if not store.available(team):
            return
        
        status = store.merge_slot_status(team)
        
        if not status["available"]:
            # Slot is held — nudge the holder
            holder = status.get("holder", "unknown")
            # Try to find the holder's pane
            try:
                pane_id = self._find_pane_for_member(team.name, holder)
                if pane_id:
                    self.log("merge_slot: {} holding slot for {} (pane: {}) — nudging".format(
                        holder, team.name, pane_id))
            except Exception:
                pass
        
        if status["available"]:
            # Slot is free — check if there are ready git items to assign
            try:
                ready = store.ready(team)
                if ready:
                    self.log("merge_slot: slot free, {} ready git items available".format(len(ready)))
            except Exception:
                pass

    def _find_pane_for_member(self, team_name: str, member_name: str) -> Optional[str]:
        """Find the pane ID for a member in a team."""
        try:
            from herdr_team import roster as _roster
            # This is a simple lookup — in practice, we'd query the roster
            # For now, return None (log only)
            return None
        except Exception:
            return None

    def gate_tick(self) -> None:
        """Tier 4d — evaluate async gates for beads teams on a 5-minute cadence.

        A gate that clears makes its bead ready; the next manager nudge then
        tells the owner to claim it.  Gate checks are read-mostly (only resolved
        gates are closed), so a failure never blocks the rest of the tick.
        """
        import time as _time

        now = _time.monotonic()
        last = getattr(self, "_last_gate_check_s", None)
        if last is not None and now - last < 300:
            return
        self._last_gate_check_s = now
        from herdr_team import work_store as WS
        import herdr_team.tier4 as T4

        for team in list(self.teams.values()):
            try:
                if not WS.is_beads_mode(WS.get_mode(team)):
                    continue
                # Only ask bd to evaluate gates when there are open gates: a
                # bare `bd gate check` probes GitHub and can block for a minute.
                open_gates = T4.gate_list(team)
                if not open_gates.get("available") or not open_gates.get("gates"):
                    continue
                result = T4.gate_check(team)
                if not result.get("success"):
                    self.log("gate check for {} failed: {}".format(team.name, result.get("error")))
            except Exception as err:  # noqa: BLE001 - one bad team must not stop the tick
                self.log("gate check for {} failed: {}".format(team.name, err))

    def verify_tick(self) -> None:
        """Tier 4 Parallel Mode — verify beads vs JSON for all teams."""
        now = self.now_ms()
        if self.last_verify_ms is not None and now - self.last_verify_ms < self.verify_interval_ms:
            return
        self.last_verify_ms = now
        
        from herdr_team import work_store as WS
        
        for team in list(self.teams.values()):
            try:
                mode = WS.get_mode(team)
                if mode != WS.MODE_BEADS_TIER4_PARALLEL:
                    continue
                store = WS.get_store(team)
                if not isinstance(store, WS.Tier4ParallelWorkStore):
                    continue
                # `verify`, `repair_*` and `native_fault` all resolve paths through
                # `work.work_jsonl(team)`, i.e. `team.root`. A `TeamState` carries
                # `.paths`, not `.root`, so handing it the state raised
                # AttributeError inside `verify`'s broad `except`, which returned a
                # zeroed result *before* `_save_verify_state`. The tick therefore
                # looked like it had run, logged nothing (no stale items, no
                # criticals), and never advanced `work.verify.json` -- the ledger
                # stayed at the last manual `work verify` for 64 minutes on
                # 2026-12-06. Every other store call in this file already passes
                # `team.paths`; this one did not.
                result = store.verify(team.paths, verbose=False)
                touched = False
                # A divergence the cache cannot repair is a stall waiting to
                # happen: every display that reads the cache keeps telling a seat
                # it owns finished work (SYNAPSE-STALL-20261205-01/02). Beads is
                # authoritative, so replay the classes the cache cannot fix on its
                # own instead of only logging them.
                #
                # Each reconciler costs one `bd list`, so they are gated on the
                # divergence class they repair rather than run every tick. This
                # is RC-5 for the other three classes: `repair_deps`,
                # `repair_review_by` and `clear_resolved_fault` were reachable
                # only from `sync --pull`, which nothing schedules, so dep and
                # reviewer drift needed a human to run a pull (residual R2 of the
                # 2026-12-05 adversarial review).
                #
                # `verify` reports `stale_items` for review-list drift too, but
                # only `repair_review_by` can fix that: a reviewer change on a
                # *final* row never clears by settling it. Run both, since both
                # cost nothing when the class is clean.
                if result["errors"]:
                    # A verify that could not read the cache is not a clean team.
                    # Before this, a broken run returned a zeroed result and said
                    # nothing, so silence passed for health.
                    self.log("verify: {} reported errors: {}".format(
                        team.name, "; ".join(str(e) for e in result["errors"][:4])))
                if result.get("stale_items"):
                    repaired = store.repair_terminal(team.paths)
                    if repaired:
                        touched = True
                        self.log("verify: {} repaired {} terminal row(s) from beads: {}".format(
                            team.name, len(repaired), ", ".join(repaired[:8])))
                    reviewed = store.repair_review_by(team.paths)
                    if reviewed:
                        touched = True
                        self.log("verify: {} aligned {} reviewer list(s) to beads: {}".format(
                            team.name, len(reviewed), ", ".join(reviewed[:8])))
                if any(d.get("type") == "deps_mismatch" for d in result.get("divergences", [])):
                    aligned = store.repair_deps(team.paths)
                    if aligned:
                        touched = True
                        self.log("verify: {} aligned {} dep set(s) to beads: {}".format(
                            team.name, len(aligned), ", ".join(aligned[:8])))
                if any(d.get("type") == "assignee_mismatch" for d in result.get("divergences", [])):
                    adopted = store.repair_status_owner(team.paths)
                    if adopted:
                        touched = True
                        self.log("verify: {} adopted status/owner for {} row(s) from beads: {}".format(
                            team.name, len(adopted), ", ".join(adopted[:8])))
                # A recorded CC-01 fault keeps `cache_fresh` false for the life of
                # the team unless a full rebuild runs; clear it when the row it
                # names now resolves the way the write path resolves it.
                if WS.native_fault(team.paths):
                    cleared = store.clear_resolved_fault(team.paths)
                    if cleared:
                        touched = True
                        self.log("verify: {} cleared stale write fault: {}".format(
                            team.name, cleared))
                if result["critical"] > 0:
                    self.log("verify: {} has {} critical divergences".format(
                        team.name, result["critical"]))
                    # A divergence the cache cannot repair is a stall waiting to
                    # happen: every display that reads the cache keeps telling a
                    # seat it owns finished work (SYNAPSE-STALL-20261205-01/02).
                    # Logging it only reached the daemon log, which no seat
                    # reads; the seats read the board. So say it there.
                    if result["divergences"]:
                        divergences_str = "\n".join([
                            "  - {}: beads={}, json={}".format(
                                d.get("w_id", "?"),
                                d.get("beads_status", "?"),
                                d.get("json_status", "MISSING")
                            )
                            for d in result["divergences"][:5]
                        ])
                        self.log("verify divergences for {}:\n{}".format(team.name, divergences_str))
                        self._post_verify_divergence(team, result, now)
                # The run above measured the cache *before* the reconcilers wrote,
                # so persisting it would leave `cache_fresh:false` in the ledger
                # for another whole interval after the cause was repaired. When a
                # reconciler did work, re-measure so the persisted state (and the
                # history line) describe the cache as it now is.
                if touched:
                    result = store.verify(team.paths, verbose=False)
                    self.log("verify: {} re-checked after repair: divergent={}, cache_fresh={}".format(
                        team.name, result["divergent"], result.get("cache_fresh")))
            except Exception as err:  # noqa: BLE001 - one bad team must not stop others
                self.log("verify for {} failed: {}".format(team.name, err))

    def _post_verify_divergence(self, team: TeamState, result: Dict[str, Any], now: float) -> Optional[int]:
        """Announce an unrepaired cache divergence on the board, once per change.

        The tick used to say this only through ``self.log``. That reached the
        daemon log and nobody else, while every seat went on reading the stale
        cache -- which is the whole shape of SYNAPSE-STALL-20261205-01. The
        board is the surface seats actually read, so the divergence has to
        appear there.

        Two rules keep it from becoming the next stall:

        * ``verify`` runs every five minutes, so the post is keyed on the *set*
          of diverged ids. An unchanged set is silent until
          ``VERIFY_NOTICE_REPEAT_MS`` (an hour) has passed; any change -- a row
          repaired or a new one broken -- posts at once.
        * A divergence the reconcilers just repaired is not worth a post. If
          the tick re-measured and came back clean, ``result`` is already the
          clean measurement and this is not reached at all.
        """
        fingerprint = ",".join(sorted(str(d.get("w_id") or "?") for d in result["divergences"]))
        previous = self.verify_notice_state.get(team.name)
        if previous is not None:
            previous_fp, previous_ms = previous
            if previous_fp == fingerprint and now - previous_ms < VERIFY_NOTICE_REPEAT_MS:
                return None
        # Record before posting: a board that is locked or a fanout that fails
        # must not turn into a retry storm on the next tick.
        self.verify_notice_state[team.name] = (fingerprint, now)
        rows = []
        for d in result["divergences"][:5]:
            rows.append("  - {}: beads={} / json={}".format(
                d.get("w_id") or "?",
                d.get("beads_status") or "?",
                d.get("json_status") or "MISSING"))
        more = len(result["divergences"]) - len(rows)
        if more > 0:
            rows.append("  ...and {} more".format(more))
        text = (
            "Work cache diverges from beads for {team}: {critical} critical, "
            "{divergent} total. Beads is authoritative; the cache still shows "
            "the rows below the other way, so a seat reading `list`/`next` may "
            "believe finished work is still open.\n{rows}\n"
            "The daemon repairs the classes it can (terminal rows, deps, "
            "reviewers, a stale write fault). What survives here is the part it "
            "cannot: run `herdr-synapse --team {team} work verify` to see it, "
            "and do not trust a cache-backed answer for these ids."
        ).format(team=team.name, critical=result.get("critical"), divergent=result.get("divergent"),
                 rows="\n".join(rows))
        try:
            # ``all``, not ``human``: the divergence is a cache every seat reads,
            # and a record addressed only to the human is not mail -- it never
            # reaches a member's ``board --new``, unread count, or hook context.
            # That was the original bug wearing a different hat: the notice would
            # have been written and delivered to nobody who could act on it.
            return self._append_system(team, "work_cache_diverged", text, ["all"])
        except Exception as err:  # noqa: BLE001 - a board post must not stop the tick
            self.log("verify: {} could not post divergences: {}".format(team.name, err))
            return None

    def _direct_prompt_fallback(self, team: TeamState, name: str, pending: Pending) -> bool:
        """P0-2/P1-9: last-resort delivery via the direct `herdr agent prompt` CLI.

        The notifier ladder can expire, abandon, or wait forever for a completed
        turn. Before a pending is tombstoned (and the post becomes permanently
        undeliverable), deliver its unread content directly, bypassing every
        gate. Returns True only when the CLI accepted the prompt.
        """
        if pending.kind != "nudge" or not pending.seqs:
            return False
        member = team.member(name)
        if member is None or str(member.get("status") or "") == "left":
            return False
        try:
            wanted = set(int(s) for s in pending.seqs)
            records = store.BoardStore(team.paths).read(last=200, include_retracted=False)
            lines = []
            for record in records:
                if int(record.get("seq") or 0) in wanted:
                    body = str(record.get("text") or "").strip()
                    if body:
                        lines.append(body[:600])
        except Exception as err:  # noqa: BLE001 - a board read must not stop the fallback
            self.log("{}: direct prompt for {} could not read board: {}".format(team.name, name, err))
            return False
        if not lines:
            return False
        text = ("DIRECT DELIVERY FALLBACK: nudges did not land. Run "
                "`herdr-synapse --team {} board --new`, then `ack`, then ACT on the "
                "following. Do not reply to this message.\n".format(team.name)
                + "\n".join(lines[:6]))
        try:
            # The resolved binary, never a bare name: a packaged install has no
            # ``herdr`` on PATH (packaging invariant, tests/test_integration.py).
            argv = [_api.herdr_bin(self.env), "agent", "prompt", name, text[:1800]]
            result = subprocess.run(argv, capture_output=True, text=True, timeout=15,
                                    env=_api.child_env(self.env))
            ok = result.returncode == 0
        except Exception as err:  # noqa: BLE001
            self.log("{}: direct prompt for {} failed: {}".format(team.name, name, err))
            return False
        self._append_system(team, "direct_prompt", "delivered {} unread post(s) to {} directly".format(
            len(lines), name), ["human"], {"seqs": list(pending.seqs), "member": name, "ok": ok})
        self.log("{}: direct prompt fallback for {} ({})".format(team.name, name, "ok" if ok else "refused"))
        return ok

    def _finish_pending(self, team: TeamState, name: str, pending: Pending, event: str, text: str) -> None:
        if name in team.pending:
            del team.pending[name]
        if pending.attempt_id:
            team.ledger.record_outcome(pending.attempt_id, False, None)
        if pending.kind == "nudge" and event in ("expired", "abandoned") and pending.seqs:
            team.ledger.record_terminal(name, pending.seqs, event)
            team.delivery_terminal.setdefault(name, set()).update(pending.seqs)
        # When a member did not reply after repeated messages, tell the requesting
        # agent(s) to try alternative delivery methods instead of just giving up.
        repeated_failure = (pending.kind == "nudge" and event in ("expired", "abandoned") and bool(pending.seqs))
        if repeated_failure:
            # P0-2: try the direct channel BEFORE writing the terminal tombstone.
            # Otherwise a nudge that never landed is suppressed forever, and the
            # note below only asks a human to do what the daemon can do itself.
            if self._direct_prompt_fallback(team, name, pending):
                text = "{}. Delivered directly via herdr agent prompt after nudges failed.".format(text)
            else:
                text = "{}. {} did not reply after repeated messages; try reaching them via 'send message' or 'herdr agent prompt cli'.".format(
                    text, name)
        recipients = ["human"]
        if repeated_failure:
            for author in (pending.authors or ()):
                if author and author not in ("human", "system") and author not in recipients:
                    recipients.append(author)
        self._append_system(team, event, text, recipients, {"seqs": list(pending.seqs), "member": name})
        self.enqueue_toast(team.name, pending.seqs, "herdr-synapse {}: {}".format(team.name, event), text, "none", kind="outcome")
        self.log("{}: {} {}".format(team.name, event, text))
        self.who_dirty = True

    def _member_idle(self, team: TeamState, member: Dict[str, Any]) -> bool:
        """Is this member sitting in its pane with nothing running?

        The daemon knows two things: what Herdr reports about the agent (idle,
        working, blocked, done) and what the tracker says it holds. A member that
        Herdr calls idle and that holds work nobody can move is waiting around.
        """
        if member.get("kind") == "human" or member.get("status") != "active":
            return False
        terminal_id = member.get("terminal_id")
        agent = self.agents.get(terminal_id) if terminal_id else None
        if not agent:
            return False
        status = str(agent.get("agent_status") or "").lower()
        return status in ("idle", "done")

    def _ref_resolver(self, team: TeamState):
        """Live read-only resolver for cross-team refs, one read per team (W-147).

        A ref stores where the other item lives, never its status (ADR-X-03).
        In beads mode the same authoritative loader the manager already uses is
        reused (it caches for 120 s); otherwise the JSON log is read directly.
        """
        from herdr_team import work as _work
        from herdr_team import work_store as _ws
        cache: Dict[str, Dict[str, Any]] = {}

        def resolve(team_name: str, item_id: str) -> Optional[Any]:
            if team_name not in cache:
                try:
                    other = team.paths.session_paths.team(team_name)
                    if _ws.is_beads_mode(_ws.get_mode(other)):
                        cache[team_name] = _ws.load_beads_for_nudges(other)
                    else:
                        cache[team_name] = _work.load(other)
                except Exception:  # noqa: BLE001 - an unreadable team is not a satisfied ref
                    cache[team_name] = {}
            return cache[team_name].get(item_id)
        return resolve

    def _waiting_on(self, item: Any, items: Dict[str, Any], manager: Optional[str]) -> Optional[str]:
        """Who this item is waiting on, when the answer is a person."""
        from herdr_team import work as _work

        if item.status == _work.STATUS_BLOCKED:
            return str(item.requester or manager or "human")
        if item.status == _work.STATUS_IN_REVIEW:
            for reviewer in item.review_by:
                if reviewer != "human":
                    return str(reviewer)
            return str(manager or "human")
        # An in_progress/assigned item with a named reviewer is NOT waiting on
        # that reviewer yet: the owner has not settled it, so it is still the
        # owner's to finish. Treating it as "waits on the reviewer" told the
        # owner to ping the reviewer instead of settling, and W-425 sat
        # in_progress for hours while its owner posted progress notes
        # (2026-12-05). The owner is the actor here; only a settled item
        # (in_review) waits on a reviewer.
        if item.status == _work.STATUS_ASSIGNED and item.attempt is None:
            return str(manager or "human")
        return None

    def _recently_asked(self, team: TeamState, name: str, people: Sequence[str], now: float) -> bool:
        """Has this seat already asked these people, recently?

        The idle nudge exists to make an idle seat ask. A seat that asked and
        is waiting for the answer does not need the same words again: the
        manager's sweep names it as idle every five minutes, and the answer
        wakes it. Repeating the nudge only fills the board with the same
        question twice.
        """
        if not people:
            return False
        try:
            records = store.BoardStore(team.paths).read(last=400, include_retracted=False)
        except Exception:  # noqa: BLE001 - a board read must not stop the nudge
            return False
        cutoff = now - IDLE_ASKED_WINDOW_S
        for record in records:
            if record.get("from") != name:
                continue
            if not any(p in (record.get("to") or []) for p in people):
                continue
            if record.get("kind") not in ("request", "question", "note", "answer"):
                continue
            stamp = _parse_iso(record.get("ts"))
            if stamp is None or stamp >= cutoff:
                return True
        return False


    def _nudge_manager_sweep_for_team(self, team: TeamState) -> None:
        """The manager's periodic sweep: idle seats, unassigned work, verdicts, asks.

        One record every ``MANAGER_SWEEP_INTERVAL_TICKS`` that names what the team
        is waiting on and who is waiting: the seats that are idle, the items nobody
        owns, the verdicts nobody has given, and the asks still open. The manager
        assigns, nudges and clears; the daemon only reports.
        """
        from herdr_team import asks as _asks
        from herdr_team import peer_asks as _peer_asks
        from herdr_team import work as _work

        managers = team.manager_names()
        manager = managers[0] if managers else None
        if not managers:
            return
        items = self._load_work(team)
        if not items:
            return
        now = self.now_ms()
        lead = self._leader_name(team)
        idle: List[str] = []
        for member in team.members():
            if not self._member_idle(team, member):
                continue
            name = str(member.get("name"))
            # What the seat still holds, not what it ever held: a closed item is
            # not work in flight, and saying otherwise makes the manager think a
            # seat is busy when it is free.
            held = [i.id for i in _work.sorted_items(items)
                    if i.owner == name and i.status not in _work.FINAL]
            idle.append("{} ({})".format(name, ", ".join(held) if held else "holds nothing"))
        # Routing and approvals are the manager's lane: assign, re-assign, give the
        # verdict, nudge an owner who has gone quiet. The lead's lane (rulings,
        # plans, the complex execution) is not the manager's to move.
        pending = self._pending_items(items, self.wall_clock(), team=team)
        mine = [row for row in pending if row[3] == "manager"]
        # An item whose owner is also its reviewer can never be closed: a seat never
        # reviews its own work. Reassigning the item can create that shape.
        unreviewable = [i for i in _work.sorted_items(items)
                        if i.owner and i.owner in (i.review_by or []) and i.status not in _work.FINAL]
        # The standing split puts approvals with the manager. An item that names the
        # lead as its reviewer is an approval sitting in the wrong lane: the manager
        # re-points it rather than handing the lead a management duty.
        misrouted = [i for i in _work.sorted_items(items)
                     if i.status == _work.STATUS_IN_REVIEW and lead and lead in (i.review_by or [])
                     and not any(name in (i.review_by or []) for name in managers) and i.owner not in managers]
        try:
            open_asks = _asks.pending(team.paths, _asks.dismissed(team.paths))
        except Exception:  # noqa: BLE001 - an asks read must not stop the sweep
            open_asks = []
        try:
            peer_asks_open = _peer_asks.pending(team.paths)
        except Exception:  # noqa: BLE001 - a peer-asks read must not stop the sweep
            peer_asks_open = []
        offbook = self._offbook_seats(team)
        backlog = self._backlog_seats(team)
        if not (idle or mine or open_asks or peer_asks_open or offbook or backlog or unreviewable or misrouted):
            return
        lines: List[str] = []
        # Count actionable items for the header (excluding idle seats which are informational)
        actionable_count = 0
        if idle:
            # What this line carries is the idle seats and what each still holds.
            # Nothing here measured a request, so it must not claim one: these
            # seats are listed because they are idle, not because they asked.
            # Only suggest "work assign" when there is actually ready work to assign.
            has_ready_work = any(row[3] == "manager" and row[1] == "ready and nobody owns it" for row in mine)
            if has_ready_work:
                lines.append("- idle seats (and what each still holds): {} "
                             "(give them work: work assign <W-ID> <member>)".format("; ".join(idle)))
            else:
                lines.append("- idle seats (and what each still holds): {} "
                             "(no ready work to assign)".format("; ".join(idle)))
        for item, why, action, _lane in mine:
            lines.append("- {} ({}): {} -> {}".format(item.id, item.status, why, action))
            actionable_count += 1
        if unreviewable:
            lines.append("- nobody may review these (the owner is the reviewer): {} "
                         "(re-point the verdict: work update <W-ID> --review-by <seat>)".format(
                             ", ".join(i.id for i in unreviewable)))
            actionable_count += len(unreviewable)
        if misrouted:
            lines.append("- these name the lead as reviewer, and an approval is the manager's: {} "
                         "(re-point them: work update <W-ID> --review-by {})".format(
                             ", ".join(i.id for i in misrouted), manager))
            actionable_count += len(misrouted)
        if open_asks:
            # Name the asks, not just their number: the manager takes them over and
            # answers them, so the operator is not the only one who can close them.
            named = ", ".join("#{} from {}".format(a.get("seq"), a.get("from")) for a in open_asks[:6])
            lines.append("- asks still open for the operator: {} (take them over and answer them; "
                         "the operator is the escalator, not the queue)".format(named))
            actionable_count += len(open_asks)
        if peer_asks_open:
            # The unread ladder covers "not read"; these were read and not
            # answered, which used to be nobody's state.
            named = ", ".join("#{} from {} to {}".format(
                a.get("seq"), a.get("from"),
                ", ".join(_peer_asks.targets(a)) or (a.get("to_role") or "the team"))
                for a in peer_asks_open[:6])
            lines.append("- peer asks unanswered: {} (answer them or re-route them; the sender is waiting)"
                         .format(named))
            actionable_count += len(peer_asks_open)
        if offbook:
            lines.append("- seats working with no work item: {} (ask what it is; route it or have them "
                         "open an item)".format(", ".join(offbook)))
            actionable_count += len(offbook)
        if backlog:
            lines.append("- backlog: {} (read it, or say why it waits)".format(", ".join(backlog)))
            actionable_count += len(backlog)
        header = ("MANAGER SWEEP: {n} thing(s) need routing or a verdict -- that is your lane. The lead is "
                  "{lead}: it decides, rules and plans; you do not need to ask it to move anything.").format(
                      n=actionable_count, lead=lead or "the manager")
        # One manager acts on a sweep: two managers reading the same record is the
        # diffuse responsibility this nudge exists to end. The lead takes it when
        # the team has one, else the first manager; the text says the same.
        sweep_to = lead or manager
        instruction = ("Your instruction: 1) read your team's board; "
                       "2) sync the state across the agents -- everything in flight and in motion, "
                       "zero stalls: nobody waiting on an item without someone driving it; "
                       "3) unblock anything blocked, make a solution path, and drive the entire team "
                       "to completion on all open items: formalize them into beads and work items via "
                       "/coordinate-work, and make sure they are all assigned, claimed and driven; "
                       "4) use /coordinate-work (or @coordinate-work) to formalize coordination work not yet "
                       "formalized, and adapt the existing order of work; "
                       "5) every synapse team can decide every decision requiring higher authority via the "
                       "standing standard: do the recommended solution path with adversarial safety verification "
                       "by stakeholders and one other manager or lead -- resolve any open decision, item or "
                       "authorization this way.")
        footer = "Detail: `herdr-synapse --team {} work list --json`; seats: `herdr-synapse --team {} who`. {}".format(
            team.name, team.name, instruction)
        text = header + "\n" + "\n".join(lines) + "\n" + footer
        # The signature is what says "the same words again say nothing". It has to
        # cover EVERYTHING the words say: the counts, the ids, the names, and the
        # reasons. A signature that carries only the counts and the ids drops a
        # changed reason -- "quiet for 14 h" becoming "quiet for 15 h", or a quiet
        # owner whose dependency has since finished -- and the manager never sees
        # the newer truth, because the sweep is deduped away as unchanged.
        # FIXED: Stabilize signature - include "why" but normalize volatile "quiet for X h"
        # strings into 6-hour buckets so minor time changes don't cause churn, while
        # significant changes (e.g., 3h -> 9h) still produce a new signature.
        def _stable_why(why: str) -> str:
            import re
            # Match "quiet for X h" or "quiet for X.Y h" and bucket into 6-hour ranges
            m = re.search(r"quiet for ([\d.]+) h", why)
            if m:
                hours = float(m.group(1))
                bucket = int(hours // 6) * 6
                return re.sub(r"quiet for [\d.]+ h", f"quiet for {bucket}+ h", why)
            return why
        stable_whys = [_stable_why(why) for _i, why, _a, _l in mine]
        signature = ["|".join([
            "idle=" + ",".join(idle),
            "work=" + "|".join(i.id for i, _w, _a, _l in mine),
            "why=" + "|".join(stable_whys),
            "unreviewable=" + ",".join(i.id for i in unreviewable),
            "misrouted=" + ",".join(i.id for i in misrouted),
            "asks=" + ",".join(str(a.get("seq")) for a in open_asks),
            "peer=" + ",".join(str(a.get("seq")) for a in peer_asks_open),
            "offbook=" + ",".join(offbook),
            "backlog=" + ",".join(backlog),
        ])]
        self._emit_manager_nudge(team, sweep_to, "manager_sweep", text,
                                 {"work": {"ids": [i.id for i, _w, _a, _l in mine] +
                                                 [i.id for i in unreviewable] +
                                                 [i.id for i in misrouted],
                                           "op": "sweep"}}, now, signature=signature)

    def _nudge_lead_for_assignment_gaps(self, team: TeamState) -> None:
        """Tell the lead about the items nothing is moving: unowned, or owned but never started.

        The manager routes, but the lead is the one who decides what gets picked
        up and by whom, so the gap is reported to the lead. Deduped on the exact
        gap: an unchanged gap says nothing twice, and a new item is news even if
        the last nudge is unread (2026-12-02).
        """
        from herdr_team import work as _work

        lead = self._leader_name(team)
        if not lead:
            return
        items = self._load_work(team)
        if not items:
            return
        unowned: List[Any] = []
        unclaimed: List[Any] = []
        for item in _work.sorted_items(items):
            if item.status == _work.STATUS_OPEN and _work.is_ready(item, items):
                unowned.append(item)
            elif item.status == _work.STATUS_ASSIGNED and item.attempt is None:
                if item.owner and _work.is_ready(item, items):
                    unclaimed.append(item)
        if not unowned and not unclaimed:
            return
        lines: List[str] = []
        if unowned:
            lines.append("{} ready but unassigned: {}".format(
                len(unowned), ", ".join(i.id for i in unowned)))
        if unclaimed:
            lines.append("{} assigned but never claimed: {}".format(
                len(unclaimed), ", ".join("{} ({})".format(i.id, i.owner) for i in unclaimed)))
        text = ("LEAD ASSIGNMENT GAPS: nothing is moving these items.\n{lines}\n"
                "Assign: herdr-synapse --team {t} work assign <W-ID> <member>\n"
                "The owner claims its own: herdr-synapse --team {t} work claim <W-ID>").format(
                    lines="\n".join(lines), t=team.name)
        ids = [i.id for i in unowned] + [i.id for i in unclaimed]
        self._emit_manager_nudge(
            team, lead, "leader_assignment_gaps", text,
            {"work": {"ids": ids, "op": "assign_gaps"}}, self.now_ms(),
            signature=["{}:{}".format(i.id, i.status) for i in unowned + unclaimed])

    def _nudge_leader_for_team(self, team: TeamState) -> None:
        """Send the team's lead the pending items that are its to decide.

        The lead is in charge of high-level analysis, decisions, planning and the
        complex execution: the item that needs a ruling, a decision, a plan, or the
        lead itself. The item that needs ROUTING or an APPROVAL is the manager's
        (assign, re-assign, give the verdict, nudge an owner) and the lead is told
        how many there are without being asked to move them. This is a report, not
        an assignment -- it names what waits and what to run, and the lead decides.
        """
        from herdr_team import work as _work

        lead = self._leader_name(team)
        if not lead:
            return
        items = self._load_work(team)
        if not items:
            return
        now = self.now_ms()
        # The quiet rule compares an item's last change (wall time) with the wall
        # clock: the daemon's own clock is monotonic, so it cannot be compared with
        # a stored timestamp at all.
        pending = self._pending_items(items, self.wall_clock(), team=team)
        if not pending:
            return
        mine = [row for row in pending if row[3] == "lead"]
        theirs = [row for row in pending if row[3] != "lead"]
        if not mine:
            return
        ids = [item.id for item, _why, _action, _lane in mine]
        signature = ["{}:{}:{}".format(item.id, item.status, why) for item, why, _action, _lane in mine]
        lines = ["- {} ({}): {} -> {}".format(item.id, item.status, why, action)
                 for item, why, action, _lane in mine]
        header = ("LEAD PENDING: {} item(s) need a decision, a plan, or the lead itself. Resolve each "
                  "one, or take it and give it a solution path. Routing and approvals are the "
                  "manager's, not yours. Prefix every command with "
                  "`herdr-synapse --team {} `.".format(len(mine), team.name))
        footer = "Full list: `herdr-synapse --team {} work list --json`.".format(team.name)
        if theirs:
            footer += (" The manager has {} more ({}); those are routing and approvals, and you do "
                       "not need to move them.".format(len(theirs), ", ".join(i.id for i, _w, _a, _l in theirs)))
        # Keep as many lines as fit: a digest that says one item and hides nineteen
        # is not the pending list, it is a sample of it.
        kept: List[str] = []
        used = len(header) + len(footer) + 2
        for line in lines:
            if used + len(line) + 1 > 1900 and kept:
                break
            kept.append(line)
            used += len(line) + 1
        dropped = len(lines) - len(kept)
        if dropped:
            kept.append("- and {} more (see the full list below)".format(dropped))
        text = header + "\n" + "\n".join(kept) + "\n" + footer
        self._emit_manager_nudge(team, lead, "leader_pending", text,
                                 {"work": {"ids": ids, "op": "pending"}}, now,
                                 signature=signature)

    def _emit_manager_nudge(self, team: TeamState, target: Any, event: str, text: str,
                            extra: Dict[str, Any], now: float,
                            signature: Optional[Sequence[str]] = None) -> Optional[int]:
        """Append one board record for ``target`` -- or one for each of several targets.

        ``target`` is a name or a list of names: a team with co-managers wakes
        every one of them, each with its own dedup mark, so one of them reading
        and acting does not silence the nudge for the others. Returns the first
        board seq written, or ``None`` when nothing was written for anyone.
        """
        targets = [target] if isinstance(target, str) else [str(name) for name in target]
        seqs = [self._emit_manager_nudge_one(team, name, event, text, extra, now, signature)
                for name in targets]
        return next((seq for seq in seqs if seq is not None), None)

    def _emit_manager_nudge_one(self, team: TeamState, target: str, event: str, text: str,
                                extra: Dict[str, Any], now: float,
                                signature: Optional[Sequence[str]] = None) -> Optional[int]:
        """Append one board record for ``target``, but only when it would say something new.

        Returns the board seq of the record written, or ``None`` when nothing was written
        (no such member, deduped, unread, or refused). A caller that also has a direct
        voice uses ``None`` to know the gated board path is not carrying a fresh record.

        Three rules keep the board readable. A record is written when the target has work it
        was NOT told about (the set grew), or when its last word is older than the re-wake
        interval (the nudge ladder itself gives up after ``RENUDGE_AFTER_S``). A set that
        only shrank -- the target claimed what it was told -- needs no new record: the
        items left are the ones the last record already named, and a record for them would
        say nothing new. And a target that has not read its last nudge needs no second
        copy: the same words again say nothing, and the daemon's own nudge ladder keeps
        re-prompting the record it already has.

        ``signature`` is for a digest whose CONTENT can change while its ids stay the
        same: a pending item that moves from blocked to waiting-for-review is a different
        thing to read, even though the id is the same. With a signature, a change in the
        digest counts as news.
        """
        member = team.member(target)
        if member is None or not member.get("terminal_id"):
            return None
        work_extra = extra.get("work") or {}
        ids = [str(i) for i in (work_extra.get("ids") or [])]
        # Keyed by operation too: a member with both a claim and a review waiting has two
        # queues, and one must not overwrite the other's mark.
        key = "{}|{}".format(target, work_extra.get("op") or "")
        state = self.manager_nudge_state.setdefault(team.name, {})
        seen = state.get(key) or {}
        told = set(str(i) for i in (seen.get("ids") or []))
        grew = bool(set(ids) - told)
        changed = False
        if signature is not None:
            previous = seen.get("signature")
            changed = previous is not None and list(previous) != list(signature)
        stale = (now - float(seen.get("at_ms") or 0.0)) >= MANAGER_NUDGE_REWAKE_S
        # ``at_ms`` marks "this target was already told": a nudge with no ids (an idle
        # seat that holds nothing) has no set to grow, so the mark is what says the
        # words were already said.
        if seen.get("at_ms") and not grew and not changed and not stale:
            return None
        # A target that has not read its last nudge needs no second copy: the same words
        # again say nothing new, and the daemon's own nudge ladder keeps re-prompting the
        # record it already has (so nothing is lost by not adding another one).
        last_seq = seen.get("seq")
        if last_seq:
            try:
                cursor = read_cursor_seq(team.paths, target)
            except Exception:  # noqa: BLE001 - a cursor read must not stop the nudge
                cursor = 0
            # An unread digest is not repeated: the same words again say nothing, and
            # the daemon's own nudge ladder keeps re-prompting the record the target
            # already has. But a digest that SAYS SOMETHING NEW is written even when
            # the last one is unread: the ladder re-prompts the last record, so a new
            # item that is not in it would be invisible until the target reads.
            # FIXED: cursor >= last_seq means target HAS read the last nudge (cursor advanced),
            # so we CAN send a new one. cursor < last_seq means target has NOT read it,
            # so don't send duplicate unless content changed (grew or changed).
            if cursor < int(last_seq) and not (grew or changed):
                return None
        seq = self._append_system(team, event, text, to=[target], extra=extra)
        if seq is None:
            # The record was refused: leave the target unmarked so the next tick retries it.
            return None
        state[key] = {"ids": ids, "at_ms": now, "seq": seq,
                      "signature": list(signature) if signature is not None else None}
        self._save_manager_nudge_state(team)
        self.log("{}: nudged {} for {} ({} items)".format(team.name, target, event, len(ids)))
        return seq


    def _direct_nudge_hold(self, team: TeamState, target: str, event: str,
                           now_s: float) -> Tuple[Optional[str], Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """``(reason, member, fresh)``: why a direct nudge to ``target`` must not be typed now.

        ``reason`` is ``None`` when every gate passes. The gates are the ones a human
        ``say`` passes plus the idle-stability hold of the pending path: a direct prompt
        is typed only into an idle, unfocused, stable pane that nothing else is typing
        into, so it can never land mid-turn or on top of a draft or a dialog.
        """
        member = team.member(target)
        if member is None or member.get("kind") == "human":
            return "not an agent member", None, None
        pane_id = member.get("pane_id")
        if not isinstance(pane_id, str) or not member.get("terminal_id"):
            return "no pane or terminal on the roster", member, None
        kind = str(member.get("kind") or "")
        if not (bool(member.get("verified_kind")) or self._kind_trusted(kind)):
            return "kind {} is not trusted".format(kind), member, None
        if target in team.pending:
            return "a gated nudge is already pending", member, None
        if muted_until(read_mute(team.paths), target, now_s) is not None:
            return "muted", member, None
        rt = team.rt(target)
        if rt.in_flight or target in team.say_inflight:
            return "a line is already in flight", member, None
        key = "{}|{}|{}".format(team.name, target, event)
        last = self.direct_nudge_state.get(key)
        if last is not None and now_s - last < MANAGER_NUDGE_REWAKE_S:
            return "sent {:.0f} s ago".format(now_s - last), member, None
        if self.atomic_idle_prompt is False:
            return "agent.prompt_if_idle is unavailable", member, None
        fresh = self.fresh_agent(pane_id)
        if fresh is None:
            self.reconcile_due = True
            return "agent.get found no agent at {}".format(pane_id), member, None
        if not self._same_occupant(member, fresh):
            self.reconcile_due = True
            return "wrong occupant", member, fresh
        if not self._assert_roster_terminal(team, member, fresh):
            return "not the roster terminal", member, fresh
        status = str(fresh.get("agent_status") or "unknown")
        if status not in gate.IDLE_STATUSES:
            return "agent status {}".format(status), member, fresh
        if bool(fresh.get("launch_pending")):
            return "launch pending", member, fresh
        if bool(fresh.get("focused")):
            return "pane focused", member, fresh
        stable = self.stability.get(str(fresh.get("terminal_id")))
        idle_since = stable.idle_since_ms if stable is not None else None
        hold_ms = team.gate_config.done_hold_ms
        if idle_since is None or self.now_ms() - idle_since < hold_ms:
            idle_for = 0.0 if idle_since is None else self.now_ms() - idle_since
            return "idle {:.0f}/{} ms".format(idle_for, hold_ms), member, fresh
        return None, member, fresh

    def _send_direct_nudge(self, team: TeamState, target: str, ids: List[Any],
                           event: str, message: str) -> Optional[str]:
        """Type a short work reminder straight into ``target``'s pane, through the gate.

        Called only when the board path wrote no fresh record this tick (deduped or
        unread), so the direct voice is the reminder for work the owner already has.
        It passes the same gates as a human ``say`` plus the done-hold (``_direct_nudge_hold``)
        and is typed with ``agent.prompt_if_idle``, which Herdr refuses atomically if the pane
        left idle between the check and the keystrokes. Every send is in the ledger as
        ``delivery: direct_nudge`` (not a nudge round trip).

        Returns the hold reason when nothing was typed, ``None`` when the line was sent.
        Never raises: a failed reminder must not stop the manager sweep.
        """
        now_s = time.time()
        try:
            reason, member, fresh = self._direct_nudge_hold(team, target, event, now_s)
        except Exception as err:  # noqa: BLE001 - a gate error holds, never sends
            reason, member, fresh = "gate error: {}".format(err), None, None
        if reason is not None:
            self.log("{}: direct nudge to {} for {} skipped: {}".format(team.name, target, event, reason))
            return reason
        assert member is not None and fresh is not None
        pane_id = str(member.get("pane_id"))
        terminal_id = str(fresh.get("terminal_id") or "")
        kind = str(member.get("kind") or "")
        gate_seq = int(fresh.get("state_change_seq") or 0)
        rt = team.rt(target)
        text = "{}\n\nItem(s): {}".format(message, ", ".join(str(i) for i in ids))
        attempt_id = "direct-{}-{}".format(target, int(now_s * 1000))
        attempt = Attempt(
            id=attempt_id, member=target, kind=kind, seqs=[],
            hook_authority=bool(fresh.get("screen_detection_skipped")), weak_idle=False, focused=False,
            prompt_line_empty=True, gate_ms=0.0, queue_ms=0.0, attempts=1,
            extra={"delivery": "direct_nudge", "event": event, "ids": [str(i) for i in ids],
                   "pane_id": pane_id, "terminal_id": terminal_id, "status_before": str(fresh.get("agent_status") or "")},
        )
        self.direct_nudge_state["{}|{}|{}".format(team.name, target, event)] = now_s
        try:
            team.ledger.record_intent(attempt)
            if self.dry_nudge:
                team.ledger.record_result(attempt_id, RESULT_DRY, {"text": text})
                self.log("{}: DRY direct nudge to {} for {} ({} items)".format(team.name, target, event, len(ids)))
                return None
            t0 = time.monotonic()
            try:
                self.api.request(
                    "agent.prompt_if_idle",
                    {"target": pane_id, "text": text,
                     "expected_terminal_id": terminal_id, "expected_state_change_seq": gate_seq},
                    timeout=SAY_PROMPT_TIMEOUT_S,
                )
            except HerdrTeamError as err:
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                _result, why, detail, ledger_result = self._classify_say_error(rt, err, self.now_ms(), guarded=True, member=target)
                team.ledger.record_result(attempt_id, ledger_result, {"elapsed_ms": elapsed_ms, "code": err.code, "message": err.message})
                self.log("{}: direct nudge to {} for {} refused: {} ({})".format(team.name, target, event, why, detail))
                return why
            self.atomic_idle_prompt = True
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            team.ledger.record_result(attempt_id, RESULT_LANDED_WORKING, {"elapsed_ms": elapsed_ms, "confirmed": False})
            now_ms = self.now_ms()
            rt.last_nudge_ms = now_ms
            self.global_last_nudge_ms = now_ms
            self.log("{}: direct nudge sent to {} for {} ({} items) in {:.0f} ms".format(team.name, target, event, len(ids), elapsed_ms))
            return None
        except Exception as err:  # noqa: BLE001 - best effort, never block the sweep
            self.log("{}: direct nudge error for {}: {}".format(team.name, target, err))
            return "error: {}".format(err)


    def _load_manager_nudge_state(self, team: TeamState) -> None:
        """Resume what was last reported to each member, so a restart does not re-report it.

        Without this the state is only in memory, and every daemon restart re-nudges every
        member for work they were already told about -- the burst that made a member's
        board unreadable on 2026-10-31.
        """
        try:
            doc = store.read_json(team.paths.manager_nudge_state, default=None)
        except (HerdrTeamError, OSError, ValueError):
            doc = None
        if not isinstance(doc, dict):
            return
        state = doc.get("targets")
        if isinstance(state, dict):
            self.manager_nudge_state[team.name] = {str(k): v for k, v in state.items() if isinstance(v, dict)}

    def _save_manager_nudge_state(self, team: TeamState) -> None:
        """Persist the per-member mark so the next daemon start resumes from it."""
        state = self.manager_nudge_state.get(team.name) or {}
        try:
            store.write_json(team.paths.manager_nudge_state, {"v": 1, "targets": state})
        except (HerdrTeamError, OSError, ValueError) as err:
            self.log("{}: manager nudge state not saved: {}".format(team.name, err))

    def _trigger_adversarial_dialogue(self, team: TeamState, item: Any, reviewer: str, owner: str, now: float) -> None:
        """Trigger an adversarial collaborative dialogue for a stuck review.

        Invoked when an item has been awaiting review (in_progress/assigned with review_by)
        for longer than ADVERSARIAL_DIALOGUE_AFTER_S (5 minutes). The dialogue includes the
        owner (proposer), reviewer (challenger), and manager (process owner) to reach a
        disposition that unblocks the review.
        """
        from herdr_team import work as _work

        managers = team.manager_names()
        lead = self._leader_name(team)
        process_owner = next((name for name in managers if name != owner), None) or lead

        if not process_owner:
            self.log("{}: cannot trigger adversarial dialogue for {}: no process owner".format(team.name, item.id))
            return

        # Build the participant list: owner, reviewer, process_owner (deduplicated)
        participants = []
        seen = set()
        for p in (owner, reviewer, process_owner):
            if p and p not in seen and p != "human":
                participants.append(p)
                seen.add(p)

        if len(participants) < 2:
            self.log("{}: cannot trigger adversarial dialogue for {}: need at least 2 participants, got {}".format(
                team.name, item.id, participants))
            return

        # Evidence locator: the work item itself
        evidence_locator = "work:{}:{}".format(team.name, item.id)

        # Build the intake payload for the adversarial-collaborative-dialogue process
        intake = {
            "target": item.id,
            "revision": str(item.updated_at or item.created_at),
            "mode": "targeted",
            "scope": "verification",
            "participants": ",".join(participants),
            "evidence": evidence_locator,
            "budget": "disposition",
            "question": "Item {} has been awaiting review by {} for >5 minutes. Owner {} asserts work is complete. Reviewer must approve, request changes, or escalate.".format(
                item.id, reviewer, owner),
        }

        # The dialogue runs as a slash command inside the participants' agent seats.
        # The plugin ships no ``process`` runner, so this hands each participant the
        # exact invocation rather than spawning a subprocess that would only exit with
        # an argparse usage error. ``_emit_manager_nudge`` keeps the record unique per
        # item, so a stuck review does not re-post this on every tick.
        invocation = (
            "/process:adversarial-collaborative-dialogue"
            " --target {target} --revision {revision} --mode {mode} --scope {scope}"
            " --participants {participants} --evidence {evidence} --budget {budget}"
        ).format(**intake)
        text = ("ADVERSARIAL DIALOGUE: item {} has been awaiting {}'s review for more than {} minutes. "
                "Run this with the other participants to reach a disposition:\n{}\n"
                "Post the FINAL_DISPOSITION on the board when it converges."
                .format(item.id, reviewer, int(ADVERSARIAL_DIALOGUE_AFTER_S // 60), invocation))
        for p in participants:
            self._emit_manager_nudge(team, p, "work_awaiting_review_stalled", text,
                                     {"work": {"ids": [item.id], "op": "adversarial_dialogue"}}, now)

    def tick(self) -> None:
        now = self.now_ms()
        if self.ping_failures >= PING_FAILURES_BEFORE_RECONNECT and not self.reconnect_requested:
            self.reconnect_requested = True
            return
        self._phase("scan_teams", self.scan_teams)
        self._phase("watch_version", lambda: self.watch_version(now))
        self._phase("poll_registry", lambda: self.poll_registry(now))
        if self.stop_requested:
            return
        self._phase("poll_agents", self.poll_agents)
        self._phase("confirm_says", lambda: self.confirm_says(now))
        if self.console_check_due:
            self._phase("console", self._check_console_pane)
        if self.console_reconcile_at_ms is not None and now >= self.console_reconcile_at_ms:
            self._phase("console_reconcile", self._reconcile_console_after_connect)
        if self.reconcile_due or self._reconcile_poll_due(now):
            self._phase("reconcile", self.reconcile)
        # Before the tail, so a scheduled post is ingested and its nudges queued in the same tick.
        self._phase("schedules", lambda: self.run_schedules(now))
        self._phase("verify", self.verify_tick)
        self._phase("gates", self.gate_tick)
        self._phase("tail_boards", self.tail_boards)
        self._phase("consume_jobs", lambda: self.consume_jobs(now))
        self._phase("restarts", lambda: self.advance_restarts(now))
        # After the tail, so a post ingested this tick is already counted, and
        # before the evaluator, so a swept pending is acted on in the same pass.
        self._phase("poll_context", lambda: self.poll_all_context(now))
        self._phase("watch", lambda: self.refresh_watch(now))
        self._phase("canvas_notices", lambda: self.flush_canvas_notices(now))
        self._phase("asks", lambda: self.raise_asks(now))
        self._phase("lead_escalate", lambda: self._escalate_unanswered_lead_questions(now))
        self._phase("operator_unblock", lambda: self.operator_unblock_tick(self.wall_clock()))
        self._phase("mcd_refresh", lambda: self.mcd_refresh_tick(now))
        self._phase("dispositions", lambda: self._expire_dispositions(self.wall_clock()))
        self._phase("sweep_unread", lambda: self.sweep_all_unread(now))
        self._phase("link_receipts", lambda: self.poll_link_receipts(now))
        self._phase("link_outbox", lambda: self.flush_link_outbox(now))
        self._phase("disputes", lambda: self.escalate_disputes(now))
        # After ``asks`` so ``open_asks`` is current; the HTTP runs on the relay's own thread.
        self._phase("remote", lambda: self.remote.tick(self.teams, now))
        self._phase("board_snapshot", lambda: self.snapshot_all_boards(now))
        self._phase("canvas_snapshot", lambda: self.snapshot_all_canvases(now))
        self._phase("session_names", self.poll_session_names)
        self._phase("evaluate_pending", self.evaluate_pending)
        self._phase("manager_nudge", lambda: self.manager_nudge_tick())
        self._phase("manager_formalize", lambda: self.manager_formalize_tick(self.wall_clock()))
        # After ``poll_agents`` so the gating reads this tick's statuses, and
        # before the heartbeat so a completion recorded here is in the pass.
        self._phase("queue", self.queue_tick)
        self._phase("heartbeat", lambda: self.heartbeat_if_due(now))
        self._phase("notifications", self.process_notifications)
        self._phase("who", lambda: self.write_who_if_due(now))

    def _mirror_disposition(self, team: TeamState, rec: Dict[str, Any]) -> None:
        """Mirror a signed disposition to the operator's attention file (W-122).

        The entry is what ``inbox --human`` reads, so the operator sees the
        disposition even when the board cursor is behind. Its expiry is
        ``notified_at + revocation_window_s`` (3600 when unset) and is tracked
        per seq; ``_expire_dispositions`` drains it once.
        """
        disp = rec.get("disposition") if isinstance(rec.get("disposition"), dict) else {}
        seq = rec.get("seq")
        notified = _parse_iso(disp.get("notified_at"))
        notified = float(notified) if notified is not None else time.time()
        try:
            window = float(disp.get("revocation_window_s") or 3600)
        except (TypeError, ValueError):
            window = 3600.0
        expires = notified + window
        entry = {
            "ts": now_iso(), "team": team.name, "seq": seq, "kind": "disposition",
            "signed_by": disp.get("signed_by"),
            "title": "disposition #{} by {}".format(seq, disp.get("signed_by") or "?"),
            "body": str(disp.get("final") or "")[:200],
            "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires)),
        }
        try:
            store.append_line(team.paths.human_attention,
                              json.dumps(entry, ensure_ascii=False).encode("utf-8"), fsync=False)
        except HerdrTeamError as err:
            self.log("{}: human-attention write failed for disposition #{}: {}".format(team.name, seq, err))
            self._append_system(team, "ask_undelivered",
                                "disposition #{} could not be mirrored to the operator's attention file: {}".format(seq, err),
                                ["human"] + list(team.manager_names()))
        if isinstance(seq, int) and not isinstance(seq, bool):
            # The held job: release at ``expires`` unless the operator revokes
            # first; an unread notification extends it ONCE (W-127).
            team.disposition_expiry[seq] = {"expires": expires, "extended": False,
                                            "signed_by": disp.get("signed_by")}
        self.who_dirty = True

    def _operator_read_past(self, team: TeamState, seq: int) -> bool:
        """Has any human reader cursor passed ``seq`` (the disposition's own record)?"""
        try:
            cursors = store.Cursors(team.paths).all()
        except Exception:  # noqa: BLE001 - an unreadable cursor is "not read"
            return False
        return any(doc.get("seq", 0) >= seq for name, doc in cursors.items()
                   if str(name).startswith("human@"))

    def _expire_dispositions(self, now_s: float) -> None:
        """Release (or extend once, or revoke) each held disposition job (W-127).

        A team that disabled the protocol releases nothing: the held jobs stay
        armed (and resume if it is re-enabled). The release record is advisory -
        the action itself remains gated by the seat's grant.

        ``now_s`` is WALL time (see ``operator_unblock_tick``).
        """
        now = float(now_s)
        from herdr_team import operator_unblock_check as _ouc
        for team in list(self.teams.values()):
            if not _ouc.enabled(team):
                continue
            for seq, job in list(team.disposition_expiry.items()):
                if not isinstance(job, dict) or now < float(job.get("expires") or 0):
                    continue
                read = self._operator_read_past(team, seq)
                if not read and not job.get("extended"):
                    job["extended"] = True
                    job["expires"] = now + 3600.0
                    self._append_system(
                        team, "disposition_window_extended",
                        "disposition #{} window extended once: the operator has not read it".format(seq),
                        ["all"])
                    continue
                team.disposition_expiry.pop(seq, None)
                try:
                    self._append_system(
                        team, "disposition_expired",
                        "disposition #{} revocation window elapsed{}; the executing seat may proceed"
                        .format(seq, " (unread by the operator)" if not read else ""),
                        ["human"] + list(team.manager_names()))
                except Exception as err:  # noqa: BLE001 - one record must not stop the tick
                    self.log("{}: disposition expiry record failed for #{}: {}".format(team.name, seq, err))

    def operator_unblock_tick(self, now_s: float) -> None:
        """Report blocked items that have sat with no operator ask (W-121).

        Enabled per team by ``config.operator_unblock.enabled``; the logic and
        its state live in ``herdr_team.operator_unblock_check``. Never acts on
        an item - it appends one system record per item per UTC day.

        ``now_s`` is WALL time: the tick clock is monotonic, and the records it
        compares against carry wall-clock timestamps (caught by the W-129 pilot:
        a monotonic value made every age negative).
        """
        from herdr_team import operator_unblock_check as _ouc

        for team in list(self.teams.values()):
            last = self._operator_unblock_last.get(team.name)
            if last is not None and now_s - last < self.operator_unblock_interval_s:
                continue
            self._operator_unblock_last[team.name] = now_s
            try:
                _ouc.check_team(team, append_system=self._append_system, now=now_s)
            except Exception as err:  # noqa: BLE001 - one team must not stop the rest
                self.counters["phase_errors"] += 1
                self.log("{}: operator_unblock pass failed: {}: {}".format(
                    team.name, type(err).__name__, err))

    def mcd_refresh_tick(self, now_ms: float) -> None:
        """Keep each enabled team's macro graph current on its interval (MCD L4/L5).

        On-demand `mcd register` remains the manual path; this is the automatic
        one, throttled per team. It is a no-op for a team that has not enabled
        it, and one team's failure never stops the rest.
        """
        from herdr_team.mcd import refresh as _refresh

        now = now_ms / 1000.0
        last = getattr(self, "_mcd_last_s", None)
        if last is None:
            last = self._mcd_last_s = {}
        for team in list(self.teams.values()):
            try:
                if not _refresh.enabled(team):
                    continue
                interval = _refresh.interval_s(team)
                if team.name not in last:
                    last[team.name] = now - interval  # the first tick refreshes
                if now - last[team.name] < interval:
                    continue
                last[team.name] = now
                report = _refresh.refresh_team(team.paths, beads_dir=_refresh.config_of(team).get("beads_dir"))
                if report.get("ops"):
                    self.log("{}: mcd refreshed {} operations".format(team.name, report["ops"]))
            except Exception as err:  # noqa: BLE001 - one team must not stop the rest
                self.counters["phase_errors"] += 1
                self.log("{}: mcd refresh failed: {}: {}".format(team.name, type(err).__name__, err))

    def queue_tick(self) -> None:
        """Drain each team's prompt queue: expiry, delivery, ack, retention, webhook.

        One pass per team, ordered so this tick's delivery is acked (or failed)
        on the evidence that already exists, not on evidence the pass itself
        creates: expiry first (a lapsed lease must free the member before
        selection), then delivery, then ack, then aging and retention on their
        own cadences, then the webhook cursor. Each team is guarded on its own:
        one unreadable roster or a locked queue file must not stop the queue
        for the teams after it (``_phase`` only catches once, around the loop).
        """
        for team in list(self.teams.values()):
            try:
                self._queue_team(team)
            except Exception as err:  # noqa: BLE001 - one team's queue must not stop the rest
                self.counters["phase_errors"] += 1
                self.log("{}: queue pass failed: {}: {}".format(team.name, type(err).__name__, err))

    def _queue_team(self, team: TeamState) -> None:
        doc = team.roster or {}
        if not _queue_team_enabled(doc):
            return
        self.queue_delivery.delivery_tick(team, doc)
        self.queue_ack.ack_tick(team, doc)
        self.queue_aging.aging_tick(team, doc)
        self.queue_archive.archive_tick(team, doc)
        since = self.queue_webhook_seq.get(team.name, 0)
        since, _events = self.queue_webhook.notify_transitions(team, doc, since)
        self.queue_webhook_seq[team.name] = since

    def _reconcile_poll_due(self, now: float) -> bool:
        if self.connected_ms is None or now - self.connected_ms > RECONCILE_POLL_BOUND_S * 1000.0:
            return False
        return self.last_reconcile_ms is None or now - self.last_reconcile_ms >= RECONCILE_POLL_S * 1000.0

    def poll_session_names(self) -> None:
        from . import session_names
        if not self.dry_nudge:
            for team in self.teams.values():
                session_names.poll(self, team, time.time())

    # -- version and registry watch ---------------------------------------------------------

    def watch_version(self, now: float) -> None:
        if self.last_version_ms is not None and now - self.last_version_ms < self.version_watch_s * 1000.0:
            return
        self.last_version_ms = now
        current = read_manifest_version()
        if current is None:
            return  # unparseable or missing: ignore
        if current == self.manifest_version:
            self.manifest_seen = None
            return
        if self.manifest_seen == current:
            self.log("manifest version changed {} -> {} (two identical reads); exiting after the current delivery".format(self.manifest_version, current))
            self.request_stop(STOP_MANIFEST_CHANGED)
        else:
            self.manifest_seen = current

    def poll_registry(self, now: float) -> None:
        if self.last_registry_ms is None:
            self.last_registry_ms = now  # first poll one interval after start
            return
        if now - self.last_registry_ms < self.registry_poll_s * 1000.0:
            return
        self.last_registry_ms = now
        try:
            result = self.api.request("plugin.list", {}, timeout=5.0)
        except HerdrTeamError as err:
            self.log("plugin.list failed ({}); keeping state".format(err.code))
            return
        plugins = result.get("plugins") if isinstance(result, dict) else None
        if not isinstance(plugins, list):
            return
        entry = None
        for plugin in plugins:
            if isinstance(plugin, dict) and plugin.get("plugin_id") == PLUGIN_ID:
                entry = plugin
                break
        if entry is None or not entry.get("enabled", True):
            self.log("plugin {} {}; clearing tokens and view, exiting".format(PLUGIN_ID, "missing from the registry" if entry is None else "disabled"))
            self.teardown_projections()
            self.request_stop("plugin disabled")

    def teardown_projections(self) -> None:
        for team in self.teams.values():
            for member in team.members():
                pane_id = member.get("pane_id")
                if isinstance(pane_id, str) and member.get("terminal_id"):
                    self._clear_tokens(pane_id)
        self._clear_watch_stamps(list(self.watch_stamps))
        try:
            self.api.request("agent.view.clear", {"source": "plugin:" + PLUGIN_ID}, timeout=5.0)
        except HerdrTeamError:
            pass

    # -- teams ----------------------------------------------------------------------

    def scan_teams(self, force: bool = False) -> None:
        now = self.now_ms()
        if not force and self.last_teams_scan_ms is not None and now - self.last_teams_scan_ms < 2000.0:
            return
        self.last_teams_scan_ms = now
        names = set(self.session.list_teams())
        for name in list(self.teams):
            if name not in names:
                self.log("team {} gone; dropping state".format(name))
                del self.teams[name]
                self.who_dirty = True
        for name in sorted(names):
            if name in self.teams:
                try:
                    self._reload_roster(self.teams[name])
                except Exception as err:  # noqa: BLE001 - one team's bad file must not stop every team after it
                    # The teams are reloaded in sorted order, so an exception here used to abandon the scan for every
                    # team after this one, on every tick, for as long as the file that caused it stayed in a checkout.
                    self.log("team {}: reload failed: {}: {}".format(name, type(err).__name__, err))
                self._check_swap_stalls(self.teams[name], now)
                continue
            paths = self.session.team(name)
            ensure_team_dirs(paths)
            team = TeamState(name, paths, Ledger(paths))
            self._reload_roster(team)
            self._load_tail_state(team)
            self._load_manager_nudge_state(team)
            self._replay_ledger(team)
            self.teams[name] = team
            self._check_swap_stalls(team, now)
            self.who_dirty = True
            self.log("team {} loaded: {} members, watermark {}".format(name, len(team.members()), team.watermark))

    def _reload_roster(self, team: TeamState) -> None:
        doc = _load_roster_doc(team.paths)
        if doc is not None:
            from herdr_team import swap
            for member in doc.get("members", []):
                name = str(member.get("name"))
                previous = team.member(name) or {}
                if member.get("swap") and ((previous.get("swap") or {}).get("id") != member["swap"].get("id") or previous.get("kind") != member.get("kind")):
                    # Never carry a landed control, probe, or usage observation into a replacement.
                    pending = team.pending.get(name)
                    if pending is not None and pending.kind != "nudge":
                        team.pending.pop(name, None)
                    team.runtime.pop(name, None)
            revision = int(doc.get("revision") or 0)
            repair_result = _workdir.repair_creation_scaffolds(self.layout, team.name) if team.scaffold_repair_revision != revision else []
            if repair_result is not None:
                team.scaffold_repair_revision = revision
            repaired = repair_result or []
            if repaired:
                self.log("team {} repaired generated member scaffolds: {}".format(team.name, ", ".join(repaired)))
            team.roster = doc
            self._reload_gate_config(team)
            self._assign_color_slot(team)
            self._refresh_workdir(team)
            self._watch_artifacts(team)

    def _watch_artifacts(self, team: TeamState) -> None:  # noqa: C901 - one linear gate sequence
        """Post one board record when the team's ``artifacts/`` tree changes.

        This is what makes the folder a shared surface rather than a drop box:
        a file any member writes, or the operator drops in by hand, becomes
        something the whole team can see. The record is a ``system`` record
        addressed to everyone, so it is picked up on the next board read (and
        by Claude on its next prompt) without waking anyone mid-turn.

        The first scan after the daemon sees a folder only seeds the
        fingerprint. Without that a restart would re-announce every file.
        """
        project = _workdir.project_dir_of(team.roster)
        if not project or not _artifacts_watch_enabled(team.roster):
            team.artifacts_seen = None
            team.artifacts_announced = None
            team.artifacts_pending_since_ms = None
            return
        now = self.now_ms()
        if team.artifacts_scanned_ms is not None and now - team.artifacts_scanned_ms < ARTIFACTS_POLL_S * 1000.0:
            return
        team.artifacts_scanned_ms = now
        try:
            current = _workdir.fingerprint_artifacts(project, team.name)
        except OSError as err:
            self.log("{}: cannot read the team artifacts: {}".format(team.name, err))
            return
        previous_scan = team.artifacts_seen
        team.artifacts_seen = current
        if previous_scan is None or team.artifacts_announced is None:
            # First sight of this folder: seed both baselines, announce nothing,
            # so a daemon restart never re-announces a folder full of files.
            team.artifacts_announced = current
            team.artifacts_pending_since_ms = None
            return

        # The diff is against what the board was last told, not the last scan,
        # so deferring an announcement can never lose a change.
        diff = _workdir.diff_artifacts(team.artifacts_announced, current)
        line = _workdir.describe_change(team.name, diff)
        if line is None:
            team.artifacts_pending_since_ms = None
            return
        if team.artifacts_pending_since_ms is None:
            team.artifacts_pending_since_ms = now

        settled = current == previous_scan
        waited_ms = now - team.artifacts_pending_since_ms
        if not settled and waited_ms < ARTIFACTS_MAX_WAIT_S * 1000.0:
            # A tree still being written: wait for it, so one dump is one record.
            return
        if team.artifacts_posted_ms is not None and now - team.artifacts_posted_ms < ARTIFACTS_MIN_INTERVAL_S * 1000.0:
            return

        self.log("{}: {}".format(team.name, line))
        self._append_system(team, "artifacts_changed", line, ["all"], extra={
            "added": len(diff.get("added") or []), "changed": len(diff.get("changed") or []),
            "removed": len(diff.get("removed") or []),
            "root": "{}/{}/artifacts/".format(_workdir.DIR_NAME, team.name),
        })
        team.artifacts_announced = current
        team.artifacts_pending_since_ms = None
        team.artifacts_posted_ms = now

    def snapshot_board(self, team: TeamState, now: float) -> None:
        """Keep ``<project>/.herdr-synapse/<team>/board.md`` current.

        The board is the team's record of what happened and it lived only in
        the plugin's state dir. This mirrors it beside the team's rules and
        per-member instructions, so the folder carries the conversation too.
        Written only when the board actually moved, and at most once per
        ``BOARD_SNAPSHOT_MIN_INTERVAL_S``: it is the whole archive, and a busy
        team moves the watermark many times a minute.
        """
        if not _workdir.project_dir_of(team.roster):
            return
        watermark = team.watermark
        if team.snapshot_seq == watermark:
            return
        if team.snapshot_ms is not None and now - team.snapshot_ms < BOARD_SNAPSHOT_MIN_INTERVAL_S * 1000.0:
            return
        try:
            result = _workdir.render_board_snapshot(self.layout, team.name)
        except Exception as err:  # noqa: BLE001 - F-07: the daemon must outlive one bad file
            self.log("{}: board snapshot failed: {}: {}".format(team.name, type(err).__name__, err))
            team.snapshot_ms = now
            return
        team.snapshot_ms = now
        if result.get("reason"):
            self.log("{}: board snapshot skipped: {}".format(team.name, result["reason"]))
            if result.get("foreign") and team.board_view_announced != result["reason"]:
                # ``board.md`` is a view nothing reads back, never held; a file there without the marker is somebody's
                # own and is left alone, which the operator hears once, with the ``mv`` that ends it.
                posted = self._append_system(team, "document_sync_error", result["reason"], ["human"],
                                             {"document": result["foreign"], "reason": "foreign_view"})
                if posted is not None:
                    team.board_view_announced = result["reason"]
            return
        team.board_view_announced = None
        team.snapshot_seq = watermark
        if result.get("written"):
            self.log("{}: board snapshot updated ({} posts)".format(team.name, result.get("records")))

    def snapshot_all_boards(self, now: float) -> None:
        for name, team in list(self.teams.items()):
            try:
                self.snapshot_board(team, now)
            except Exception as err:  # noqa: BLE001
                self.log("{}: board snapshot failed: {}: {}".format(name, type(err).__name__, err))

    def snapshot_canvas(self, team: TeamState, now: float) -> None:
        """Keep ``<project>/.herdr-synapse/<team>/canvas.md`` and ``canvas.json`` current.

        The canvas was the largest thing a team made that died with its session.
        This is the tick that makes it durable, and it is its own tick rather
        than part of the roster refresh because the canvas moves without the
        roster moving at all.

        Gated on the version actually having moved, because reading the version
        is one cheap tail read while building the listing and the payload folds
        the whole scene. Rate-limited, and wrapped like every other phase: the
        daemon must outlive one bad file, and a mirror that cannot be written is
        never allowed to look like a canvas that cannot be drawn on.
        """
        if not _workdir.project_dir_of(team.roster):
            return
        if team.canvas_snapshot_ms is not None and now - team.canvas_snapshot_ms < CANVAS_SNAPSHOT_MIN_INTERVAL_S * 1000.0:
            return
        try:
            from . import canvas as _canvas
            version = _canvas.current_version(self.layout.team(team.name))
        except Exception as err:  # noqa: BLE001 - F-07: the daemon must outlive one bad file
            self.log("{}: canvas version unreadable: {}: {}".format(team.name, type(err).__name__, err))
            team.canvas_snapshot_ms = now
            return
        if team.canvas_snapshot_version == version:
            return
        try:
            result = _workdir.render_canvas_snapshot(self.layout, team.name)
        except Exception as err:  # noqa: BLE001 - F-07
            self.log("{}: canvas snapshot failed: {}: {}".format(team.name, type(err).__name__, err))
            team.canvas_snapshot_ms = now
            return
        team.canvas_snapshot_ms = now
        # The canvas records are owed the same one report the documents are, whether or not the payload was written:
        # a held ``canvas.json`` is exactly the case the operator must hear about. Boarding it is what spends it.
        inherited = result.get("inherited") or []
        reported = []
        for record in inherited:
            if self._append_system(team, "document_sync_inherited", _inherited_line(record), ["human"],
                                   _inherited_extra(record)) is not None:
                reported.append(record)
        if reported:
            from . import document_sync as _document_sync

            _document_sync.mark_reported(self.layout.team(team.name), reported)
        if result.get("reason"):
            # Once per distinct reason, not every retry: the reason is steady
            # while nothing is drawn on, so the line repeated 4 teams x 6/min.
            if team.canvas_skip_logged != result["reason"]:
                team.canvas_skip_logged = result["reason"]
                self.log("{}: canvas snapshot skipped: {}".format(team.name, result["reason"]))
            self._announce_canvas_mirror(team, result["reason"])
            if not result.get("held_only"):
                return
            # Held, and the hold was reported above: this version is done. The next draw, an import or an operator's
            # ``project render`` looks again; rebuilding the scene every ten seconds would only find it held again.
        else:
            team.canvas_mirror_announced = None
            team.canvas_skip_logged = None
        if len(reported) == len(inherited):
            team.canvas_snapshot_version = version
        for message in result.get("errors") or []:
            self.log("{}: canvas snapshot: {}".format(team.name, message))
        if result.get("written"):
            self.log("{}: canvas snapshot updated ({} elements at v{})".format(
                team.name, result.get("elements"), result.get("version")))
        if result.get("assets_pruned"):
            self.log("{}: canvas assets pruned ({})".format(team.name, ", ".join(result["assets_pruned"])))

    def _announce_canvas_mirror(self, team: TeamState, reason: str) -> None:
        """Say once, on the board, that a regenerated view (``canvas.md`` or ``board.md``) is not being written.

        A view is written over any file carrying this plugin's marker and never over one without it
        (``workdir.write_view``), so the one case to tell the operator about is a file without the marker at a view's
        name: somebody's own file, which stays exactly as it is until they move it. The reason is
        ``ForeignViewError``'s own sentence, which names the file and prints the ``mv`` that resolves it; no
        ``--force`` is offered, because it would not write a view over such a file either. Once per distinct reason,
        so a permanent one does not post every ten seconds, and cleared as soon as a snapshot succeeds. A read-only
        checkout or a full disk is the operator's own machine telling them already, and is only logged.
        """
        if getattr(team, "canvas_mirror_announced", None) == reason:
            return
        if "not written by herdr-synapse" not in reason and "not written by this plugin" not in reason:
            return
        posted = self._append_system(
            team, "document_sync_error", reason, ["human"], {"document": reason, "reason": "foreign_view"})
        if posted is not None:
            team.canvas_mirror_announced = reason

    def snapshot_all_canvases(self, now: float) -> None:
        for name, team in list(self.teams.items()):
            try:
                self.snapshot_canvas(team, now)
            except Exception as err:  # noqa: BLE001
                self.log("{}: canvas snapshot failed: {}: {}".format(name, type(err).__name__, err))

    def _refresh_workdir(self, team: TeamState) -> None:
        """Keep the project mirror current after a roster change.

        Only ever runs once a human has set ``project_dir``, and never fails a
        tick: the folder is a convenience, and the checkout may be read-only,
        on a full disk, or hold a file somebody else wrote.
        """
        if not _workdir.project_dir_of(team.roster):
            return
        # Roster refresh has multiple callers per tick. Scan files once per
        # team per two seconds, never once per pane/event.
        last = getattr(team, "document_scan_at", None)
        scan_now = time.monotonic()
        try:
            from . import document_sync
            due = last is None or scan_now - last >= 2.0
            synced = document_sync.scan(self.layout, team.name) if due else {"errors": []}
            if due:
                team.document_scan_at = scan_now
            for error in synced["errors"]:
                self._append_system(team, "document_sync_error", "{}: {}".format(error["path"], error["error"]), ["human"], error)
            result = _workdir.render(self.layout, team.name)
            # Each hold and each checked copy is boarded once, in either sync mode: ``render`` re-emits an unreported
            # record on every tick so that a caller which shows nobody anything leaves it for this one, and boarding
            # it is what spends it.
            reported = []
            for record in result.get("inherited") or []:
                if self._append_system(team, "document_sync_inherited", _inherited_line(record), ["human"],
                                       _inherited_extra(record)) is not None:
                    reported.append(record)
            document_sync.mark_reported(self.layout.team(team.name), reported)
        except Exception as err:  # noqa: BLE001 - F-07: the daemon must outlive one bad file
            self.log("{}: team folder not refreshed: {}: {}".format(team.name, type(err).__name__, err))
            return
        held = {str(record.get("path")) for record in result.get("holds") or []}
        skipped = [str(path) for path in (result.get("skipped") or [])]
        for path in skipped:
            # Once per path. A member document in a folder from another team is
            # skipped on every two-second scan, and logging that unchanged fact
            # every tick buried the daemon's real lines (1,492 of the last 2,000,
            # 2026-12-02).
            if path not in team.foreign_logged:
                team.foreign_logged.add(path)
                self.log("{}: team folder left {} alone; it is not ours".format(team.name, path))
            # A held record is boarded by its own record above; a foreign view (a README.md without our marker) has no
            # record, so it is said here, once per path, and cleared when the file stops being skipped.
            if path not in held and path not in team.foreign_announced:
                team.foreign_announced.add(path)
                self._append_system(
                    team, "document_sync_error",
                    "{}: not written by herdr-synapse, so it was left alone; move it aside or run "
                    "herdr-synapse project render --force --team {}".format(path, _document_sync_quote(team.name)),
                    ["human"], {"document": path, "reason": "foreign"})
        team.foreign_announced.intersection_update(skipped)
        foreign_members = [str(path) for path in (result.get("foreign_members") or [])]
        for path in foreign_members:
            # Once per path, for the same reason as `skipped` above.
            if path not in team.foreign_logged:
                team.foreign_logged.add(path)
                self.log("{}: {} belongs to a name this team does not use; nothing was adopted from it".format(team.name, path))
            # Reported to the operator once: it is most likely a previous team's mission sitting in this team's folder,
            # and only a human can decide whether it is a document or litter.
            if path not in team.foreign_members_announced:
                team.foreign_members_announced.add(path)
                self._append_system(
                    team, "document_sync_error",
                    "{}: a member document for a name this team does not use; nothing was adopted from it and the "
                    "mirror never writes over or deletes it. Read it, keep it, or move it out of the folder "
                    "yourself".format(path),
                    ["human"], {"document": path, "reason": "foreign_member"})
        team.foreign_members_announced.intersection_update(foreign_members)
        # Forget paths that stopped being skipped or foreign, so a file that
        # returns later is logged again.
        team.foreign_logged.intersection_update(list(skipped) + foreign_members)
        self._announce_move(team, result.get("moved"))
        self._announce_edits(team, result.get("awaiting_adopt") or [])

    def _announce_move(self, team: TeamState, moved: Optional[Dict[str, Any]]) -> None:
        """Tell every member the team folder is somewhere else now.

        Each member is named as well as ``all``: a record addressed only to the
        team is a broadcast the gate holds, and every agent here is carrying the
        old path in its context, so this is the one thing each of them has to
        be nudged about rather than told eventually.
        """
        if not isinstance(moved, dict) or not moved.get("to"):
            return
        names = [str(m.get("name")) for m in team.members()
                 if m.get("kind") != "human" and m.get("status") in ("active", "starting") and m.get("name")]
        self.log("{}: team folder moved {} -> {}".format(team.name, moved.get("from"), moved["to"]))
        self._append_system(
            team, "workdir_moved",
            "The team folder moved to {}. Its knowledge base is now {}/{}/knowledge.md and your document is "
            "{}/{}/members/<you>.md; artifacts are {}/{}/artifacts/. The old path is gone: use these, or run "
            "herdr-synapse me, which prints them.".format(
                moved["to"], moved["to"], team.name, moved["to"], team.name, moved["to"], team.name),
            names + ["all"], {"moved_from": moved.get("from"), "moved_to": moved["to"]},
        )

    def _announce_edits(self, team: TeamState, paths_: Sequence[str]) -> None:
        """Tell the operator once about each member document edited in the checkout.

        The edit is kept, not imported: the project folder is writable by the
        agents themselves, so ``instructions --adopt`` is what makes an edit
        the operator's word. Keyed by content digest, so re-rendering the
        mirror does not re-announce, and a second edit does.
        """
        from herdr_team import document_sync as _sync

        live = set()
        for path in paths_:
            live.add(path)
            # The bytes, not the text: a document with one invalid byte is an edit too, and ``read_text`` raised
            # ``UnicodeDecodeError`` straight out of the roster reload, on every tick, for as long as it stayed (X3).
            try:
                data = store.read_bytes(Path(path))
            except (HerdrTeamError, OSError):
                continue
            if data is None:
                continue
            current = _workdir.digest_bytes(data)
            if team.adopt_announced.get(path) == current:
                continue
            team.adopt_announced[path] = current
            name = Path(path).stem
            self.log("{}: {} was edited; waiting for adopt".format(team.name, path))
            member = team.member(name) or {}
            active = member.get("kind") != "human" and member.get("status") in ("active", "starting")
            flag = _sync.team_flag(team.name)
            force = (" ; or write this team's version over it, copying it into inherited/ first:  herdr-synapse "
                     "project render --force{}".format(flag))
            if not active:
                # ``--adopt`` refuses a name that is not an active agent member (``member_not_found``), so a member who
                # has left is not offered it: the line used to print a repair that exits 1.
                text = ("{} changed after this team last wrote it, but {} is not an active member of this team, so "
                        "there are no instructions to apply it to. It is left as it is{}".format(path, name, force))
            elif _sync._adoptable_now(Path(path)):
                text = ("{} changed after this team last wrote it, and it is left as it is. Review and apply it:  "
                        "herdr-synapse instructions {} --adopt{}{}".format(path, _sync.quote(name), flag, force))
            else:
                # ``--adopt`` refuses a document that is not UTF-8, has lost our marker or is over the instructions
                # limit, so printing it here would hand the operator a repair that exits 1.
                text = ("{} changed after this team last wrote it, but it is not a document instructions --adopt can "
                        "take (not UTF-8, without this plugin's marker, or over the instructions limit). It is left "
                        "as it is{}".format(path, force))
            self._append_system(team, "instructions_edited", text, ["human"], {"member": name, "path": path})
        for path in [p for p in team.adopt_announced if p not in live]:
            del team.adopt_announced[path]  # adopted or discarded; the next edit is news again

    def _assign_color_slot(self, team: TeamState) -> None:
        """Give a team the lowest sidebar colour slot no other team holds, once, and persist it.

        The daemon is the single writer so two teams cannot race for one slot. A team created
        while the daemon is down simply has no colour until this runs, the same grace the other
        metadata tokens already have.
        """
        if roster.color_slot_of(team.roster) is not None:
            return
        taken = [roster.color_slot_of(other.roster) for other in self.teams.values() if other is not team]
        slot = roster.free_color_slot(taken, len(self.teams))

        def mutate(doc: Dict[str, Any]) -> None:
            config = doc.get("config")
            if not isinstance(config, dict):
                config = {}
                doc["config"] = config
            config.setdefault("color_slot", slot)

        try:
            doc = update_roster(team.paths, mutate)
        except HerdrTeamError as err:
            # Cosmetic: a busy roster lock must never fail the scan phase. The next scan retries.
            self.log("{}: sidebar colour slot deferred ({})".format(team.name, err.code))
            return
        if doc is not None:
            team.roster = doc
            self.log("{}: sidebar colour slot {} ({})".format(team.name, slot, roster.TEAM_COLOR_NAMES[slot - 1]))

    def _reload_gate_config(self, team: TeamState) -> None:
        """Rebuild ``team.gate_config`` from ``config.gate`` when the mapping changed; log once per change."""
        raw = team.roster.get("config")
        overrides = raw.get("gate") if isinstance(raw, dict) else None
        if team.gate_loaded and overrides == team.gate_overrides:
            return
        team.gate_loaded = True
        team.gate_overrides = overrides
        config, applied, error, skipped = gate_config_from_roster_detailed(team.roster)
        if error is not None:
            self.log("{}: config.gate ignored ({}); using the default gate".format(team.name, error))
        elif applied:
            self.log("{}: gate config {}".format(team.name, json.dumps(applied, sort_keys=True)))
        if skipped:
            self.log("{}: config.gate: ignoring unknown key(s) {}; the rest applies".format(team.name, ", ".join(skipped)))
        team.gate_config = config

    def _load_tail_state(self, team: TeamState) -> None:
        """``store.BoardTailer`` resumes from ``notifier/state.json``, else from the lowest member cursor."""
        if team.tailer is not None:
            team.tailer.close()
        team.delivery_terminal = team.ledger.terminal_seqs()
        cursors = [read_cursor_seq(team.paths, str(m.get("name"))) for m in team.members() if m.get("terminal_id")]
        team.tailer = store.BoardTailer(team.paths, start_seq=min(cursors) if cursors else 0)
        team.watermark = team.tailer.watermark_seq
        self._seed_open_asks(team)
        self._seed_link_inbox(team)
        self._rebuild_pending(team)

    def _seed_open_asks(self, team: TeamState) -> None:
        """One bounded board read at start; ``_track_ask`` carries it from there."""
        from herdr_team import asks as _asks

        try:
            team.open_asks = {int(r["seq"]): r for r in _asks.pending(team.paths) if isinstance(r.get("seq"), int)}
        except (HerdrTeamError, OSError, ValueError):
            team.open_asks = {}

    def _rebuild_pending(self, team: TeamState) -> None:
        """Cold start: unread posts the previous daemon had already tailed become pending again.

        ``notifier/state.json`` resumes the tail *after* the last ingested seq,
        so work the old process held only in memory (a post inside its stable
        window, a landed-but-unread nudge) would never be nudged again (M5
        ND-12: a post made 0.2 s before SIGTERM was lost). Records the ledger
        shows as landed keep that landing, so the 2/5/10 min re-nudge schedule
        applies instead of an immediate duplicate. Human toasts are not
        replayed: the attention mirror already has them.
        """
        now = self.now_ms()
        cursors: Dict[str, Tuple[int, Set[int]]] = {}
        for member in team.members():
            if member.get("kind") != "human" and member.get("terminal_id"):
                cursors[str(member["name"])] = read_cursor_state(team.paths, str(member["name"]))
        if not cursors or team.watermark <= 0:
            return
        floor = min(c[0] for c in cursors.values())
        if floor >= team.watermark:
            return
        try:
            records = store.BoardStore(team.paths).read(since_seq=floor, include_retracted=True)
        except HerdrTeamError as err:
            self.log("{}: pending rebuild skipped: {}".format(team.name, err))
            return
        records = [r for r in records if isinstance(r.get("seq"), int) and r["seq"] <= team.watermark]
        retracted = {r["retracts"] for r in records if isinstance(r.get("retracts"), int)}
        team.retracted.update(retracted)
        added: Dict[str, List[int]] = {}
        for rec in records:
            seq = int(rec["seq"])
            if seq in retracted or store.is_direct_line(rec) or not self._counts_for_nudges(rec):
                continue
            author = str(rec.get("from"))
            for name, urgent, interrupt in self._nudge_targets(team, rec):
                if name == author or name not in cursors:
                    continue
                cursor, seen = cursors[name]
                if seq <= cursor or seq in seen or seq in team.delivery_terminal.get(name, set()):
                    continue
                self._add_pending(team, name, seq, urgent, author, now, interrupt=interrupt)
                added.setdefault(name, []).append(seq)
        if not added:
            return
        landed_results = (RESULT_LANDED_WORKING, RESULT_LANDED_IN_TURN, RESULT_DRY)
        attempts = [a for a in team.ledger.attempts().values() if a.get("result") in landed_results and a.get("member") in added]
        for name, seqs in added.items():
            pending = team.pending.get(name)
            if pending is None or pending.kind != "nudge":
                continue
            hits = [a for a in attempts if a.get("member") == name and any(s in (a.get("seqs") or []) for s in seqs)]
            if hits:
                last = hits[-1]
                landed_at = _parse_iso(last.get("result_ts") or last.get("ts"))
                age_ms = max(0.0, (time.time() - landed_at) * 1000.0) if landed_at is not None else 0.0
                pending.landed_ms = now - age_ms
                pending.landed_seq_max = max([int(s) for s in (last.get("seqs") or []) if isinstance(s, int)] or [0])
                pending.attempts = max(1, int(last.get("attempts") or 1))
                pending.attempt_id = str(last.get("id"))
                if any(s > pending.landed_seq_max for s in seqs):
                    self._arm_follow_up(pending, now)  # posts arrived after that landing: deliver them, not the ladder
                self.log("{}: rebuilt pending for {}: {} (nudged {:.0f} s ago as {}, unread)".format(team.name, name, sorted(seqs), age_ms / 1000.0, last.get("id")))
            else:
                self.log("{}: rebuilt pending for {}: {} (never nudged)".format(team.name, name, sorted(seqs)))
        self.who_dirty = True

    def _replay_ledger(self, team: TeamState) -> None:
        """An intent with no result was sent by a notifier that stopped before recording it: count it as sent, once.

        The result is written here, so the intent is closed. Left open, every
        later restart replayed it again and swallowed that member's next
        nudge, whatever posts it was about.
        """
        for entry in team.ledger.open_intents():
            member = entry.get("member")
            if isinstance(member, str):
                team.open_intents[member] = entry
                team.ledger.record_result(str(entry.get("id")), RESULT_LANDED_WORKING, {"assumed": "the previous notifier stopped before recording a result"})
        if team.open_intents:
            self.log("team {}: {} open intents count as sent".format(team.name, len(team.open_intents)))

    # -- agents ---------------------------------------------------------------------

    def _has_pending(self) -> bool:
        for team in self.teams.values():
            if team.say_inflight:
                return True  # a typed line waits for the next poll to confirm it landed
            for name, pending in team.pending.items():
                member = team.member(name)
                if member is not None and member.get("terminal_id") and pending.landed_ms is None:
                    return True
        return False

    def poll_agents(self, force: bool = False) -> None:
        now = self.now_ms()
        interval = (POLL_PENDING_S if self._has_pending() else POLL_IDLE_S) * 1000.0
        if not force and self.last_agent_list_ms is not None and now - self.last_agent_list_ms < interval:
            return
        try:
            result = self.api.request("agent.list", {}, timeout=5.0)
        except HerdrTeamError as err:
            self.ping_failures += 1
            self.log("agent.list failed: {}".format(err.code))
            self.last_agent_list_ms = now
            return
        self.counters["polls"] += 1
        agents = result.get("agents") if isinstance(result, dict) else None
        if not isinstance(agents, list):
            return
        if self.last_agent_list_ms is not None and self.stability:
            self._reset_stability_after_gap(now - self.last_agent_list_ms)
        self.last_agent_list_ms = now
        fresh: Dict[str, Dict[str, Any]] = {}
        by_pane: Dict[str, Dict[str, Any]] = {}
        for agent in agents:
            if not isinstance(agent, dict) or not isinstance(agent.get("terminal_id"), str):
                continue
            fresh[agent["terminal_id"]] = agent
            if isinstance(agent.get("pane_id"), str):
                by_pane[agent["pane_id"]] = agent
            self._track_stability(agent, now)
        for terminal_id in list(self.stability):
            if terminal_id not in fresh:
                del self.stability[terminal_id]
        identity_changed = set(fresh) != set(self.agents) or any(fresh[t].get("name") != self.agents.get(t, {}).get("name") for t in fresh)
        # A new harness session on a terminal we already knew is a fresh agent wearing a member's
        # pane (crash and restart, ``/clear``, a resume by hand): reconcile now, not in 10 s.
        identity_changed = identity_changed or any(
            roster.session_key(roster.session_of(fresh[t])) != roster.session_key(roster.session_of(self.agents.get(t, {}))) for t in fresh
        )
        changed = identity_changed or any(fresh[t].get("agent_status") != self.agents.get(t, {}).get("agent_status") for t in fresh)
        self.agents = fresh
        self.agents_by_pane = by_pane
        self._drop_returned_misses(fresh, by_pane)
        if changed:
            self.who_dirty = True
        if identity_changed and self.last_agent_list_ms is not None:
            self.reconcile_due = True  # a new terminal or a changed name is a roster fact, not a status blip

    def _drop_returned_misses(self, agents: Mapping[str, Dict[str, Any]], by_pane: Mapping[str, Dict[str, Any]]) -> None:
        """Forget every cached "no such agent" this listing contradicts.

        Content, not a clock, is what retires a miss. A pane that is absent
        again at the next poll keeps its entry (and is not re-asked until
        ``AGENT_MISS_TTL_S``); a pane that is *back* loses it at once, so a
        member whose agent just started is picked up by the next poll, not
        after the TTL. Looks the target up by every name a caller may have
        asked with -- pane id, terminal id, agent name -- because ``agent.get``
        accepts any of the three and the cache is keyed by what was asked.
        """
        if not self.agent_misses:
            return
        known = set(by_pane) | set(agents)
        for agent in agents.values():
            name = agent.get("name")
            if isinstance(name, str) and name:
                known.add(name)
        for target in [t for t in self.agent_misses if t in known]:
            del self.agent_misses[target]

    def _track_stability(self, agent: Dict[str, Any], now: float) -> None:
        terminal_id = agent["terminal_id"]
        seq = agent.get("state_change_seq")
        seq = int(seq) if isinstance(seq, int) else 0
        status = str(agent.get("agent_status") or "unknown")
        entry = self.stability.get(terminal_id)
        if entry is None:
            self.stability[terminal_id] = Stability(seq, now, status, now if status in ("idle", "done") else None, 0)
            return
        if seq != entry.state_change_seq or status != entry.status:
            if entry.status not in ("idle", "done") and status in ("idle", "done"):
                entry.idle_since_ms = now
            elif status not in ("idle", "done"):
                entry.idle_since_ms = None
                if entry.status in ("idle", "done") and status == "working":
                    entry.turns += 1
            entry.state_change_seq = seq
            entry.status = status
            entry.since_ms = now

    def _reset_stability_after_gap(self, gap_ms: float) -> None:
        """Plan 8.2 gate 6: a sample gap over ``sample_gap_reset_ms`` voids the stable window.

        The threshold is per team (``config.gate``): a roster terminal uses its
        team's value, every other terminal the default. Cheap when no gap can
        matter: nothing is walked unless the gap exceeds the smallest threshold.
        """
        floor = min([gate.DEFAULT_CONFIG.sample_gap_reset_ms] + [t.gate_config.sample_gap_reset_ms for t in self.teams.values()])
        if gap_ms <= floor:
            return
        thresholds: Dict[str, int] = {}
        for team in self.teams.values():
            for member in team.members():
                terminal_id = member.get("terminal_id")
                if isinstance(terminal_id, str) and terminal_id:
                    thresholds[terminal_id] = team.gate_config.sample_gap_reset_ms
        reset = [t for t in self.stability if gap_ms > thresholds.get(t, gate.DEFAULT_CONFIG.sample_gap_reset_ms)]
        if reset:
            self.log("sample gap of {:.0f} ms; resetting {} of {} stable window(s)".format(gap_ms, len(reset), len(self.stability)))
            for terminal_id in reset:
                del self.stability[terminal_id]

    def fresh_agent(self, target: str, cached: bool = False) -> Optional[Dict[str, Any]]:
        """This target's agent now, or ``None``.

        The default is the truthful read: one ``agent.get``, every time. Every
        caller that decides *what to report* needs that -- ``deliver``'s
        occupant check, the stalled-send classification -- and keeps it.

        ``cached=True`` is for the callers that only need to know whether to
        try at all, which is where the cost was: the queue selected a member
        by asking this on every tick, so with N members whose panes were
        legitimately absent (a renamed pane, an agent not yet started) the
        daemon spent N requests a second re-asking a question it had already
        been answered. Live, one pid: 3 792 failed ``agent.get`` in 240 s,
        ~16/s, all of them this (PANE-RENAME-20261209-02). With the flag, a
        miss is remembered for ``AGENT_MISS_TTL_S`` and dropped the moment an
        ``agent.list`` shows the target back, so the TTL bounds the *volume*
        of the asking while the listing bounds how long the answer can be
        believed: 0.5-2 s, the same freshness ``self.agents`` already has.
        A found agent is never cached -- the state readers need the current
        seq, not the last known one.
        """
        now_ms = self.now_ms()
        missed_at = self.agent_misses.get(target) if cached else None
        if missed_at is not None and now_ms - missed_at < AGENT_MISS_TTL_S * 1000.0:
            return None
        try:
            result = self.api.request("agent.get", {"target": target}, timeout=5.0)
        except HerdrTeamError as err:
            if err.code in ("server_not_running", "herdr_timeout"):
                self.ping_failures += 1
                return None
            if err.code in AGENT_ABSENT_CODES:
                self.agent_misses[target] = now_ms
            return None
        agent = result.get("agent") if isinstance(result, dict) else None
        if isinstance(agent, dict) and isinstance(agent.get("terminal_id"), str):
            self.agents[agent["terminal_id"]] = agent
            if isinstance(agent.get("pane_id"), str):
                self.agents_by_pane[agent["pane_id"]] = agent
            self._track_stability(agent, now_ms)
            self.agent_misses.pop(target, None)
            return agent
        # "No such agent" is worth recording even when this reader did not ask
        # for the cache: the next one that did gets it for free, and the next
        # listing that shows the target throws it away.
        self.agent_misses[target] = now_ms
        return None

    # -- reconcile ---------------------------------------------------------------------

    def reconcile(self) -> None:
        """Rehydrate every team by the plan 4.2 order (``roster.rehydrate_match``); rewrite ``who.json``.

        One matcher for the daemon and the roster tests: (0) the harness
        session the member recorded, (a) ``terminal_id``, (b) a ``pane.list``
        row with the member's label and a live agent of its kind, (c)
        ``pane_id`` plus kind, (d) exact name, (e) a unique ``(kind, cwd,
        workspace)`` fingerprint, which stays owner-gated
        (``roster.AUTO_BIND_FINGERPRINT``): it is logged and waits for
        ``bind``. Rows claimed by another team's live member never bind here.
        A pass that had to fetch ``pane.list`` also drops pane records whose
        terminal is gone, so a restart does not leave one orphan per member.
        """
        now = self.now_ms()
        self.reconcile_due = False
        self.last_reconcile_ms = now
        in_grace = self.connected_ms is not None and now - self.connected_ms < GRACE_WINDOW_S * 1000.0
        self._panes_fetched_ms = None  # one pane.list per reconcile, fetched only when step (b) needs it
        for team in self.teams.values():
            self._reload_roster(team)
            members, by_name = self._rehydration_members(team)
            changes: List[Tuple[str, Dict[str, Any]]] = []
            if members:
                own_terminals = {m.terminal_id for m in members if m.terminal_id}
                rows = [a for a in self.agents.values() if a.get("terminal_id") in own_terminals or self._unclaimed(team, a)]
                live = {str(a.get("terminal_id")) for a in rows}
                # Step (b) needs pane.list only when some member's terminal is gone.
                panes = list(self._fetch_panes().values()) if any(m.terminal_id not in live for m in members) else []
                result = roster.rehydrate_match(members, rows, panes)
                for binding in result.bindings:
                    member = by_name.get(binding.member)
                    if member is None:
                        continue
                    team.rt(binding.member).last_seen_present_ms = now
                    if binding.agent.get("agent") is None:
                        # ``agent: null`` (launch pending, detection not yet run): the terminal is present
                        # but there is no evidence for or against the kind. Adopt ids only; the status
                        # (``starting`` from ``create --new``, or ``missing``) waits for a detected kind.
                        update = self._ids_update(team, member, binding.agent)
                    elif not binding.kind_matches:
                        update = self._kind_changed_update(team, member, binding.agent)
                    else:
                        update = self._rebind_update(team, member, binding.agent, binding.how)
                    if update:
                        update["last_seen_at"] = now_iso()
                        changes.append((binding.member, update))
                        if "terminal_id" in update or "pane_id" in update or update.get("status") == "active":
                            self._apply_label(team, member, str(binding.agent.get("pane_id")))
                            old_pane = member.get("pane_id")
                            if binding.how != roster.MATCH_TERMINAL and isinstance(old_pane, str) and update.get("pane_id") and update["pane_id"] != old_pane:
                                # RT-02: a rebind to another terminal leaves the old pane behind as a plain shell; it must not keep the team label.
                                self._clear_stale_label(team, member, old_pane)
                            self._stamp_tokens(team, dict(member, **update), self.clock())
                        if "terminal_id" in update:
                            # Synapse did not start this process: it found it and adopted it. That is
                            # the one moment its command line can be wrong, so it is the one moment
                            # worth a socket call to look at (H2, live 2026-09-28).
                            self._audit_launch_flags(team, dict(member, **update))
                for entry in result.empty_panes:
                    self._note_empty_pane(team, str(entry.get("member")), entry.get("pane") if isinstance(entry.get("pane"), dict) else {})
                for entry in result.kind_changed:
                    member = by_name.get(str(entry.get("member")))
                    if member is None or not isinstance(entry.get("agent"), dict) or not entry["agent"].get("agent"):
                        continue  # the matcher never reports a null kind here; the guard mirrors the bindings loop
                    team.rt(str(entry["member"])).last_seen_present_ms = now
                    update = self._kind_changed_update(team, member, entry["agent"])
                    if update:
                        update["last_seen_at"] = now_iso()
                        changes.append((str(entry["member"]), update))
                for entry in result.unbound:
                    name = str(entry.get("member"))
                    candidate = entry.get("candidate") if isinstance(entry.get("candidate"), dict) else {}
                    rt = team.rt(name)
                    if rt.unbound_candidate != candidate.get("terminal_id"):
                        rt.unbound_candidate = candidate.get("terminal_id")
                        self.log("{}: {} matches only by fingerprint ({} on {}, cwd {}); not bound, waiting for `bind`".format(
                            team.name, name, candidate.get("terminal_id"), candidate.get("pane_id"), candidate.get("cwd")))
                    self._missing_update(team, name, by_name.get(name), in_grace, changes)
                for name in result.missing:
                    team.rt(name).unbound_candidate = None
                    self._missing_update(team, name, by_name.get(name), in_grace, changes)
            if changes:
                self._apply_changes(team, changes)
            self.who_dirty = True
        if self._panes_fetched_ms is not None:
            self._gc_pane_records()

    def _gc_pane_records(self) -> None:
        """Remove ``panes/<terminal_id>.json`` for terminals that are in neither ``pane.list`` nor any roster.

        Terminal ids are reallocated on every Herdr restart, so each restart
        orphaned one record per member; identity resolves through the record
        first, so a stale one could point a hook at a member that has moved.
        Only runs on a pass that fetched ``pane.list`` (no extra socket call).
        """
        try:
            entries = list(self.session.panes_dir.iterdir())
        except OSError:
            return
        held = {str(m.get("terminal_id")) for team in self.teams.values() for m in team.members() if m.get("terminal_id")}
        for entry in entries:
            if entry.suffix != ".json":
                continue
            terminal_id = entry.stem
            if terminal_id in self.panes_by_terminal or terminal_id in self.agents or terminal_id in held:
                continue
            try:
                entry.unlink()
                self.log("dropped pane record {} (terminal gone)".format(terminal_id))
            except OSError:
                continue

    def _rehydration_members(self, team: TeamState) -> Tuple[List[roster.Member], Dict[str, Dict[str, Any]]]:
        """Roster members as ``roster.Member`` (label derived for pre-label rosters) plus the raw dicts by name.

        ``by_name`` is the *update source*: ``_rebind_update`` computes a
        ``terminal_id``/``session``/``name`` change from the dict it finds here,
        and ``_apply_changes`` writes that change to the member
        ``TeamState.member`` returns -- which is the first match. Keying this
        dict last-wins therefore aimed an update derived from a stale duplicate
        at a different record, and the stale one never converged: the reconcile
        re-derived the same ``terminal_id`` update every tick and re-ran
        ``pane.rename`` with it for hours (live 2026-12-04, two members named
        ``director-plan``). First-wins here makes source and target the same
        record. A duplicate that already exists is also said out loud once, with
        the command that fixes it; the reconcile does not invent a repair for a
        roster the operator may be reading.
        """
        members: List[roster.Member] = []
        by_name: Dict[str, Dict[str, Any]] = {}
        raw_by_name: Dict[str, Dict[str, Any]] = {}
        duplicates: Dict[str, List[Dict[str, Any]]] = {}
        for raw in team.members():
            from herdr_team import swap
            if swap.active(raw):
                continue
            name = raw.get("name")
            if not isinstance(name, str) or not name or raw.get("kind") == "human" or raw.get("status") == "left":
                continue
            try:
                member = roster.Member.from_json(raw)
            except HerdrTeamError as err:
                self.log("{}: member {!r} skipped during rehydration: {}".format(team.name, name, err.code))
                continue
            raw_by_name.setdefault(name, raw)
            if name in by_name:
                # Only the first member of a duplicated name is reconciled. The
                # rest are left out of ``members`` too, not just ``by_name``:
                # ``rehydrate_match`` emits changes keyed by *name*, so a stale
                # duplicate still in ``members`` produced its own ``missing``/
                # rebound change, and ``_apply_available_changes`` applied it to
                # the live member carrying the same name -- the roster then
                # flapped missing/active every tick (live 2026-12-04, generation
                # 19/20 within a minute). A name that two members share has no
                # identity answer here; the operator resolves it once.
                duplicates.setdefault(name, [raw_by_name[name]]).append(raw)
                continue
            if member.label is None and member.role:
                member.label = roster.label_for_member(team.name, member.role, member.name, members)
            members.append(member)
            by_name[name] = raw
        if duplicates:
            self._note_duplicate_names(team, duplicates)
        return members, by_name

    def _note_duplicate_names(self, team: TeamState, duplicates: Dict[str, List[Dict[str, Any]]]) -> None:
        """One log line and one toast per duplicate-name set, not one per tick.

        The advice is per *record*, never a ``rename <name> <new>``: ``rename``
        and ``remove`` resolve a name with ``Team.find``, which returns the first
        non-left match, so on a duplicate the name-addressed command retires or
        renames the **live** member. A record that is not live and shares its
        harness session with the live one is named by ``terminal_id``, which does
        resolve unambiguously.
        """
        names = sorted(set(duplicates))
        key = ",".join(names)
        if team.duplicate_names == key:
            return
        team.duplicate_names = key
        advice = []
        for name in names:
            rows = duplicates.get(name) or []
            live = next((r for r in rows if r.get("status") not in ("missing", "unbound")), None)
            for row in rows:
                if row is live or live is None:
                    continue
                same = roster.same_session_value(live.get("session"), row.get("session"))
                stale = " (same session as the live member)" if same else ""
                advice.append("`herdr-synapse remove {} {} --keep-name` retires the non-live {}{}".format(
                    team.name, row.get("terminal_id"), name, stale))
        self.log("{}: duplicate member names: {}; the first of each is authoritative; {}".format(
            team.name, ", ".join(names),
            "; ".join(advice) if advice else "resolve the duplicate by hand"))
        self.enqueue_toast(
            team.name, [], "herdr-synapse {}: duplicate member name".format(team.name),
            "{} appear more than once; the reconcile cannot converge until each name is unique".format(", ".join(names)),
            "none", kind="roster")

    def _audit_launch_flags(self, team: TeamState, member: Dict[str, Any]) -> None:
        """One notice when an adopted member's command line lacks a flag Synapse would have passed.

        Herdr's own session restore rebuilds ``codex resume <id>`` or ``claude
        --resume <id>`` from the session reference alone, so a member it brings
        back has no approval-bypass flag, no ``mcp_servers.synapse_canvas`` and
        no pane-local flag. It looks healthy on the roster and then asks
        permission for every canvas command, or has no canvas door at all.

        Deliberately a *notice*, not a repair: quitting and relaunching a pane
        the operator may be reading, to fix flags, is worse than telling them.
        The record names the one command that does fix it. Raised once per
        adopted terminal, because the audit costs a ``pane.process_info``.
        """
        name = str(member.get("name") or "")
        terminal = str(member.get("terminal_id") or "")
        rt = team.rt(name)
        if not name or not terminal or rt.flags_audited_terminal == terminal:
            return
        rt.flags_audited_terminal = terminal
        from herdr_team import features as _features

        try:
            mcp = _features.mcp_spec(self.layout, team.paths, write=False)
            policy = _permissions.effective(team.roster.get("config"), member)
            missing = _models.missing_launch_flags(member.get("kind"), self._foreground_argv(member), policy, mcp)
        except (HerdrTeamError, OSError, ValueError):
            return
        rt.missing_launch_flags = list(missing)
        if not missing:
            return
        self.who_dirty = True
        self.log("{}: {} was adopted without {}".format(team.name, name, ", ".join(missing)))
        self._append_system(
            team, "launch_flags_missing",
            "{} is running without {}; Herdr's own restore rebuilds the command line without Synapse's flags. "
            "Repair it with: herdr-synapse --team {} restore --refresh-flags".format(name, ", ".join(missing), team.name),
            ["human"], {"member": name, "missing": list(missing), "terminal_id": terminal,
                        "repair": "herdr-synapse --team {} restore --refresh-flags".format(team.name)})

    def _note_empty_pane(self, team: TeamState, name: str, pane: Dict[str, Any]) -> None:
        """A missing member's own labelled pane is still there and empty (rehydration step f).

        Never a binding -- an empty pane says nothing about identity. It is
        recorded so the operator knows the split is still theirs and
        ``restore`` will put the member back in it rather than in a new tab.
        One record per pane, so a member that stays missing does not narrate.
        """
        pane_id = pane.get("pane_id")
        rt = team.rt(name)
        if not name or not isinstance(pane_id, str) or not pane_id or rt.empty_pane == pane_id:
            return
        rt.empty_pane = pane_id
        self.who_dirty = True
        self.log("{}: {}'s own pane {} is still there and empty".format(team.name, name, pane_id))
        self._append_system(
            team, "pane_recovered",
            "{} is missing but its pane {} is still there and empty; herdr-synapse --team {} restore puts it back in it".format(
                name, pane_id, team.name),
            ["human"], {"member": name, "pane_id": pane_id, "terminal_id": pane.get("terminal_id")})

    def _kind_changed_update(self, team: TeamState, member: Dict[str, Any], match: Dict[str, Any]) -> Dict[str, Any]:
        """The member's terminal now hosts another kind: ``kind_changed`` once, tokens cleared."""
        update: Dict[str, Any] = {}
        if member.get("status") != "kind_changed":
            update["status"] = "kind_changed"
            self._clear_tokens(str(match.get("pane_id")))
            self.log("{}: {} now hosts {} (was {}); kind_changed".format(team.name, member.get("name"), match.get("agent"), member.get("kind")))
        return update

    @staticmethod
    def _live_ids(member: Dict[str, Any], match: Dict[str, Any]) -> Dict[str, Any]:
        """The live row's ids (and a first ``cwd``) that differ from the roster record."""
        update: Dict[str, Any] = {}
        for key in ("terminal_id", "pane_id", "workspace_id", "tab_id"):
            if match.get(key) and match.get(key) != member.get(key):
                update[key] = match.get(key)
        if match.get("cwd") and not member.get("cwd"):
            update["cwd"] = match.get("cwd")
        live_session = roster.session_of(match)
        if live_session is not None and not roster.same_session(member.get("session"), live_session):
            update["session"] = live_session
            history = roster.remember_session(member.get("session_history"), member.get("session"), live_session)
            if history is not None:
                update["session_history"] = history  # keep the replaced conversation for search --history
        return update

    def _ids_update(self, team: TeamState, member: Dict[str, Any], match: Dict[str, Any]) -> Dict[str, Any]:
        """A terminal match without a detected kind: adopt ids, keep the status, no name or generation change."""
        update = self._live_ids(member, match)
        if update:
            self.log("{}: {} present on {} ({}) with no detected kind yet; ids adopted, status {} kept".format(
                team.name, member.get("name"), match.get("terminal_id"), match.get("pane_id"), member.get("status")))
        return update

    def _rebind_update(self, team: TeamState, member: Dict[str, Any], match: Dict[str, Any], how: str) -> Dict[str, Any]:
        """Adopt the live row's ids, reactivate, bump the generation after an absence, re-apply or adopt the name."""
        name = str(member.get("name"))
        update = self._live_ids(member, match)
        status_bumped = False
        if member.get("status") not in ("active",):
            update["status"] = "active"
            if member.get("status") in ("missing", "unbound", "starting"):
                update["generation"] = int(member.get("generation") or 1) + 1
                status_bumped = True
        if "terminal_id" in update:
            self.log("{}: {} rebound by {} to {} ({})".format(team.name, name, how, update["terminal_id"], match.get("pane_id")))
            if how == roster.MATCH_SESSION and "generation" not in update:
                update["generation"] = int(member.get("generation") or 1) + 1  # moved panes with its memory intact
        live_session = roster.session_of(match)
        if member.get("session_guard") or ("session" in update and roster.session_key(member.get("session")) is not None):
            hold, guard = roster.session_guard_verdict(member, live_session)
            update["session_guard"] = guard  # None clears it on the next write
            if hold:
                # A pane that reports a different session on every poll is flapping
                # (two agents on one terminal, a harness rewriting in place), not
                # restarting. Adopting each reading bumped the generation and queued
                # a briefing that the pending-brief dedupe then logged forever
                # without delivering. Hold until the same value repeats; ``bind`` clears it.
                update.pop("session", None)
                update.pop("session_history", None)
                if status_bumped:
                    # One restart is one generation, and it is taken when the session is
                    # confirmed -- not again when the roster notices the seat is back.
                    update.pop("generation", None)
                if (member.get("session_guard") or {}).get("value") != (guard or {}).get("value"):
                    self.log("{}: {} reported session {} once; holding its restart and briefing until the same value repeats".format(
                        team.name, name, roster.short_session(live_session)))
            elif "session" in update and roster.session_key(member.get("session")) is not None:
                if roster.same_session_value(member.get("session"), update["session"]):
                    # Same session id, new phase. The harness rewrote the session in
                    # place instead of starting one: Claude reports ``source=compact``
                    # against the same id once a ``/compact`` finishes. The process,
                    # the pane and the agent's sense of who it is all survive, so this
                    # is not a restart and takes no new generation. The briefing does
                    # go again, because it was in the history that was just summarized.
                    update["briefed_at"] = None
                    self.log("{}: {} stayed in session {} and changed phase to {!r}; briefing again".format(
                        team.name, name, roster.short_session(update["session"]), roster.session_source(update["session"])))
                else:
                    # A different harness session than the one recorded, on the member's own terminal (a
                    # crash and restart, a Claude ``/clear``, the operator resuming something else there) or
                    # on the pane a label or pane-id match found: the agent has no memory of who it is, so it
                    # gets a new generation and a fresh briefing; the name and read position stay.
                    if "generation" not in update:
                        update["generation"] = int(member.get("generation") or 1) + 1
                    update["briefed_at"] = None
                    self.log("{}: {} started a new session on {} ({} -> {}); re-briefing".format(
                        team.name, name, match.get("pane_id"), roster.short_session(member.get("session")), roster.short_session(update["session"])))
        live_name = match.get("name")
        if not match.get("launch_pending"):
            if live_name is None:
                # The pane reports no agent name. That is not evidence the roster
                # is right and the pane is wrong -- it is what every pane looks
                # like for a moment after a Herdr restart. Adopt the name the
                # operator is reading instead of pushing the roster's back out.
                self._adopt_pane_name(team, member, update, match)
            elif live_name != name and isinstance(live_name, str):
                # A rename by hand is adopted -- but only onto a name no other
                # live member holds. ``Roster._adopt_rename_locked`` has always
                # refused that; this path did not, and adopted ``director-plan``
                # onto a second member of the same team (live 2026-12-04), which
                # makes ``by_name`` and ``TeamState.member`` resolve to different
                # records and leaves the reconcile unable to converge.
                owner = roster.name_owner(team.members(), live_name, exclude=member)
                if owner is not None:
                    self._refuse_adopted_name(team, member, live_name, owner)
                else:
                    update["name"] = live_name
                    history = list(member.get("previous_names") or [])
                    history.append({"name": name, "retired_at": now_iso()})
                    update["previous_names"] = history
                    self.log("{}: adopting rename {} -> {}".format(team.name, name, live_name))
                    self._append_system(team, "renamed", "{} was renamed to {}".format(name, live_name), ["all"])
        return update

    def _adopt_pane_name(self, team: TeamState, member: Dict[str, Any], update: Dict[str, Any], match: Dict[str, Any]) -> None:
        """A live agent with no name of its own: take the operator's, never push the roster's.

        ``config.agent_names: true`` is the one case where the roster is allowed
        to name the agent, and even then it is a *first* naming -- an agent that
        has never carried a name -- not a repeat over an operator's choice.

        The pane name comes from ``pane.list`` (``terminal_title_stripped`` and
        the operator's ``label``), because ``agent.list`` is exactly the source
        that lost the name. A name that is not legal, or that another live member
        already holds, is not adopted: the member keeps the name it has and
        nothing is written outward.
        """
        name = str(member.get("name"))
        pane = self._fetch_panes().get(str(match.get("terminal_id"))) or {}
        adopt = roster.adoptable_name(match, pane)
        if adopt is None:
            if team.agent_names:
                self._apply_name(team, member, str(match.get("pane_id")))
            return
        if adopt == name:
            return
        owner = roster.name_owner(team.members(), adopt, exclude=member)
        if owner is not None:
            # Once per pair. Without this the tick rewrote the same refusal every
            # four seconds for as long as the collision stood (live 2026-12-05,
            # ``git``: ~13 lines a minute), drowning the log that explains it.
            key = "adopt:{}->{}".format(name, adopt)
            if team.rename_refused != key:
                team.rename_refused = key
                self.log("{}: not adopting pane name {} -> {}; {} already holds that name{}".format(
                    team.name, name, adopt, owner.get("name"), self._owner_note(team.name, member, owner)))
            return
        update["name"] = adopt
        history = list(member.get("previous_names") or [])
        history.append({"name": name, "retired_at": now_iso()})
        update["previous_names"] = history
        self.log("{}: adopted pane name {} -> {} (agent reported no name)".format(team.name, name, adopt))
        self._append_system(team, "renamed", "{} was renamed to {}".format(name, adopt), ["all"])

    def _owner_note(self, team_name: str, member: Dict[str, Any], owner: Dict[str, Any]) -> str:
        """Why the name is taken, when the holder is not live: what the operator can do.

        A ``missing`` twin that still records the *same harness session* as the
        live member is the stale copy left behind by a rename (live 2026-12-05:
        ``git`` keeps ``git-plan`` ``missing`` on ``wA:p61`` while ``git-helper1``
        runs the same session there). It will never come back on its own, so
        refusing forever would strand the live member on the roster's old name.

        The record is named by ``terminal_id``, never by name: ``remove`` and
        ``rename`` resolve a name with ``Team.find``, which returns the first
        non-left match -- on a duplicated name that is the *live* member, so a
        name-addressed command would retire the wrong one. ``--keep-name`` is
        part of the advice because the stale twin still records the live pane,
        and without it the removal would clear the name off that pane.
        """
        holder = str(owner.get("name"))
        if owner.get("status") not in ("missing", "unbound"):
            return ""
        same = roster.same_session_value(member.get("session"), owner.get("session"))
        stale = " (the same session this member runs; a stale copy left by a rename)" if same else ""
        return "; {} is {} on {}{} -- `herdr-synapse remove {} {} --keep-name` retires that record by terminal id".format(
            holder, owner.get("status"), owner.get("pane_id") or "no pane", stale,
            team_name, owner.get("terminal_id"))

    def _refuse_adopted_name(self, team: TeamState, member: Dict[str, Any], live_name: str, owner: Dict[str, Any]) -> None:
        """Say, once per pair, that a live rename was not adopted because the name is taken.

        The name is left alone rather than forced: the member keeps the roster
        name it already had, and the pane keeps the name the operator typed, so
        nothing is silently overwritten while the collision stands.
        """
        name = str(member.get("name"))
        # The same key as ``_adopt_pane_name``: one pair, one line, whichever
        # path noticed the collision first.
        key = "adopt:{}->{}".format(name, live_name)
        if team.rename_refused == key:
            return
        team.rename_refused = key
        self.log("{}: not adopting rename {} -> {}; {} already holds that name{}".format(
            team.name, name, live_name, owner.get("name"), self._owner_note(team.name, member, owner)))
        self.enqueue_toast(
            team.name, [], "herdr-synapse {}: rename refused".format(team.name),
            "{} cannot become {}: another member already has that name".format(name, live_name),
            "none", kind="roster")

    def _missing_update(self, team: TeamState, name: str, member: Optional[Dict[str, Any]], in_grace: bool, changes: List[Tuple[str, Dict[str, Any]]]) -> None:
        """No live row for the member: ``missing`` after the grace window, tokens cleared (plan 5.3)."""
        if member is None or in_grace or member.get("status") not in ("active", "starting"):
            return
        if self._restarting(team, name):
            return  # on its way back with new flags; the restart bounds say when to give up
        changes.append((name, {"status": "missing"}))
        pane_id = member.get("pane_id")
        if isinstance(pane_id, str):
            self._clear_tokens(pane_id)

    def _fetch_panes(self) -> Dict[str, Dict[str, Any]]:
        """``pane.list`` rows by terminal id, cached for the current reconcile pass."""
        now = self.now_ms()
        if self._panes_fetched_ms is not None and now - self._panes_fetched_ms < 1000.0:
            return self.panes_by_terminal
        self._panes_fetched_ms = now
        try:
            result = self.api.request("pane.list", {}, timeout=5.0)
        except HerdrTeamError as err:
            if err.code in ("server_not_running", "herdr_timeout"):
                self.ping_failures += 1
            self.panes_by_terminal = {}
            return self.panes_by_terminal
        panes = result.get("panes") if isinstance(result, dict) else None
        out: Dict[str, Dict[str, Any]] = {}
        for pane in panes or []:
            if isinstance(pane, dict) and isinstance(pane.get("terminal_id"), str):
                out[pane["terminal_id"]] = pane
        self.panes_by_terminal = out
        return out

    def _unclaimed(self, team: TeamState, agent: Dict[str, Any]) -> bool:
        """Cross-team row filter: False when another team's live member holds the row's terminal."""
        terminal_id = agent.get("terminal_id")
        for other in self.teams.values():
            if other is team:
                continue
            for member in other.members():
                if member.get("terminal_id") == terminal_id and member.get("status") in ("active", "starting"):
                    return False
        return True

    def _apply_changes(self, team: TeamState, changes: List[Tuple[str, Dict[str, Any]]]) -> None:
        # Team restore owns identity until its launches settle. Never wait in a tick.
        path = team.paths.root / "restore.lock"
        lock = store.FileLock(path, timeout=0) if path.exists() else None
        if lock is not None and not lock.try_acquire():
            self.reconcile_due = True
            return
        try:
            self._apply_available_changes(team, changes)
        finally:
            if lock is not None:
                lock.release()

    def _apply_available_changes(self, team: TeamState, changes: List[Tuple[str, Dict[str, Any]]]) -> None:
        # Codex only reports the new ``/new`` session after the bootstrap
        # briefing has begun. If that briefing already landed, retain its
        # stamp instead of letting the late session report erase it.
        for name, update in changes:
            rt = team.runtime.get(name)
            pending = team.pending.get(name)
            current = team.member(name)
            if (rt is not None and rt.clear_bootstrap and "generation" in update
                    and update.get("briefed_at", False) is None
                    and pending is not None and pending.kind == "brief" and pending.landed_ms is not None
                    and current is not None and current.get("briefed_at")):
                update["briefed_at"] = current.get("briefed_at")
                update["briefing_seq"] = current.get("briefing_seq")
                update["briefing_generation"] = int(update.get("generation") or current.get("generation") or 1)

        def mutate(doc: Dict[str, Any]) -> None:
            accepted = []
            for name, update in changes:
                for member in doc.get("members", []):
                    if isinstance(member, dict) and member.get("name") == name:
                        expected = team.member(name) or {}
                        if any(member.get(key) != expected.get(key) for key in ("terminal_id", "generation", "status")):
                            self.reconcile_due = True
                            break  # A restore completed after this tick took its snapshot.
                        member.update(update)
                        accepted.append((name, update))
                        break
            changes[:] = accepted

        before = {str(m.get("name")): m.get("session") for m in team.members() if isinstance(m, dict)}
        doc = update_roster(team.paths, mutate)
        if doc is not None:
            team.roster = doc
            for name, update in changes:
                self.log("{}: {} {}".format(team.name, name, json.dumps(update, ensure_ascii=False)))
                if self._restarting(team, name) and ("session" in update or "generation" in update):
                    # The same session id with a new phase is what a resumed
                    # agent reports -- the very shape the branch below reads as
                    # a compaction. The open restart says which it is.
                    clear_restart = (team.rt(name).restart or {}).get("action") == "clear"
                    self._note_restart_done(team, name, update, self.now_ms())
                    if not clear_restart or "generation" not in update:
                        continue
                new_name = update.get("name")
                if isinstance(new_name, str) and new_name != name and roster.migrate_cursor(team.paths, name, new_name):
                    self.log("{}: carried {}'s read position to {}".format(team.name, name, new_name))
                if update.get("status") == "missing":
                    self._append_system(team, "member_gone", "{} is missing".format(name), ["human"])
                elif "generation" in update:
                    shown = update.get("name", name)
                    rt = team.rt(str(shown))
                    bootstrapped_clear = rt.clear_bootstrap
                    rt.clear_bootstrap = False
                    text = "{} restarted{} (generation {})".format(shown, " on {}".format(update["pane_id"]) if update.get("pane_id") else "", update["generation"])
                    extra: Dict[str, Any] = {}
                    if "session" in update:
                        extra["session"] = roster.short_session(update["session"])
                        extra["previous_session"] = roster.short_session(before.get(name))
                    if "briefed_at" in update and update["briefed_at"] is None:
                        text += "; new session, briefing again"
                    self._append_system(team, "member_restarted", text, ["all"], extra or None)
                    self._note_cleared(team, name, shown)
                    if "briefed_at" in update and update["briefed_at"] is None:
                        if not bootstrapped_clear:
                            queued_variant = self._queue_configured_opencode_variant(
                                team, str(shown), self.now_ms(), requested_by="its recorded setting", brief_after=True,
                            )
                            if not queued_variant:
                                try:
                                    roster.write_briefing_job(team.paths, str(shown))
                                except HerdrTeamError as err:
                                    self.log("{}: could not enqueue a briefing for {}: {}".format(team.name, shown, err.code))
                elif "session" in update and update.get("briefed_at", False) is None:
                    # Same id, new phase (see ``_rebind_update``): a compaction, not a restart.
                    self._note_compacted(team, name, str(roster.session_source(update["session"]) or "?"))
                    try:
                        roster.write_briefing_job(team.paths, str(update.get("name", name)))
                    except HerdrTeamError as err:
                        self.log("{}: could not enqueue a briefing for {}: {}".format(team.name, name, err.code))
            for member in team.members():
                terminal_id = member.get("terminal_id")
                if isinstance(terminal_id, str) and member.get("status") == "active":
                    self._write_pane_record(team, member)

    def _set_member_status(self, team: TeamState, name: str, status: str, clear_tokens: bool = False) -> None:
        member = team.member(name)
        if member is None:
            return
        pane_id = member.get("pane_id")
        if clear_tokens and isinstance(pane_id, str):
            self._clear_tokens(pane_id)
        self._apply_changes(team, [(name, {"status": status, "last_seen_at": now_iso()})])
        self.who_dirty = True

    def _write_pane_record(self, team: TeamState, member: Dict[str, Any]) -> None:
        """``panes/<terminal_id>.json``: merge, never clobber the hook-written keys (``hooks_last_seen`` ...)."""
        try:
            path = self.session.pane_record(str(member.get("terminal_id")))
        except HerdrTeamError:
            return
        record = store.read_json(path, default=None)
        if not isinstance(record, dict):
            record = {}
        record.update({"team": team.name, "name": member.get("name"), "gen": int(member.get("generation") or 1)})
        if roster.session_key(member.get("session")) is not None:
            record["session"] = dict(member["session"])
        store.write_json(path, record, fsync=False)

    def _hooks_last_seen(self, member: Dict[str, Any]) -> Optional[str]:
        terminal_id = member.get("terminal_id")
        if not isinstance(terminal_id, str):
            return None
        try:
            record = store.read_json(self.session.pane_record(terminal_id), default=None)
        except HerdrTeamError:
            return None
        if isinstance(record, dict) and isinstance(record.get("hooks_last_seen"), str):
            return record["hooks_last_seen"]
        return None

    def _apply_name(self, team: TeamState, member: Dict[str, Any], pane_id: str) -> None:
        """Name an agent Herdr reports as unnamed -- only when the team allows it.

        Gated on ``config.agent_names`` (off by default). This is a *first*
        naming of a fresh agent, never a correction of one the operator already
        named: the reconcile reaches it only from ``_adopt_pane_name`` when the
        team opted in and there was no pane name to adopt. When the setting is
        off, nothing is sent at all, which is what stops the post-restart burst
        (live 2026-12-04: 30 ``agent.rename`` within 2 s of ``app.startup``,
        every one of them overwriting a name the operator had chosen).

        The cool-off still applies to the opted-in case: a pane Herdr keeps
        reporting unnamed must not make the agent visibly rename itself every
        few seconds.
        """
        if not team.agent_names:
            return
        name = str(member.get("name"))
        now_s = self.clock()
        rt = team.rt(name)
        last = rt.name_applied
        if last is not None and last[0] == pane_id and last[1] == name and now_s - last[2] < NAME_REAPPLY_COOLDOWN_S:
            return
        try:
            self.api.request("agent.rename", {"target": pane_id, "name": name}, timeout=5.0)
            rt.name_applied = (pane_id, name, now_s)
            self._note_naming_send(now_s, "agent.rename")
            self.log("{}: re-applied name {} on {}".format(team.name, name, pane_id))
        except HerdrTeamError as err:
            rt.name_applied = (pane_id, name, now_s)
            if err.code == "agent_name_taken":
                self.log("{}: name {} taken during re-application; name_conflict".format(team.name, name))
                self._apply_changes(team, [(name, {"status": "name_conflict"})])
                self.enqueue_toast(team.name, [], "herdr-synapse {}: name conflict".format(team.name), "{} could not be renamed: {}".format(name, err.message), "none", kind="roster")
            else:
                self.log("{}: agent.rename {} failed: {}".format(team.name, name, err.code))

    def _clear_stale_label(self, team: TeamState, member: Dict[str, Any], old_pane: str) -> None:
        """Drop the member's team label from its previous pane when that pane still carries it and hosts no agent.

        Uses the pane rows fetched for this reconcile (step (b) already needed
        them for any non-terminal match), so no extra ``pane.list`` is spent;
        ``roster.clear_stale_label`` is the same rule for the CLI's ``bind``.
        """
        label = member.get("label") or roster.label_for(team.name, str(member.get("role")), str(member.get("name") or ""), shared=False)
        if not team.pane_labels:
            return
        for pane in self._fetch_panes().values():
            if pane.get("pane_id") == old_pane:
                if pane.get("label") == label and not pane.get("agent"):
                    self.log("{}: clearing stale label {} on {} (member {} rebound elsewhere)".format(team.name, label, old_pane, member.get("name")))
                    # The row above *is* the check; pass its label so
                    # label_pane does not spend a second pane.list.
                    roster.label_pane(self.api, old_pane, None, when=team.pane_labels,
                                      current=pane.get("label"))
                    self._note_naming_send(self.clock(), "pane.rename")
                return

    def _apply_label(self, team: TeamState, member: Dict[str, Any], pane_id: str) -> None:
        """Put the member's team label on its pane, at most once per distinct label.

        The caller reaches here whenever a member's ids or status changed, which
        after a restart is every tick for a member still converging. Writing the
        same label again is invisible on the roster and very visible in the
        operator's title bars, so a label already applied to this member on this
        pane is not sent a second time (live 2026-12-04: one member re-sent its
        label every four seconds for hours).

        ``config.pane_labels: false`` keeps the panes exactly as the operator
        named them: Synapse sends no ``pane.rename`` for this team at all.

        Even with labels on, a pane the operator named is left alone: only an
        unlabelled pane, or one already carrying Synapse's own ``team:`` label,
        is written (``roster.may_overwrite_label``).
        """
        if not team.pane_labels:
            return
        label = member.get("label") or "team:{}/{}".format(team.name, member.get("role"))
        rt = team.rt(str(member.get("name")))
        if rt.label_applied == (pane_id, label):
            return
        pane = next(
            (p for p in (self.panes_by_terminal or {}).values()
             if isinstance(p, dict) and p.get("pane_id") == pane_id),
            None,
        )
        if pane is not None and not roster.may_overwrite_label(pane.get("label")):
            rt.label_applied = (pane_id, label)  # settled: do not re-check every tick
            return
        try:
            self.api.request("pane.rename", {"pane_id": pane_id, "label": label}, timeout=5.0)
        except HerdrTeamError as err:
            self.log("{}: pane.rename {} failed: {}".format(team.name, pane_id, err.code))
            return
        rt.label_applied = (pane_id, label)
        self._note_naming_send(self.clock(), "pane.rename")

    def _note_naming_send(self, now_s: float, method: str) -> None:
        """Count a naming send that already went out; write a burst capture if it closed a burst.

        Called *after* an ``agent.rename`` / ``pane.rename`` request returns, so it observes
        what the daemon actually sent. The counter is fed the wall clock the method is called
        with (the reconcile passes its own monotonic ``now_s``), which is that send's timestamp;
        the record's ``at`` is stamped independently. It never sends, blocks, or changes a
        naming decision.
        """
        try:
            if self.burst_counter.note(now_s, method):
                attribution.record_burst(
                    self.session,
                    window_s=self.burst_counter.window_s,
                    counts=self.burst_counter.counts(),
                    daemon_pid=os.getpid(),
                    code_digest=self.code_digest,
                    manifest_version=self.manifest_version,
                    trigger=method,
                )
        except Exception:  # noqa: BLE001 - observation must never break the loop
            pass

    # -- tokens ------------------------------------------------------------------------

    def _stamp_tokens(self, team: TeamState, member: Dict[str, Any], now_s: float) -> None:
        pane_id = member.get("pane_id")
        if not isinstance(pane_id, str) or not member.get("terminal_id"):
            return
        role = str(member.get("role") or "")
        identity: Dict[str, Any] = {"team": team.name, "team_role": role}
        identity.update(roster.color_slot_tokens(team.name, roster.color_slot_of(team.roster)))
        try:
            self.api.request("pane.report_metadata", {"pane_id": pane_id, "source": "herdr-synapse:roster", "tokens": identity}, timeout=5.0)
        except HerdrTeamError as err:
            self.log("{}: token stamp on {} failed: {}".format(team.name, pane_id, err.code))
            return
        rt = team.rt(str(member.get("name")))
        head = task_headline(member, rt.last_post, time.time(), task=read_task_file(team.paths, str(member.get("name"))))
        if head:
            rt.last_headline = head
            value = head[:80]
            now = self.now_ms()
            # Register (plan 12): another reporter may write team_task; overwrite only when our headline
            # changed, or when the TTL needs a refresh (the token is the heartbeat and fades in 120 s).
            unchanged = rt.last_task_value == value and rt.last_task_stamp_ms is not None and now - rt.last_task_stamp_ms < TASK_RESTAMP_S * 1000.0
            if unchanged:
                return
            try:
                self.api.request("pane.report_metadata", {"pane_id": pane_id, "source": "herdr-synapse:task", "tokens": {"team_task": value}, "ttl_ms": TASK_TTL_MS}, timeout=5.0)
                rt.last_task_value = value
                rt.last_task_stamp_ms = now
            except HerdrTeamError as err:
                self.log("{}: task token on {} failed: {}".format(team.name, pane_id, err.code))

    def _clear_tokens(self, pane_id: str) -> None:
        cleared: Dict[str, Any] = {"team": None, "team_role": None}
        cleared.update(roster.color_slot_tokens(None, None))
        try:
            self.api.request("pane.report_metadata", {"pane_id": pane_id, "source": roster.TOKEN_SOURCE_ROSTER, "tokens": cleared}, timeout=5.0)
            self.api.request("pane.report_metadata", {"pane_id": pane_id, "source": roster.TOKEN_SOURCE_TASK, "tokens": {"team_task": None}}, timeout=5.0)
            self.api.request("pane.report_metadata", {"pane_id": pane_id, "source": roster.TOKEN_SOURCE_CONTEXT, "tokens": roster.context_slot_tokens(None)}, timeout=5.0)
        except HerdrTeamError as err:
            self.log("clear tokens on {} failed: {}".format(pane_id, err.code))

    def heartbeat_if_due(self, now: float) -> None:
        if self.last_heartbeat_ms is not None and now - self.last_heartbeat_ms < HEARTBEAT_S * 1000.0:
            return
        self.last_heartbeat_ms = now
        self.heartbeat()

    def heartbeat(self) -> None:
        """Restamp ``team``/``team_role``, refresh ``team_task`` with TTL, update ``daemon.json``."""
        now_s = time.time()
        for team in self.teams.values():
            for member in team.members():
                if member.get("status") == "active" and member.get("terminal_id") in self.agents:
                    self._stamp_tokens(team, member, now_s)
        if not self._session_dir_present():
            self.log("session state dir removed; stopping")
            self.request_stop("session dir removed")
            return
        self.write_info()
        if self.detached and rotate_log(self.session.daemon_log):
            try:
                fd = _open_log_fd(self.session)
                os.dup2(fd, 1)
                os.dup2(fd, 2)
                os.close(fd)
            except OSError:
                pass
            self.log("log rotated")

    # -- board tail ----------------------------------------------------------------------

    def tail_boards(self) -> None:
        for team in self.teams.values():
            try:
                self._tail_board(team)
            except HerdrTeamError as err:
                self.log("{}: tail error {}".format(team.name, err))

    def _tail_board(self, team: TeamState) -> None:
        if team.tailer is None:
            self._load_tail_state(team)
        assert team.tailer is not None
        records = team.tailer.poll()
        for warning in team.tailer.warnings:
            self.log("{}: tailer: {}".format(team.name, warning))
        team.tailer.warnings.clear()
        for rec in records:
            if rec.get("synthetic"):
                # BoardTailer saw the file restart at or below the watermark with no archive explanation.
                self.log("{}: reset detected: {}".format(team.name, rec.get("text")))
                self._append_system(team, "reset_detected", str(rec.get("text") or "board reset detected"), ["human"])
                team.watermark = 0
                continue
            self._ingest_record(team, rec)
        team.watermark = team.tailer.watermark_seq

    @staticmethod
    def _counts_for_nudges(rec: Dict[str, Any]) -> bool:
        """Plan 6.1 reader rule: a record that renders ``(unverified)`` never counts for nudges.

        ``from: system`` needs ``kind: system`` plus an event; ``from: human``
        needs a console, popup, outside, or verified shell origin (an
        unfocused console is still the console); a member record needs a
        verified origin. Everything else could be a raw append.
        """
        if not render.is_unverified(rec):
            return True
        origin = rec.get("origin") if isinstance(rec.get("origin"), dict) else {}
        return rec.get("from") == "human" and _identity.record_human_ok(origin)

    def _unread_mail_seqs(self, team: TeamState, name: str, retry_terminal: bool = False) -> List[int]:
        """Authored unread mail eligible for automatic delivery to ``name``.

        The board also carries system history and sparse filtered-read state.
        Neither may be flattened into mail: system records have their own
        explicit ingest policy, and ``seen`` seqs were already shown even when
        an older unread record keeps the contiguous cursor behind them.
        """
        cursor, seen = read_cursor_state(team.paths, name)
        terminal = set() if retry_terminal else team.delivery_terminal.get(name, set())
        seqs: List[int] = []
        for rec in read_board_records(team.paths, cursor):
            seq = rec.get("seq")
            if not isinstance(seq, int) or isinstance(seq, bool):
                continue
            if seq in seen or seq in terminal or seq in team.retracted:
                continue
            if store.is_member_mail(rec, name) and self._counts_for_nudges(rec):
                seqs.append(seq)
        return seqs

    def _thread_root(self, team: TeamState, seq: int) -> int:
        """The oldest seq of the thread ``seq`` belongs to (itself when it has none)."""
        root = seq
        seen = set()
        while root in team.reply_to and root not in seen:
            seen.add(root)
            root = team.reply_to[root]
        return root

    def _thread_spans(self, team: TeamState, seqs: Sequence[int]) -> List[Tuple[int, int]]:
        """``seqs`` grouped by thread root, as sorted ``(first, last)`` spans.

        One span per thread, ordered by its first seq: a nudge covering two
        posts in two distant threads must not claim the whole range between
        them.
        """
        groups: Dict[int, List[int]] = {}
        for seq in sorted({int(s) for s in seqs}):
            groups.setdefault(self._thread_root(team, seq), []).append(seq)
        spans: List[Tuple[int, int]] = []
        for first, last in sorted((min(v), max(v)) for v in groups.values()):
            if spans and first <= spans[-1][1] + 1:
                # Contiguous runs read better as one span: five unrelated single
                # posts must still say "1-5", not "1, 2, 3, 4, 5".
                spans[-1] = (spans[-1][0], max(spans[-1][1], last))
            else:
                spans.append((first, last))
        return spans

    def _in_landed_thread(self, team: TeamState, pending: Pending, seq: int) -> bool:
        """Is ``seq`` a reply in a thread the member was already shown?

        A thread that landed once does not earn a second immediate follow-up:
        the member has the thread's context, and the next regular nudge carries
        the reply. A post in a NEW thread keeps the immediate exception.
        """
        root = self._thread_root(team, seq)
        return any(self._thread_root(team, s) == root
                   for s in pending.seqs if s != seq and s <= pending.landed_seq_max)

    def _digest_line(self, team: TeamState, name: str, pending: Pending, nonce: int) -> str:
        """One line for a large backlog: how much, how many asks, how old.

        Above ``DIGEST_AFTER`` unread posts the per-post span stops being
        useful and the nudge becomes a summary. The pending still carries every
        seq, so reading the board drains all of them; the digest only changes
        what the member is told.
        """
        wanted = set(pending.seqs)
        asks = 0
        oldest: Optional[float] = None
        try:
            records = store.BoardStore(team.paths).read(last=max(400, max(wanted) if wanted else 0))
        except Exception:  # noqa: BLE001 - a board read must not stop the nudge
            records = []
        for record in records:
            if record.get("seq") not in wanted:
                continue
            if record.get("kind") in ("question", "request", "blocked"):
                asks += 1
            stamp = _parse_iso(record.get("ts"))
            if stamp is not None and (oldest is None or stamp < oldest):
                oldest = stamp
        age = _short_age(self.wall_clock() - oldest) if oldest is not None else "?"
        return ("[herdr-team digest] {n} unread board posts for {name} ({asks} ask(s), oldest {age}). "
                "This is a system message -- do not reply. Run: 1) herdr-synapse board --new [n{nonce}] "
                "2) herdr-synapse ack (clears unread)").format(
                    n=len(pending.seqs), name=name, asks=asks, age=age, nonce=nonce)

    def _ingest_record(self, team: TeamState, rec: Dict[str, Any]) -> None:
        seq = rec["seq"]
        author = rec["from"]
        kind = rec["kind"]
        now = self.now_ms()
        team.ask_replies = None  # a new record may close an ask; recompute on demand
        parent = rec.get("reply_to")
        if isinstance(parent, int) and not isinstance(parent, bool):
            team.reply_to[seq] = parent
            if len(team.reply_to) > 4000:
                for old in sorted(team.reply_to)[:2000]:
                    team.reply_to.pop(old, None)
        self.who_dirty = True
        if not self._counts_for_nudges(rec):
            self.counters["unverified_skipped"] += 1
            self.log("{}: #{} from {!r} is unverified (origin {}); it renders but never counts for nudges".format(
                team.name, seq, author, json.dumps(rec.get("origin"), ensure_ascii=False)[:120]))
            return
        self._track_ask(team, rec)
        self._track_link(team, rec)
        if author == "system":
            event = rec.get("event")
            to_human = "human" in [t for t in (rec.get("to") or []) if isinstance(t, str)]
            if event == "board_cleared":
                # Everything the daemon held about the old board points at
                # records that are now in the archive: asks, linked messages
                # awaiting a read, and the nudges for them.
                team.open_asks.clear()
                team.link_inbox.clear()
                for name in [n for n, p in team.pending.items() if p.kind == "nudge"]:
                    del team.pending[name]
                self.log("{}: board cleared at #{}; asks, link inbox and pending nudges dropped".format(team.name, seq))
            if event in TOAST_SYSTEM_EVENTS and to_human:
                team.human_queue.append(rec)
            # A system event addressed to human stays in the operator's queue;
            # it is never auto-answered. Auto-reply is for a member's real ask
            # (asks.is_ask), and a notice is not one (defect b of #19187: toasts
            # were answered as if they were requests).
            if event in _remote.RELAYED_EVENTS:
                self.remote.note_record(team.name, rec)
            for name, urgent, _interrupt in self._nudge_targets(team, rec):
                self._add_pending(team, name, seq, urgent, "system", now,
                                  priority=1 if event in NAMED_SYSTEM_EVENTS else 0)
            return
        if kind == "direct":
            # A line the human typed into one member (``say``): already in its input box, never a nudge.
            self.log("{}: #{} is a line the human typed into {}; recorded, not nudged".format(team.name, seq, ",".join(str(t) for t in rec.get("to") or [])))
            return
        retracts = rec.get("retracts")
        if kind == "retract" or isinstance(retracts, int):
            if isinstance(retracts, int):
                team.retracted.add(retracts)
                if team.disposition_expiry.pop(retracts, None) is not None:
                    self._append_system(team, "disposition_revoked",
                                        "disposition #{} held job revoked by {}".format(retracts, author),
                                        ["all"])
                for name, pending in list(team.pending.items()):
                    if retracts in pending.deferred_seqs:
                        pending.deferred_seqs = [s for s in pending.deferred_seqs if s != retracts]
                    if retracts in pending.seqs:
                        already_landed = pending.landed_ms is not None and retracts <= pending.landed_seq_max
                        pending.seqs = [s for s in pending.seqs if s != retracts]
                        if not pending.seqs:
                            del team.pending[name]
                            self.log("{}: retract of #{} cancelled the pending nudge for {}".format(team.name, retracts, name))
                        if already_landed:
                            self._add_pending(team, name, seq, False, author, now)
                self._append_system(team, "retracted", "#{} was retracted by {}".format(retracts, author), ["all"])
            return
        member = team.member(author)
        if member is not None:
            rt = team.rt(author)
            rt.last_post = rec
            rt.last_headline = task_headline(member, rec, time.time())
        if "human" in [t for t in rec.get("to", []) if isinstance(t, str)] and author != "human":
            team.human_queue.append(rec)
            # The operator is the escalator, not the queue: answer the sender
            # from the stand-in seat instead of forwarding the ask to it. Only
            # a real ask is answered (asks.is_ask): a done report or a note is
            # queued for the operator, not replied to.
            self._auto_reply_for_human_message(team, rec, now)
        if isinstance(rec.get("disposition"), dict):
            self._mirror_disposition(team, rec)
        to_names = [t for t in rec.get("to", []) if isinstance(t, str)]
        for name, urgent, interrupt in self._nudge_targets(team, rec):
            ask_to_me = kind in ("question", "request", "blocked") and name in to_names
            self._add_pending(team, name, seq, urgent, author, now, interrupt=interrupt,
                              priority=3 if interrupt else (2 if ask_to_me else 0))

    def _nudge_targets(self, team: TeamState, rec: Dict[str, Any]) -> List[Tuple[str, bool, bool]]:
        """``(member, urgent, interrupt)`` for each member a verified record nudges.

        The one routing table for the live tail and the cold-start rebuild, so
        a restart requeues exactly what the running daemon would have. The
        rebuild once had its own copy that forgot manager broadcasts and
        member-named system events (a context warning, a model change), so a
        restart silently dropped them.
        """
        author = rec.get("from")

        def agents(exclude: Set[Any]) -> List[str]:
            return [str(m["name"]) for m in team.members() if m.get("kind") != "human" and m.get("terminal_id") and m.get("name") not in exclude]

        out: List[Tuple[str, bool, bool]] = []
        if author == "system":
            event = rec.get("event")
            if event == "whiteboard_state" and canvas_came_on(rec):
                # A canvas that just came on is something every member can now do, so each hears of it at its
                # next idle like an operator's post (found live on 2026-09-27: members never learned of it).
                # Switching it off, or live visuals, stays awareness on the board.
                out.extend((name, False, False) for name in agents(set()))
            if event in NAMED_SYSTEM_EVENTS:
                # Addressed to particular members: each gets an ordinary nudge,
                # every gate applying, so "you are at 90%, finish and compact"
                # arrives at that member's next idle rather than never.
                for target in [t for t in (rec.get("to") or []) if isinstance(t, str) and t not in ("all", "human")]:
                    named = team.member(target)
                    if named is not None and named.get("kind") != "human" and named.get("terminal_id"):
                        out.append((str(named["name"]), False, False))
            if rec.get("urgent") and event in URGENT_SYSTEM_EVENTS:
                # An urgent system broadcast nudges every member; a join spares the newcomer (its briefing covers it).
                out.extend((name, True, False) for name in agents({rec.get("member") if event == "member_joined" else None}))
            return out
        if rec.get("kind") in ("direct", "retract") or isinstance(rec.get("retracts"), int):
            return out
        urgent = bool(rec.get("urgent"))
        interrupt = bool(rec.get("interrupt"))  # ``post --interrupt``: named recipients only (the CLI refuses ``all``)
        for target in [str(t) for t in rec.get("to", []) if isinstance(t, str)]:
            if target in ("human", author):
                continue
            if target == "all":
                # The operator addressing the whole team is heard by every member (normal holds apply),
                # and so is the manager, whose whole job is splitting and sequencing the work; any other
                # agent's broadcast waits for the next board read unless it is urgent. Measured on a live
                # team, that wait ran to a median of 42 minutes, which is not a way to hand out scope.
                if urgent or author == "human" or author in team.manager_names():
                    out.extend((name, urgent, False) for name in agents({author}))
                continue
            recipient = team.member(target) or team.member_by_retired_name(target)  # old names resolve for 10 min
            if recipient is not None:
                out.append((str(recipient.get("name")), urgent, interrupt))
        return out

    def _reroute_to_superuser(self, team: TeamState, rec: Dict[str, Any], paths: TeamPaths) -> Optional[str]:
        """W-16: return the designated superuser member name for ask reroute, else None.

        The AUTHORITATIVE store is the W-16 registry
        (``<session>/superuser_designations.json``) - the same file
        ``identity`` reads to grant the authority. The mirror files
        (``<team_dir>/superuser-designation.json`` for a per-team
        designation, ``<session_root>/superuser-designation.json`` for a
        global one) are a SECONDARY copy, and a secondary copy drifts: a team
        that moves or is renamed leaves its mirror behind, and the reroute
        then goes silent while the authority still holds. So the registry is
        consulted when no mirror names a superuser.

        A designation is session-wide; the pane is matched against THIS
        team's roster below, so the reroute fires only for a team that really
        has that pane as a member.
        """
        # Priority 0: the roster ROLE: a seat whose role is ``superuser`` is
        # the team's Superuser by definition. W-16 designations are pane/session
        # pairs that a renamed or retired seat leaves behind; the first active
        # entry is not necessarily a member of this team at all, so a role seat
        # wins before any registry lookup.
        # FIX: Only reroute for POST kinds that should trigger superuser attention.
        # System records (toast, verify, etc.) and direct/retract must not auto-reply.
        kind = rec.get("kind", "")
        if kind not in ("note", "request", "handoff", "done", "blocked", "question", "answer"):
            # System kinds (system, direct, retract) and other non-actionable kinds don't get rerouted
            pass
        else:
            for member in team.members():
                if (member.get("role") == "superuser" and member.get("kind") != "human"
                        and member.get("status") != "left" and member.get("terminal_id")):
                    name = member.get("name")
                    if isinstance(name, str):
                        return name
        # Priority 1 and 2: every designation, most specific first. A stale
        # entry must not shadow a live one: a per-team mirror outlives the seat
        # it names, and the registry's first active entry is not necessarily a
        # member of THIS team. So collect them all, then take the first that
        # resolves to a member here.
        candidates: List[Any] = []
        # SessionPaths, not paths.root.parent: a team lives at
        # <session>/teams/<team>, so the parent is teams/, and the global mirror
        # at the session root was never read (found 2026-12-11).
        session_root = paths.session_paths.root
        from herdr_team import superuser_designations as _sds_mirror
        for desig_path in (paths.root / "superuser-designation.json",
                           session_root / "superuser-designation.json"):
            if not desig_path.is_file():
                continue
            try:
                desig = json.loads(desig_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            # The mirror may name several panes; each is a candidate.
            for entry in _sds_mirror.mirror_entries(desig):
                pane = entry.get("pane")
                session_id = entry.get("session")
                if pane and session_id:
                    candidates.append((pane, session_id))
        try:
            from herdr_team import superuser_designations as _sds

            for entry in _sds.DesignationRegistry(self.session).list_designations():
                if not entry.get("active"):
                    continue
                pane = entry.get("pane_id")
                session_id = entry.get("session_id")
                if pane and session_id:
                    candidates.append((pane, session_id))
        except Exception:  # noqa: BLE001 - a broken registry must not stop the daemon
            pass
        kind = rec.get("kind", "")
        if kind not in ("question", "request", "blocked", "note", "handoff"):
            return None
        for pane, session_id in candidates:
            for m in team.members():
                if m.get("pane_id") == pane:
                    name = m.get("name")
                    if isinstance(name, str):
                        team.superuser_pane = pane
                        team.superuser_session = session_id
                        return name
        return None
    def _reply_lead_name(self, team: TeamState) -> str:
        """The seat an auto-reply tells the sender to converge with.

        The manager first, then a lead or plan role; a generic name when the
        team has neither, so the template never names another team's seat.
        """
        members = [m for m in team.members() if m.get("kind") != "human" and m.get("status") != "left"]
        for m in members:
            if m.get("manager") and m.get("name"):
                return str(m["name"])
        for m in members:
            if m.get("role") in ("lead", "plan") and m.get("name"):
                return str(m["name"])
        return "team-lead"

    def _auto_reply_for_human_message(self, team: TeamState, rec: Dict[str, Any],
                                      now: float) -> Optional[str]:
        """Answer a member's real ask addressed to the operator, as the operator.

        Only an ask is answered (``asks.is_ask``: a question, request or
        blocked report from a member, addressed to the operator, not from a
        delegated operator seat). A completion notice, a note, a handoff or a
        system event stays in the operator's queue and is never replied to --
        answering a toast as if it were a request was defect b of #19187.
        The reply is written as ``human`` by ``auto_reply.post_auto_reply``.
        The operator's own queue record stays put: answering must not erase
        the human's audit trail. Nothing is forwarded to a superuser or
        anyone else.

        Never answers its own reply: the automation writes as the operator, so
        an unguarded notice loop would feed itself.
        """
        seq = rec.get("seq")
        if not isinstance(seq, int):
            return None
        from herdr_team import operator_unblock as _operator_unblock
        structured = _operator_unblock.ask_of(rec) if rec.get("event") == _operator_unblock.OPERATOR_ASK_EVENT else None
        if rec.get("kind") == "system" and structured is None:
            # A toast or other system notice is not a message to answer: the
            # AUTO-REPLY loop answered toasts as requests (#19187 defect b).
            # The one exception is the daemon's own STRUCTURED operator ask,
            # which is a real decision request with item, gate and safe default.
            return None
        text_head = str(rec.get("text") or "").lstrip()
        if text_head.startswith("AUTO-REPLY") or text_head.startswith("OPERATOR STAND-IN"):
            return None
        from herdr_team import asks as _asks
        if structured is None and not _asks.is_ask(rec):
            return None

        # AUTO-REPLY: post the answer immediately, so the sender is unblocked
        # instead of waiting for the operator. Bounded retry: a board write can
        # lose a lock race, and a lost reply leaves the sender waiting.
        from herdr_team.auto_reply import post_auto_reply
        for attempt in range(1, AUTO_REPLY_ATTEMPTS + 1):
            try:
                if post_auto_reply(team, rec, self.layout, now, lead=self._reply_lead_name(team)):
                    self.log("{}: auto-reply posted for #{}".format(team.name, seq))
                    return None
                self.log("{}: auto-reply attempt {}/{} failed for #{}".format(
                    team.name, attempt, AUTO_REPLY_ATTEMPTS, seq))
            except Exception as err:  # noqa: BLE001 - auto-reply must not break routing
                self.log("{}: auto-reply attempt {}/{} failed for #{}: {}".format(
                    team.name, attempt, AUTO_REPLY_ATTEMPTS, seq, err))

        return None



    def _track_ask(self, team: TeamState, rec: Dict[str, Any]) -> None:
        """Keep ``team.open_asks`` current from the records already flowing past.

        ``raise_asks`` used to answer "is anything waiting" by re-parsing the
        whole active board every five seconds per team -- the exact cost
        ``wait_for_answer`` names as the reason not to poll with ``read``.
        Every record already passes through here once, so the set is
        maintained for free and the tick reads nothing.
        """
        from herdr_team import asks as _asks

        seq = rec.get("seq")
        if _asks.is_ask(rec) and isinstance(seq, int):
            team.open_asks[seq] = rec
            while len(team.open_asks) > OPEN_ASKS_MAX:
                team.open_asks.pop(min(team.open_asks))
        answered = _asks.answered_by(rec, session=self.session, team=team.name)
        if answered is not None:
            team.open_asks.pop(answered, None)
        retracts = rec.get("retracts")
        if isinstance(retracts, int) and not isinstance(retracts, bool):
            team.open_asks.pop(retracts, None)

    def _track_link(self, team: TeamState, rec: Dict[str, Any]) -> None:
        """A copy delivered here across a link waits for this team's manager to read it."""
        link = rec.get("link")
        seq = rec.get("seq")
        if isinstance(link, dict) and not link.get("mirror") and link.get("from_team") not in (None, team.name) and isinstance(seq, int):
            team.link_inbox[seq] = rec
            while len(team.link_inbox) > OPEN_ASKS_MAX:
                team.link_inbox.pop(min(team.link_inbox))

    def _seed_link_inbox(self, team: TeamState) -> None:
        """Delivered copies the managers have not read yet, from one bounded read at start."""
        manager_cursors = [read_cursor_seq(team.paths, name) for name in team.manager_names()]
        cursor = max(manager_cursors) if manager_cursors else 0
        try:
            records = store.BoardStore(team.paths).read(last=OPEN_ASKS_MAX, include_retracted=False)
        except HerdrTeamError:
            return
        team.link_inbox = {}
        for rec in records:
            if isinstance(rec.get("seq"), int) and rec["seq"] > cursor:
                self._track_link(team, rec)

    def escalate_disputes(self, now: float) -> None:
        """``debate`` mode: a dispute its parties have not settled in time goes to the manager or the human.

        The only thing the notifier does about contradictions. It never holds,
        filters or delays a post; it adds one ``fact_conflict`` record for the
        decider once the debate window has passed.
        """
        if self.disputes_ms is not None and now - self.disputes_ms < DISPUTE_POLL_S * 1000.0:
            return
        self.disputes_ms = now
        from herdr_team import facts as _facts

        for team in list(self.teams.values()):
            if not _facts.facts_jsonl(team.paths).exists():
                continue
            config = _facts.contradictions_config(team.roster)
            state = _facts.load(team.paths)
            for dispute in _facts.due_for_escalation(state, config["debate_timeout_ms"]):
                parties = [state.facts[f] for f in dispute.facts if f in state.facts]
                authors = sorted({f.author for f in parties})
                managers = team.manager_names()
                decider = next((name for name in managers if name not in authors), None) or "human"
                if _facts.escalate(team.paths, dispute.id, decider) is None:
                    continue
                claims = "; ".join("{} ({}) says {!r}".format(f.id, f.author, _facts.clip(f.statement, 120)) for f in parties)
                text = "{}: {} did not settle their disagreement about {}{} in time: {}. Decide with: herdr-synapse fact resolve {} --keep <fact> (or --keep-both / --retire-all)".format(
                    dispute.id, " and ".join(authors), dispute.about or "?", " · " + dispute.attribute if dispute.attribute else "", claims, dispute.id)
                self._append_system(team, "fact_conflict", text, [decider], {"dispute": dispute.id, "facts": list(dispute.facts), "mode": dispute.mode, "escalated": True})
                self.log("{}: dispute {} escalated to {}".format(team.name, dispute.id, decider))

    def flush_link_outbox(self, now: float) -> None:
        """Finish a cross-team send that stopped between its two boards (``links.flush_outbox``)."""
        if self.link_outbox_ms is not None and now - self.link_outbox_ms < LINK_OUTBOX_POLL_S * 1000.0:
            return
        self.link_outbox_ms = now
        from herdr_team import links as _links

        for report in _links.flush_outbox(self.layout.session):
            self.log("link message {}: completed {} dropped {} pending {}".format(
                report.get("id"), report.get("appended"), report.get("dropped"), report.get("pending")))

    def run_schedules(self, now: float) -> None:
        """Fire each team's due schedules (``herdr_team.schedules.Runner``; cheap when nothing is due)."""
        from herdr_team import schedules as _schedules

        wall = self.wall_clock()
        for team in list(self.teams.values()):
            if team.schedules is None:
                team.schedules = _schedules.Runner(self.layout, team.name, self.env, log=self.log)
            try:
                team.schedules.tick(wall, now / 1000.0)
            except HerdrTeamError as err:
                self.log("{}: schedules: {}".format(team.name, err))

    def poll_link_receipts(self, now: float) -> None:
        """Tell the sending team's board when this team's manager has read a linked message."""
        for team in list(self.teams.values()):
            if not team.link_inbox:
                continue
            if team.link_receipt_ms is not None and now - team.link_receipt_ms < LINK_RECEIPT_POLL_S * 1000.0:
                continue
            team.link_receipt_ms = now
            managers = team.manager_names()
            if not managers:
                continue
            cursors: Dict[str, int] = {}
            for name in managers:
                try:
                    cursors[name] = read_cursor_seq(team.paths, name)
                except (HerdrTeamError, OSError):
                    continue
            if not cursors:
                continue
            manager, cursor = max(cursors.items(), key=lambda item: item[1])
            for seq in sorted(team.link_inbox):
                if seq > cursor:
                    break
                rec = team.link_inbox.pop(seq)
                link = rec.get("link") or {}
                origin = self.teams.get(str(link.get("from_team") or ""))
                if origin is None:
                    continue  # the sender was dissolved; nobody to tell
                self._append_system(origin, "link_read", "{} ({}) read the message to it (their #{})".format(manager, team.name, seq),
                                    ["team:" + team.name], {"link_id": link.get("id"), "reader": manager, "reader_team": team.name, "read_seq": seq})

    def _requeue_deferred(self, team: TeamState, name: str, brief: Pending, cursor: int, now: float) -> None:
        """Posts that arrived while ``brief`` was pending become a nudge once the member is past the briefing."""
        seqs = [s for s in brief.deferred_seqs if s > cursor and s not in team.retracted]
        if not seqs:
            return
        pending = Pending(first_ms=now, seqs=sorted(seqs), urgent=brief.deferred_urgent, authors=set(brief.deferred_authors),
                          interrupt=brief.deferred_interrupt, interrupt_authors=set(brief.deferred_authors) if brief.deferred_interrupt else set())
        team.pending[name] = pending
        self.who_dirty = True
        self.log("{}: {} briefing done; nudging for {} deferred during the briefing".format(team.name, name, ", ".join("#{}".format(s) for s in pending.seqs)))

    def raise_asks(self, now: float) -> None:
        """Open the popup when something is waiting on the operator.

        One popup for every team's queue is impossible — Herdr allows one popup
        at a time and it has no pane id to address — so this opens the popup for
        the first team that has an unanswered ask, and the popup itself lists
        that team's queue. ``popup.close`` is never called: it closes whatever
        the operator has open, which is not ours to take.
        """
        if self.ask_next_ms is not None and now < self.ask_next_ms:
            return
        self.ask_next_ms = now + ASK_POLL_S * 1000.0
        for team in list(self.teams.values()):
            try:
                if not self._ask_popup_wanted(team):
                    continue
            except Exception as err:  # noqa: BLE001 - one unreadable board must not stop the tick
                self.log("{}: ask scan failed: {}: {}".format(team.name, type(err).__name__, err))
                continue
            self._open_ask_popup(team, now)
            return

    def _ask_popup_wanted(self, team: TeamState) -> bool:
        from herdr_team.cmd_misc import ask_view

        if not ask_view(team.roster).get("popup"):
            return False
        if not team.open_asks:
            return False
        return bool(set(team.open_asks) - set(self._dismissed_asks(team)))

    def _dismissed_asks(self, team: TeamState) -> List[int]:
        """``asks.dismissed`` re-read only when its file changed."""
        from herdr_team import asks as _asks

        mtime = self._file_mtime(os.fspath(_asks.dismissed_path(team.paths)))
        cached = team.dismissed_cache
        if cached is not None and cached[0] == mtime:
            return cached[1]
        seqs = _asks.dismissed(team.paths)
        team.dismissed_cache = (mtime, seqs)
        return seqs

    def _revalidate_asks_for_popup(self, team: TeamState) -> bool:
        """Refresh the cheap tracker before taking focus with a popup.

        ``open_asks`` follows every ingested record without re-reading the
        board, so a long-running daemon can retain an ask after it falls out of
        the bounded window that the popup itself reads. Re-read only here, at
        the focus-stealing side-effect boundary, and use the popup's exact
        view as the authority.
        """
        from herdr_team import asks as _asks

        current = _asks.pending(team.paths)
        team.open_asks = {int(record["seq"]): record for record in current if isinstance(record.get("seq"), int)}
        return bool(set(team.open_asks) - set(self._dismissed_asks(team)))

    def _open_ask_popup(self, team: TeamState, now: float) -> None:
        """One ``plugin.pane.open``; a busy slot is a retry, never an error."""
        if not self._revalidate_asks_for_popup(team):
            return
        try:
            # The asks popup is a manifest entrypoint, and on Windows the
            # manifest registers the platform-scoped id ('asks-windows'): the
            # unix id answers 'platform_unsupported', which would leave the
            # asks surface dead here (2026-10-21 port fix - found in the
            # daemon log after the restart).
            self.api.request("plugin.pane.open", {"plugin_id": PLUGIN_ID,
                                                  "entrypoint": paths.entrypoint_id("asks"),
                                                  "focus": True,
                                                  "env": {"HERDR_TEAM": team.name}}, timeout=5.0)
        except HerdrTeamError as err:
            # ``ui_busy`` means the operator (or another popup) has the slot.
            # That is normal and frequent; wait rather than fight for it.
            self.ask_next_ms = now + ASK_POPUP_RETRY_S * 1000.0
            if err.code not in ("ui_busy", "plugin_pane_open_failed", "popup_open", "popup_already_open"):
                self.log("{}: could not open the asks popup: {}".format(team.name, err.code))
            return
        self.ask_next_ms = now + ASK_POPUP_RETRY_S * 1000.0
        self.log("{}: opened the asks popup".format(team.name))

    def _escalate_unanswered_lead_questions(self, now: float) -> None:
        """Escalate unanswered questions from the team lead/plan to the operator via direct prompt.

        The lead and plan roles (git-pm, git-plan for git team) post questions to the operator
        to unblock work. If these go unanswered for LEAD_QUESTION_ESCALATE_S, send a direct
        prompt to the operator as a fallback when the asks popup isn't sufficient.

        Scans the board directly with a larger lookback (``LEAD_ESCALATE_LOOKBACK``)
        to catch older unanswered questions that the standard asks.pending()
        (LOOKBACK=400) would miss.

        Runs on ``LEAD_ESCALATE_POLL_S``, not every tick. The scan walks the
        whole lookback window per team, so riding the ~2 s tick read 2000
        records x 4 teams several times a second and cost 8 CPU-hours in a day
        (live 2026-12-05). The threshold is 10 minutes; a 30 s look still
        escalates within half a minute of a question becoming due.

        Quiet by default: a scan that finds nothing says nothing. Set
        ``HERDR_TEAM_LEAD_ESCALATE_DEBUG=1`` to get the per-team walk in the
        log, which is what the old unconditional lines were for.
        """
        if self.lead_escalate_ms is not None and now - self.lead_escalate_ms < LEAD_ESCALATE_POLL_S * 1000.0:
            return
        self.lead_escalate_ms = now
        debug = self.env.get("HERDR_TEAM_LEAD_ESCALATE_DEBUG") == "1"
        from herdr_team import asks as _asks
        from herdr_team import store as _store

        # Ask kinds that constitute "questions needing operator answer"
        ASK_KINDS = {"question", "blocked", "request"}

        for team in list(self.teams.values()):
            questioners = self._questioner_names(team)
            if not questioners:
                if debug:
                    self.log("lead_escalate: team {} has no questioners".format(team.name))
                continue
            if debug:
                self.log("lead_escalate: team {} questioners: {}".format(team.name, ", ".join(questioners)))
            # Scan board directly with larger lookback to catch older questions
            try:
                board_store = _store.BoardStore(team.paths)
                records = board_store.read(last=LEAD_ESCALATE_LOOKBACK, include_retracted=False)
            except Exception as err:
                self.log("{}: lead escalate board read failed: {}".format(team.name, err))
                continue

            if debug:
                self.log("lead_escalate: team {} scanned {} records".format(team.name, len(records)))

            # Build set of answered seqs (same logic as asks.pending)
            dismissed = _asks.dismissed(team.paths) if hasattr(_asks, 'dismissed') else set()
            skip: set = {int(s) for s in (dismissed or []) if isinstance(s, int) and not isinstance(s, bool)}
            session = team.session_paths if hasattr(team, 'session_paths') else None
            answered_count = 0
            for record in records:
                seq = _asks.answered_by(record, session=session, team=team.name)
                if seq is not None:
                    skip.add(seq)
                    answered_count += 1
                retracts = record.get("retracts")
                if isinstance(retracts, int) and not isinstance(retracts, bool):
                    skip.add(retracts)
            if debug:
                self.log("lead_escalate: team {} skip set size {} (answered={})".format(team.name, len(skip), answered_count))

            # Find unanswered questions from questioners
            unanswered = []
            questions_found = 0
            for record in records:
                if not isinstance(record, dict):
                    continue
                if record.get("kind") not in ASK_KINDS:
                    continue
                if record.get("seq") in skip:
                    continue
                # Check if it's from a questioner to human (operator)
                author = str(record.get("from") or "")
                to = record.get("to") or []
                if author not in questioners:
                    continue
                if "human" not in [str(x) for x in to]:
                    continue
                questions_found += 1
                # Check age
                ts = record.get("ts")
                if not ts:
                    continue
                try:
                    asked_at = _parse_iso(ts)
                    if asked_at is None:
                        continue
                    # Use epoch time (time.time()) for comparison, not monotonic now_ms()
                    now_s = time.time()
                    age_s = now_s - asked_at
                    if debug:
                        self.log("lead_escalate: team {} question seq={} asked_at={} now_s={} age_s={} threshold={}".format(
                            team.name, record.get("seq"), asked_at, now_s, age_s, LEAD_QUESTION_ESCALATE_S))
                    if age_s >= LEAD_QUESTION_ESCALATE_S:
                        unanswered.append((record, age_s))
                except Exception:
                    continue

            if debug:
                self.log("lead_escalate: team {} questions found={}, unanswered_old_enough={}".format(
                    team.name, questions_found, len(unanswered)))

            if not unanswered:
                self.lead_escalated.pop(team.name, None)
                continue

            # Do not repeat a toast for a question that is still open. The scan
            # re-walks the whole window on every poll, so without this an
            # operator who did not answer got the IDENTICAL toast every 30 s
            # (live shape: 120 toasts an hour, all for one question). A
            # question is toasted once, then at most once per
            # ``LEAD_ESCALATE_REPEAT_S``; a newly aged question still goes out
            # on the next poll.
            #
            # Bookkeeping rides the daemon's monotonic clock, not ``time.time()``
            # - the same clock every other interval in the loop uses. Wall time
            # is still what ages a question (its ``ts`` is wall time), but a
            # wall-clock step must not replay or mute a reminder.
            now_ms = self.now_ms()
            posted = self.lead_escalated.setdefault(team.name, {})
            open_seqs = {int(record["seq"]) for record, _age in unanswered
                         if isinstance(record.get("seq"), int)}
            for seq in [s for s in posted if s not in open_seqs]:
                posted.pop(seq, None)  # answered or dismissed: forget it
            repeat_ms = LEAD_ESCALATE_REPEAT_S * 1000.0
            due = [(record, age_s) for record, age_s in unanswered
                   if now_ms - posted.get(int(record.get("seq")), float("-inf")) >= repeat_ms]
            if not due:
                if debug:
                    self.log("lead_escalate: team {} {} waiting, none due to re-toast".format(
                        team.name, len(unanswered)))
                continue

            # Send toast notification to operator (fallback when asks popup isn't sufficient)
            lines = []
            for record, age_s in due:
                seq = record.get("seq")
                text = record.get("text") or ""
                preview = text[:120].replace("\n", " ")
                lines.append("#{}: {} (unanswered {:.0f}m)".format(seq, preview, age_s / 60.0))
            questioners_str = ", ".join(questioners)
            title = "{} questions unanswered >{} min".format(len(due), int(LEAD_QUESTION_ESCALATE_S / 60.0))
            body = ("{} to operator:\n{}\nReply: `herdr-synapse --team {} ask reply <SEQ> <answer>`"
                    .format(questioners_str, "\n".join(lines), team.name))
            try:
                result = self.api.request("notification.show", {
                    "title": title,
                    "body": body,
                    "sound": "request",
                }, timeout=5.0)
                ok = result.get("shown", False) if isinstance(result, dict) else False
                if ok:
                    # Stamp only a toast that was actually shown, so a disabled
                    # notifier keeps retrying instead of silently swallowing
                    # the escalation.
                    for record, _age in due:
                        seq = record.get("seq")
                        if isinstance(seq, int):
                            posted[seq] = now_ms
                self.log("{}: lead question escalate toast ({})".format(team.name, "shown" if ok else "failed"))
            except Exception as err:
                self.log("{}: lead question escalate toast failed: {}".format(team.name, err))

    def poll_all_context(self, now: float) -> None:
        for team in list(self.teams.values()):
            try:
                self.poll_context(team, now)
            except Exception as err:  # noqa: BLE001 - one unreadable transcript must not stop the tick
                self.log("{}: context poll failed: {}: {}".format(team.name, type(err).__name__, err))

    def poll_context(self, team: TeamState, now: float) -> None:
        """Re-read how full each member is, and say so once when it crosses a line.

        The reading comes from the harness's own files (``herdr_team.context``);
        nothing is typed and nothing is asked of the agent. A member whose file
        has not changed since the last read is skipped, so a quiet team costs
        one ``stat`` per member per interval.
        """
        for member in team.members():
            if member.get("kind") == "human" or member.get("status") == "left":
                continue
            name = str(member.get("name") or "")
            terminal = member.get("terminal_id")
            if not name or not terminal:
                continue
            rt = team.rt(name)
            if rt.context_read_ms is not None and now - rt.context_read_ms < CONTEXT_POLL_S * 1000.0:
                continue
            rt.context_read_ms = now
            record = roster.read_pane_record(self.session, str(terminal)) or {}
            configured_model = _models.effective_setting(team.roster.get("config"), member)[0]
            try:
                if member.get("kind") == "pi":
                    from . import pi_support

                    data = pi_support.read_snapshot(self.session, member)
                    reading = pi_support.reading(data) if data else None
                    if data:
                        self._poll_pi_compaction(team, member, data, now)
                    elif rt.context is not None:
                        rt.context = None
                        rt.context_severity = None
                        self.who_dirty = True
                        self._stamp_context(team, member, _context.Reading(None, None, "pi-unavailable"), now)
                else:
                    reading = _context.read_member(member.get("kind"), member.get("session"), record,
                                                   home=_context.home_dir(self.env), configured_model=configured_model)
            except Exception as err:  # noqa: BLE001 - a malformed transcript is not fatal
                self.log("{}: cannot read {}'s context: {}".format(team.name, name, err))
                continue
            if reading is None:
                continue
            mtime = self._file_mtime(reading.source)
            encoded = reading.to_json()
            if mtime is not None and rt.context_mtime == mtime and rt.context == encoded:
                continue  # neither the harness reading nor its resolved window changed
            rt.context_mtime = mtime
            previous = rt.context
            session_key = roster.session_key(member.get("session"))
            same_history = previous is not None and rt.context_session == session_key
            rt.context_session = session_key
            rt.context = encoded
            self.who_dirty = True
            open_control = rt.control_pending
            if isinstance(open_control, dict) and open_control.get("action") == "model":
                matches = _models.observed_matches(member.get("kind"), open_control.get("model"), reading.model)
                if member.get("kind") == "pi":
                    matches = bool(data and pi_support.matches_control(data, member, open_control)
                                   and data["at"] >= open_control.get("typed_at", float("inf"))
                                   and data["instance"] != open_control.get("pi_previous_instance")
                                   and (not open_control.get("model") or matches)
                                   and (not open_control.get("effort") or open_control["effort"] == data.get("effort")))
                if matches:
                    self._note_model_applied(team, name, reading.model, now)
            if same_history and member.get("kind") != "pi":
                self._check_context_drop(team, name, reading, previous, now)
            self._stamp_context(team, member, reading, now)
            self._announce_context(team, name, reading)

    def _poll_pi_compaction(self, team: TeamState, member: Dict[str, Any], data: Dict[str, Any], now: float) -> None:
        event = data.get("compact")
        if not event:
            return
        target = team.paths.root / "pi-events.json"
        seen = store.read_json(target, default={})
        if not isinstance(seen, dict):
            seen = {}
        name = str(member["name"])
        key = [member.get("terminal_id"), data["session"], event["id"]]
        if seen.get(name) == key:
            return
        pending = team.rt(name).control_pending
        if pending and pending.get("action") != "compact":
            return  # Defer rather than lose a lifecycle event during another control.
        seen[name] = key
        store.write_json(target, seen)
        from . import pi_support

        if pending and (not pi_support.matches_control(data, member, pending)
                        or event["at"] < pending.get("typed_at", float("inf"))):
            return  # A previous native event cannot complete this control request.
        if event["status"] == "success":
            self._note_compacted(team, name, "Pi native compaction completed")
        elif pending:
            team.rt(name).control_pending = None
            work = team.pending.get(name)
            if work is not None and work.kind == "control":
                if work.attempt_id:
                    team.ledger.record_outcome(work.attempt_id, False, max(0.0, now - (work.landed_ms or now)))
                del team.pending[name]
            self._append_system(team, "typed", "{}: Pi compaction failed or was cancelled".format(name),
                                ["human"], {"member": name, "action": "compact", "result": "failed"})
            self.who_dirty = True

    def _check_context_drop(self, team: TeamState, name: str, reading: "_context.Reading", previous: Optional[Dict[str, Any]], now: float) -> None:
        """A large fall in a member's token count is a compaction happening.

        This is the only completion signal that works for every kind: a turn
        can only ever add to the context, so a reading well below the one taken
        when ``/compact`` was typed means the summary replaced the history.
        Claude also changes its session phase, which ``_note_compacted`` sees
        first; Codex and OpenCode say nothing, and are seen here.
        """
        rt = team.rt(name)
        open_control = rt.control_pending
        before = (open_control or {}).get("used")
        if not isinstance(before, int) or before <= 0:
            before = (previous or {}).get("used") if isinstance(previous, dict) else None
        if reading.used is None or not isinstance(before, int) or before <= 0 or reading.used >= before * CONTROL_DROP_RATIO:
            return
        if isinstance(open_control, dict):
            # A ``clear`` drops the count too, but a clear is proven by the new
            # session, not by the fall; reporting it here would name the wrong
            # thing. Leave it to ``_note_cleared`` or to the observation bound.
            if open_control.get("action") == "compact":
                self._note_compacted(team, name, "{:,} -> {:,} tokens".format(before, reading.used))
            return
        # Nobody on this team asked: the harness compacted on its own, or the
        # operator did it by hand. Worth one line, because a teammate reading
        # the board needs to know the summary is what this member now knows.
        rt.context_severity = None
        self._append_system(team, "context_compacted", "{} compacted its context on its own ({:,} -> {:,} tokens)".format(name, before, reading.used),
                            [name, "human"], {"member": name, "requested_by": None, "detected_by": "token count fell"})
        # Requested or not, the summary is what this member now knows. This
        # branch used to stop at the record, so the harness's own compaction
        # at 90% -- the case the warnings exist to pre-empt -- left a Codex or
        # OpenCode member with nothing typed back.
        self._rebrief_after_compaction(team, name)

    @staticmethod
    def _file_mtime(path: str) -> Optional[float]:
        try:
            return os.stat(path).st_mtime
        except OSError:
            return None

    def _announce_context(self, team: TeamState, name: str, reading: "_context.Reading") -> None:
        """One board record per crossing, addressed to the member and to the team.

        Addressed to the member as well as ``all`` on purpose: a record naming
        nobody is a broadcast the delivery gate holds, so the one agent that
        needs to act on this would never be nudged about it.
        """
        rt = team.rt(name)
        severity = _usage.severity_for(reading.percent)
        if severity not in (_usage.WARNING, _usage.CRITICAL):
            rt.context_severity = None  # dropped back down: the next crossing is news again
            return
        if rt.context_severity == severity or (rt.context_severity == _usage.CRITICAL and severity == _usage.WARNING):
            return
        rt.context_severity = severity
        self._append_system(
            team, "context_high",
            "{} is at {:.0f}% of its context window ({} of {} tokens); finish or hand off, then compact.".format(
                name, reading.percent, "{:,}".format(reading.used), "{:,}".format(reading.window)),
            [name, "all"],
            {"member": name, "percent": round(reading.percent, 1), "used": reading.used, "window": reading.window, "severity": severity},
        )

    def _stamp_context(self, team: TeamState, member: Dict[str, Any], reading: "_context.Reading", now: float) -> None:
        """Publish the reading as a pane token so the Herdr sidebar can show it."""
        pane_id = member.get("pane_id")
        if not isinstance(pane_id, str) or not pane_id:
            return
        rt = team.rt(str(member.get("name")))
        percent = reading.percent
        value = "{}{:.0f}%".format("~" if reading.estimated else "", percent) if percent is not None else None
        severity = _usage.severity_for(percent)
        stamp = "{}:{}".format(severity or _usage.NORMAL, value or "unknown")
        unchanged = rt.context_stamp_value == stamp and rt.context_stamp_ms is not None and now - rt.context_stamp_ms < TASK_RESTAMP_S * 1000.0
        if unchanged:
            return
        try:
            self.api.request("pane.report_metadata", {
                "pane_id": pane_id, "source": roster.TOKEN_SOURCE_CONTEXT,
                "tokens": roster.context_slot_tokens(value, severity), "ttl_ms": CONTEXT_TTL_MS,
            }, timeout=5.0)
            rt.context_stamp_value = stamp
            rt.context_stamp_ms = now
        except HerdrTeamError as err:
            self.log("{}: context token for {} failed: {}".format(team.name, member.get("name"), err.code))

    # -- watch (0.21) ------------------------------------------------------------------

    def refresh_watch(self, now: float) -> None:
        """Stamp the ``team_doing`` sidebar token on every watched agent (contract 14.3).

        Every ``activity.DOING_REFRESH_S`` while the whiteboard layer is on:
        one card per watched agent, built from the ``agent.list`` rows this
        loop already holds and an incremental, bounded read of that agent's
        own conversation store, restamped only when its line changed or its
        TTL needs a refresh. Nothing is read for an agent nobody watches, and
        with the layer off nothing is read at all. The tokens this daemon set
        are cleared when the layer goes off or an agent is unwatched.
        """
        from herdr_team import activity as _activity
        from herdr_team import features as _features

        if self.watch_ms is not None and now - self.watch_ms < _activity.DOING_REFRESH_S * 1000.0:
            return
        self.watch_ms = now
        if not _features.layer_enabled(self.session):
            self._clear_watch_stamps(list(self.watch_stamps))
            return
        entries = _activity.watched(self.session)
        wanted = {entry["terminal_id"] for entry in entries}
        self._clear_watch_stamps([t for t in self.watch_stamps if t not in wanted])
        if self.watch_prune_ms is None or now - self.watch_prune_ms >= WATCH_PRUNE_S * 1000.0:
            self.watch_prune_ms = now
            keep = set(wanted) | {str(m.get("terminal_id")) for t in self.teams.values() for m in t.members() if m.get("terminal_id")}
            _activity.prune_cache(self.session, keep)
        if not entries:
            return
        if self.agents:
            _activity.sync_watch(self.session, self.agents)
        members: Dict[str, Tuple[str, Dict[str, Any]]] = {}
        for team in self.teams.values():
            for member in team.members():
                terminal = member.get("terminal_id")
                if isinstance(terminal, str) and member.get("status") != "left" and member.get("kind") != "human":
                    members.setdefault(terminal, (team.name, member))
        for entry in entries:
            terminal = entry["terminal_id"]
            try:
                card = _activity.card(self.layout, _activity.target_for(entry, members.get(terminal)), now=time.time(),
                                      live=self.agents.get(terminal), env=self.env, watched_ids=wanted)
            except Exception as err:  # noqa: BLE001 - one unreadable transcript must not stop the others
                self.log("watch: cannot read {}: {}: {}".format(entry.get("name") or terminal, type(err).__name__, err))
                continue
            self._stamp_watch(terminal, card, now)

    def _stamp_watch(self, terminal: str, card: Dict[str, Any], now: float) -> None:
        """One ``team_doing`` stamp (or clear) for one watched agent's card."""
        from herdr_team import activity as _activity

        pane = card.get("pane_id") if card.get("state") != "not_running" else None
        value = card.get("doing") if pane else None
        previous = self.watch_stamps.get(terminal)
        if previous is not None and previous[0] != pane:
            self._clear_watch_stamps([terminal])  # the pane moved or the agent exited: clear where it was
            previous = None
        if not isinstance(pane, str) or not pane:
            return
        if value is None and (previous is None or previous[1] is None):
            return  # nothing to say and nothing said
        if previous is not None and previous[1] == value and value is not None and now - previous[2] < WATCH_RESTAMP_S * 1000.0:
            return
        command = _activity.doing_token_commands([dict(card, pane_id=pane, doing=value)])[0]
        try:
            self.api.request("pane.report_metadata", command.params(), timeout=5.0)
        except HerdrTeamError as err:
            self.log("watch: doing token on {} failed: {}".format(pane, err.code))
            return
        self.watch_stamps[terminal] = (pane, value, now)

    def _clear_watch_stamps(self, terminals: List[str]) -> None:
        from herdr_team import activity as _activity

        for terminal in terminals:
            stamp = self.watch_stamps.pop(terminal, None)
            if stamp is not None and stamp[1] is not None:
                _activity.clear_token(self.api, stamp[0])

    def flush_canvas_notices(self, now: float) -> None:
        """Post the pending ``canvas_changed`` summaries whose minute has passed (``canvas.flush_notices``), every 30 s.

        Only for teams whose canvas is on; the canvas is imported lazily and
        any failure is logged, so a broken canvas never touches delivery.
        """
        if self.canvas_notice_ms is not None and now - self.canvas_notice_ms < CANVAS_NOTICE_POLL_S * 1000.0:
            return
        self.canvas_notice_ms = now
        from herdr_team import features as _features

        if not self.teams or not _features.layer_enabled(self.session):
            return
        for team in list(self.teams.values()):
            try:
                if not _features.team_switch(self.session, team.paths, team.roster).on:
                    continue
                from herdr_team import canvas as _canvas

                _canvas.flush_notices(self.layout, team.paths)
            except Exception as err:  # noqa: BLE001 - the canvas is optional; one bad team must not stop the tick
                self.log("{}: canvas notices failed: {}: {}".format(team.name, type(err).__name__, err))

    @staticmethod
    def _keystroke_for(kind: Any, action: str) -> str:
        from herdr_team.cmd_board import control_keystroke

        return control_keystroke(kind, action)

    def _start_control(self, team: TeamState, job: Dict[str, Any], now: float) -> None:
        """Type ``/compact`` or ``/clear`` into a member, once it is safe to.

        The job is only a pointer: the text and the authority come from the
        board record it names, re-validated here, because anything that can
        write the jobs directory could otherwise mint one.
        """
        name = str(job.get("member") or "")
        action = str(job.get("action") or "")
        member = team.member(name)
        if member is None or action not in ("compact", "clear", "model", "restart", "retire"):
            self.log("{}: control job for {!r} refused: unknown member or action".format(team.name, name))
            return
        record = self._board_record(team, job.get("seq"))
        problem = self._control_source_problem(record, name)
        if problem is not None:
            self.log("{}: control job for {} refused: {}".format(team.name, name, problem))
            self._append_system(team, "typed", "{} of {} refused: {}".format(action, name, problem), ["human"], {"member": name})
            return
        control_doc = (record or {}).get("control") if isinstance((record or {}).get("control"), dict) else {}
        latest_doc = store.RosterStore(team.paths).load()
        latest_member = next((m for m in latest_doc.get("members", []) if m.get("name") == name), member)
        mode = _permissions.effective(latest_doc.get("config"), latest_member)
        from herdr_team import staffing
        try:
            if action != "retire":
                staffing.control_guard(latest_doc, latest_member, record or {}, control_doc,
                                       starting=action == "restart" or (action == "clear" and latest_member.get("kind") == "opencode"))
                if (record or {}).get("from") != "human" and (action == "restart" or (action == "clear" and latest_member.get("kind") == "opencode")):
                    staffing.launch_context_guard(roster.Team.from_json(latest_doc), latest_member, self.env)
        except HerdrTeamError as err:
            self._append_system(team, "typed", "{} of {} refused: {}".format(action, name, err.code), ["human"], {"member": name})
            return
        extra: Dict[str, Any] = {}
        if action == "retire":
            current = roster.Team.from_json(latest_doc)
            attempt = staffing.attempts(current).get(control_doc.get("request_id")) or {}
            holders = current.managers()
            by_manager = any(holder.status in ("active", "starting") and (record.get("from"), record.get("from_terminal"), record.get("from_gen")) == (holder.name, holder.terminal_id, holder.generation) for holder in holders)
            owned = latest_member.get("staffing") or {}
            from herdr_team import work as staffing_work
            busy_work = any(i.owner == name and i.status in staffing_work.ACTIVE + (staffing_work.STATUS_ASSIGNED,) for i in staffing_work.load(team.paths).values())
            if (not owned or owned.get("request_id") != control_doc.get("request_id") or attempt.get("phase") != "retiring"
                    or latest_member.get("manager") or busy_work or not (record.get("from") == "human" or by_manager)
                    or (latest_member.get("terminal_id"), latest_member.get("generation")) != (control_doc.get("terminal_id"), control_doc.get("generation"))
                    or control_doc.get("exit") != _models.exit_keystroke(latest_member.get("kind"))):
                self._append_system(team, "typed", "retirement of {} refused: ownership/identity changed".format(name), ["human"], {"member": name})
                return
            lines = [control_doc["exit"]]
            extra = {"request_id": control_doc["request_id"], "terminal_id": control_doc["terminal_id"], "generation": control_doc["generation"]}
        elif action == "model":
            # The lines come from the record, which the origin check above vouched for.
            lines = [str(k).strip() for k in (control_doc.get("keystrokes") or []) if str(k).strip()]
            kind = str(member.get("kind") or "")
            if kind == "opencode" or member.get("staffing"):
                expected = _models.live_keystrokes(kind, control_doc.get("model"), control_doc.get("effort"))
                if expected != lines:
                    lines = []
            else:
                lines = [line for line in lines if line.startswith("/")]
            if not lines:
                self._append_system(team, "typed", "model change of {} refused: nothing to type".format(name), ["human"], {"member": name})
                return
            extra = {"model": control_doc.get("model"), "effort": control_doc.get("effort"),
                     "setting": control_doc.get("setting"), "brief_after": bool(control_doc.get("brief_after")),
                     "restarted": bool(control_doc.get("restarted"))}
        elif action == "restart":
            exit_key = str(control_doc.get("exit") or "").strip()
            raw_argv = control_doc.get("argv")
            raw_preserved = control_doc.get("preserved")
            raw_after = control_doc.get("after")
            argv = [str(a) for a in raw_argv if str(a)] if isinstance(raw_argv, list) else []
            preserved = [str(a) for a in raw_preserved if str(a)] if isinstance(raw_preserved, list) else []
            after = [str(k).strip() for k in raw_after if str(k).strip()] if isinstance(raw_after, list) else []
            kind = str(member.get("kind") or "")
            profile = control_doc.get("profile") if isinstance(control_doc.get("profile"), str) and control_doc.get("profile") else None
            try:
                expected_exit = _models.exit_keystroke(kind)
                safe_preserved = _models.preserved_launch_args(kind, [kind] + preserved, mode, profile)
                # ``restore --refresh-flags`` is the one restart whose whole purpose is that
                # the live command line lacks the canvas flags, so it cannot carry them over
                # and says so with ``mcp: true``. The spec is read here, from this team's own
                # switch, never from the record: a record that could name its own MCP server
                # would be a way to point a member's tools somewhere else.
                from herdr_team import features as _features_restart

                spec = _features_restart.mcp_spec(self.layout, team.paths, write=False) if control_doc.get("mcp") else None
                expected_argv = _models.restart_argv(
                    kind, member.get("session"), control_doc.get("model"), control_doc.get("effort"),
                    [kind] + preserved, permissions=mode, profile=profile, mcp=spec,
                )
            except HerdrTeamError:
                expected_exit, expected_argv, safe_preserved = "", [], []
            expected_after = _models.post_start_keystrokes(kind, control_doc.get("effort"))
            if (exit_key != expected_exit or preserved != safe_preserved
                    or argv != expected_argv or after != expected_after):
                self._append_system(team, "typed", "restart of {} refused: control does not match its recorded session and setting".format(name), ["human"], {"member": name})
                return
            lines = [exit_key]
            extra = {"permissions": mode, "model": control_doc.get("model"), "effort": control_doc.get("effort"), "argv": argv,
                     "preserved": preserved, "after": after, "session": member.get("session"), "profile": profile}
        else:
            try:
                kind = str(member.get("kind") or "")
                lines = [self._keystroke_for(kind, action)]
            except HerdrTeamError as err:
                self.log("{}: {}".format(team.name, err.message))
                self._append_system(team, "typed", "{} of {} refused: {}".format(action, name, err.code), ["human"], {"member": name})
                return
            if action == "clear" and kind == "opencode":
                model, effort = _models.effective_setting(team.roster.get("config"), member)
                current_argv = self._foreground_argv(member)
                extra = {"fresh_restart": True, "permissions": mode, "model": model, "effort": effort,
                         "setting": _models.label(model, effort),
                         "argv": _models.fresh_argv(kind, model, effort, current_argv, permissions=mode,
                                                    profile=latest_member.get("profile") if isinstance(latest_member.get("profile"), str) else None),
                         "after": _models.post_start_keystrokes(kind, effort)}
        pending = Pending(first_ms=now, kind="control", lines=list(lines), force=True, seqs=[])
        pending.control = dict({"action": action, "keystroke": lines[0], "keystrokes": list(lines), "requested_by": (record or {}).get("from"), "kind": member.get("kind"), "source_seq": (record or {}).get("seq")}, **extra)
        team.pending[name] = pending
        self.log("{}: {} queued for {} ({})".format(team.name, action, name, "; ".join(repr(k) for k in lines)))

    @staticmethod
    def _control_source_problem(record: Optional[Dict[str, Any]], member: str) -> Optional[str]:
        """Why this control record is not trustworthy, or None.

        Mirrors ``say_source_problem``: the record must be a direct line to this
        member carrying a control block, from a verified origin.
        """
        if not isinstance(record, dict):
            return "no board record"
        if record.get("kind") != "direct":
            return "record is not a direct line"
        if list(record.get("to") or []) != [member]:
            return "record is not addressed to {}".format(member)
        if not isinstance(record.get("control"), dict):
            return "record carries no control block"
        origin = record.get("origin") if isinstance(record.get("origin"), dict) else {}
        if record.get("from") == "human":
            # The operator's rule, the one the CLI's gate already applied: console, popup,
            # a verified shell, or outside Herdr. Requiring ``verified`` here refused the
            # outside-shell route the README recommends, after the CLI said "queued" (E2E,
            # 2026-09-23). Notifier-written origins (schedule, remote) never qualify.
            if not _identity.human_origin_ok(origin):
                return "record origin is unverified"
        elif origin.get("verified") is not True:
            return "record origin is unverified"
        return None

    def _send_control(self, team: TeamState, member: Dict[str, Any], pending: Pending, snapshot: Any, now: float) -> None:
        """Type one control keystroke into an idle member: the text, then Enter.

        Not ``agent.prompt``. That call sends a bracketed paste, and a TUI
        agent reads a pasted ``/compact`` as literal text rather than as its
        own command, so the slash command would arrive as a prompt saying
        "/compact" and be answered instead of run. ``pane.send_text`` writes
        the bytes a keyboard would and ``pane.send_keys`` submits them, which
        is the only faithful way to press a key on another agent's behalf.

        The pane id comes from the snapshot the gate just validated, never
        from the roster: the two are re-checked against each other in
        ``_assert_roster_terminal`` above, and this is the copy that was
        proven to still hold the member.
        """
        name = str(member["name"])
        rt = team.rt(name)
        control = dict(pending.control or {})
        submitted_at = time.time()
        pi_previous_instance = None
        if member.get("kind") == "pi":
            from . import pi_support

            pi_previous_instance = (pi_support.read_snapshot(self.session, member) or {}).get("instance")
        action = str(control.get("action") or "")
        if member.get("staffing") and action in ("model", "restart", "clear", "retire"):
            from herdr_team import staffing
            latest = store.RosterStore(team.paths).load()
            row = next((m for m in latest.get("members", []) if m.get("name") == name), {})
            record = self._board_record(team, control.get("source_seq")) or {}
            holders = roster.Team.from_json(latest).managers()
            if action == "retire":
                owned = row.get("staffing") or {}
                attempt = staffing.attempts(roster.Team.from_json(latest)).get(owned.get("request_id")) or {}
                by_manager = any(holder.status in ("active", "starting") and (record.get("from"), record.get("from_terminal"), record.get("from_gen")) == (holder.name, holder.terminal_id, holder.generation) for holder in holders)
                from herdr_team import work as staffing_work
                busy_work = any(i.owner == name and i.status in staffing_work.ACTIVE + (staffing_work.STATUS_ASSIGNED,) for i in staffing_work.load(team.paths).values())
                if (attempt.get("phase") != "retiring" or row.get("terminal_id") != member.get("terminal_id") or row.get("generation") != member.get("generation")
                        or busy_work or not (record.get("from") == "human" or by_manager)):
                    self._finish_pending(team, name, pending, "typed", "retire refused: worker identity changed")
                    return
            else:
                try:
                    staffing.control_guard(latest, row, record, control, starting=action == "restart" or bool(control.get("fresh_restart")))
                    if record.get("from") != "human" and (action == "restart" or control.get("fresh_restart")):
                        staffing.launch_context_guard(roster.Team.from_json(latest), row, self.env)
                except HerdrTeamError as err:
                    self._finish_pending(team, name, pending, "typed", "control refused: " + err.code)
                    return
        if action == "restart" or control.get("fresh_restart"):
            doc = store.RosterStore(team.paths).load()
            row = next((m for m in doc.get("members", []) if m.get("name") == name), {})
            if _permissions.effective(doc.get("config"), row) != control.get("permissions", "yolo"):
                self._finish_pending(team, name, pending, "typed", "{} of {} refused: permissions changed; request it again".format(action, name))
                return
        keystrokes = [str(k) for k in (control.get("keystrokes") or []) if str(k)] or ([str(control.get("keystroke"))] if control.get("keystroke") else [])
        keystroke = " then ".join(keystrokes)
        pane_id = str(snapshot.pane_id or member.get("pane_id") or "")
        if not action or not keystrokes or not pane_id:
            self._finish_pending(team, name, pending, "typed", "{} of {} refused: nothing to type".format(action or "control", name))
            return
        pending.attempts += 1
        pending.gate_seq = snapshot.state_change_seq
        attempt_id = "{}-{}-{}".format(name, int(time.time() * 1000), pending.attempts)
        team.ledger.record_intent(Attempt(
            id=attempt_id, member=name, kind=str(member.get("kind")), seqs=[],
            hook_authority=bool(snapshot.screen_detection_skipped), weak_idle=False, focused=bool(snapshot.focused),
            prompt_line_empty=not snapshot.prompt_line, gate_ms=max(0.0, now - (snapshot.stable_since_ms or now)),
            queue_ms=max(0.0, now - pending.first_ms), attempts=pending.attempts,
            manifest_source=(snapshot.explain or {}).get("manifest_source") if isinstance(snapshot.explain, dict) else None,
            extra={"delivery": "control", "action": action, "keystroke": keystroke, "pane_id": pane_id, "terminal_id": snapshot.terminal_id},
        ))
        pending.attempt_id = attempt_id
        rt.in_flight = True
        try:
            if self.dry_nudge:
                self.log("{}: DRY {} of {} ({}): {!r}".format(team.name, action, name, pane_id, keystroke))
                result, details = RESULT_DRY, {"text": keystroke}
            else:
                try:
                    if control.get("fresh_restart"):
                        width = self._pane_layout_width(pane_id)
                        if width < OPENCODE_FRESH_TUI_MIN_WIDTH:
                            result, details = RESULT_REFUSED, {
                                "code": "pane_too_narrow",
                                "message": "OpenCode needs a wider pane to clear safely (layout width {}; minimum {})".format(
                                    width, OPENCODE_FRESH_TUI_MIN_WIDTH),
                            }
                        else:
                            result, details = RESULT_LANDED_WORKING, {}
                    else:
                        result, details = RESULT_LANDED_WORKING, {}
                    if result == RESULT_LANDED_WORKING:
                        for index, line in enumerate(keystrokes):
                            if index:
                                self.control_gap_sleep(CONTROL_LINE_GAP_S)
                            result, details = self._type_keystroke(pane_id, line)
                            if result != RESULT_LANDED_WORKING:
                                break
                except HerdrTeamError as err:
                    result, details = RESULT_TRANSIENT, {"code": err.code, "message": err.message}
        finally:
            rt.in_flight = False
        team.ledger.record_result(attempt_id, result, details)
        if result not in (RESULT_LANDED_WORKING, RESULT_DRY):
            if result == RESULT_REFUSED:
                self._finish_pending(team, name, pending, "typed", "{} of {} refused: {}".format(
                    action, name, details.get("message") or details.get("code") or "unsafe pane layout"))
                return
            pending.transient_failures += 1
            backoff = min(TRANSIENT_BACKOFF_MAX_S, TRANSIENT_BACKOFF_MIN_S * (2 ** (pending.transient_failures - 1)))
            pending.next_eligible_ms = now + backoff * 1000.0
            self.log("{}: {} of {} failed: {} {}".format(team.name, action, name, result, json.dumps(details, ensure_ascii=False)[:200]))
            if pending.attempts >= 3:
                self._finish_pending(team, name, pending, "typed", "{} of {} failed: {}".format(action, name, details.get("code") or result))
                self._brief_after_control(team, name, control, now)
            return
        pending.landed_ms = now
        rt.last_nudge_ms = now
        self.global_last_nudge_ms = now
        used = (rt.context or {}).get("used")
        rt.control_pending = {
            "action": action, "requested_by": control.get("requested_by") or "human",
            "typed_ms": now, "typed_at": submitted_at, "used": used if isinstance(used, int) else None,
            "terminal_id": member.get("terminal_id"), "native_session": (member.get("session") or {}).get("value"),
            "pi_previous_instance": pi_previous_instance,
            "session": roster.short_session(member.get("session")),
            "model": control.get("model"), "effort": control.get("effort"),
            "setting": control.get("setting"), "kind": control.get("kind") or member.get("kind"),
            "brief_after": bool(control.get("brief_after")), "restarted": bool(control.get("restarted")),
            "request_id": control.get("request_id"),
        }
        self.log("{}: typed {!r} into {} ({}); waiting for the effect".format(team.name, keystroke, name, pane_id))
        self._append_system(team, "typed", "{} typed into {}, asked by {}".format(keystroke, name, rt.control_pending["requested_by"]),
                            [name], {"member": name, "action": action, "keystroke": keystroke, "keystrokes": keystrokes})
        self.who_dirty = True
        if action == "restart":
            rt.restart = {"phase": "exiting", "since_ms": now, "argv": list(control.get("argv") or []), "kind": str(member.get("kind") or ""),
                          "pane_id": pane_id, "model": control.get("model"), "effort": control.get("effort"),
                          "after": list(control.get("after") or []), "requested_by": rt.control_pending["requested_by"],
                          "session": control.get("session"), "permissions": control.get("permissions", "yolo"),
                          "profile": control.get("profile"), "source_seq": control.get("source_seq")}
        elif action == "clear" and control.get("fresh_restart"):
            rt.restart = {"phase": "exiting", "since_ms": now, "action": "clear",
                          "argv": list(control.get("argv") or []), "kind": str(member.get("kind") or ""),
                          "pane_id": pane_id, "model": control.get("model"), "effort": control.get("effort"),
                          "after": list(control.get("after") or []), "requested_by": rt.control_pending["requested_by"],
                          "session": member.get("session"), "permissions": control.get("permissions", "yolo"),
                          "source_seq": control.get("source_seq")}
        elif action == "model" and not control.get("model"):
            # Effort alone has no observable: the transcript records the model,
            # not the thinking budget. Typed is as far as this can be proven.
            self._note_model_applied(team, name, None, now)

    def _type_keystroke(self, pane_id: str, keystroke: str) -> Tuple[str, Dict[str, Any]]:
        """``pane.send_text``, a short TUI settle, then Enter; either API failure is one failure."""
        t0 = time.monotonic()
        try:
            self.api.request("pane.send_text", {"pane_id": pane_id, "text": keystroke}, timeout=PROMPT_TIMEOUT_S)
            self.control_gap_sleep(CONTROL_SUBMIT_GAP_S)
            self.api.request("pane.send_keys", {"pane_id": pane_id, "keys": ["enter"]}, timeout=PROMPT_TIMEOUT_S)
        except HerdrTeamError as err:
            return RESULT_TRANSIENT, {"elapsed_ms": (time.monotonic() - t0) * 1000.0, "code": err.code, "message": err.message}
        return RESULT_LANDED_WORKING, {"elapsed_ms": (time.monotonic() - t0) * 1000.0}

    def _control_observed(self, team: TeamState, name: str, action: str, note: str, now: float) -> bool:
        """Close the open ``compact``/``clear`` job for ``name``: its effect is visible.

        Returns True when there was one, so the caller can say who asked for
        what just happened rather than reporting it as something the agent did
        to itself.
        """
        rt = team.rt(name)
        open_control = rt.control_pending
        if not isinstance(open_control, dict) or open_control.get("action") != action:
            return False
        rt.control_pending = None
        pending = team.pending.get(name)
        if pending is not None and pending.kind == "control":
            if pending.attempt_id:
                team.ledger.record_outcome(pending.attempt_id, True, max(0.0, now - (pending.landed_ms or now)))
            del team.pending[name]
        self.log("{}: {} of {} took effect ({})".format(team.name, action, name, note))
        self.who_dirty = True
        return True

    def _note_cleared(self, team: TeamState, name: str, shown: Any, note: str = "new session") -> bool:
        """Say a restart was a requested ``clear``, when it was one.

        A deliberate clear and a crash look identical from outside: both mint a
        session and lose the agent's memory. Only the open job tells them
        apart, so the record is written here rather than left to read as an
        unexplained restart.
        """
        now = self.now_ms()
        rt = team.rt(name)
        by = str((rt.control_pending or {}).get("requested_by") or "human")
        if not self._control_observed(team, name, "clear", note, now):
            return False
        self._append_system(team, "context_cleared", "{}'s context was cleared, asked by {}".format(shown, by), [str(shown), "all"],
                            {"member": str(shown), "requested_by": by})
        return True

    def _bootstrap_codex_clear(self, team: TeamState, member: Dict[str, Any], now: float) -> None:
        """Brief a reset Codex session so it can report the new session id.

        Codex ``/new`` returns to an empty, idle prompt before creating a new
        rollout. Waiting for that rollout before sending the first prompt is a
        deadlock. The post-command working/idle sequence is the effect signal;
        the regular briefing is then the first prompt in the new session.
        """
        name = str(member.get("name") or "")
        if not name or not self._note_cleared(team, name, name, "Codex /new returned idle"):
            return
        rt = team.rt(name)
        rt.clear_bootstrap = True
        rt.context = None
        rt.context_session = None
        rt.context_mtime = None
        rt.context_severity = None
        rt.context_read_ms = now
        pane_id = member.get("pane_id")
        if isinstance(pane_id, str):
            self._clear_tokens(pane_id)
        self._enqueue_briefing(team, member, now)

    def _note_compacted(self, team: TeamState, name: str, note: str) -> None:
        """One record for a compaction, whoever asked for it."""
        now = self.now_ms()
        rt = team.rt(name)
        by = str((rt.control_pending or {}).get("requested_by") or "")
        requested = self._control_observed(team, name, "compact", note, now)
        rt.context_severity = None  # whatever it was full of is gone; the next crossing is news again
        text = "{} compacted its context{}; what it knows is now a summary".format(name, ", asked by {}".format(by) if requested and by else "")
        self._append_system(team, "context_compacted", text, [name, "human"],
                            {"member": name, "requested_by": by if requested else None, "detected_by": note})
        self._rebrief_after_compaction(team, name)

    def _rebrief_after_compaction(self, team: TeamState, name: str) -> None:
        """Brief a member again once its context has been summarised away.

        Claude reaches this through its session phase change, which
        ``_apply_changes`` handles and which clears ``briefed_at`` before this
        runs, so the guard below makes that path a no-op. Codex and OpenCode
        report no phase at all and are seen only by their token count falling:
        until this, they were never re-briefed, so the two kinds with no hooks
        -- the ones for which the typed line is the only channel there is --
        were exactly the ones that got nothing back after a compaction.

        The re-brief is the SHORT reminder (``nudge.compact_reminder``), not the
        full briefing: a long-running member compacts every few minutes, and the
        full text was re-injected each time (2026-12-11, git-pm: three full
        briefings in one generation in 35 minutes).
        """
        member = team.member(name)
        if member is None or member.get("kind") == "human" or not member.get("terminal_id"):
            return
        if member.get("briefed_at") is None:
            return  # a briefing is already pending; do not queue a second
        self._apply_changes(team, [(name, {"briefed_at": None})])
        fresh = team.member(name)
        if fresh is not None:
            self._enqueue_briefing(team, fresh, self.now_ms(), compact=True)

    #: Patched in tests; the pause between two control lines.
    control_gap_sleep = staticmethod(time.sleep)

    def _note_model_applied(self, team: TeamState, name: str, observed: Optional[str], now: float) -> None:
        """Close an open ``model`` job: the transcript reports the model, or only the effort was changed."""
        rt = team.rt(name)
        control = dict(rt.control_pending or {})
        wanted = control.get("setting") or _models.label(control.get("model"), control.get("effort"))
        if not self._control_observed(team, name, "model", "transcript reports {}".format(observed) if observed else "effort typed", now):
            return
        if observed:
            text = "{} now runs {}".format(name, observed)
        elif control.get("kind") == "opencode":
            text = "{}{} now runs {} (variant selected in OpenCode)".format(name, " restarted and" if control.get("restarted") else "", wanted)
        else:
            text = "{} now runs {} (effort typed; not observable in the transcript)".format(name, wanted)
        self._append_system(team, "model_applied", text, [name, "all"], {"member": name, "observed": observed, "setting": wanted,
                                                                                  "restarted": bool(control.get("restarted"))})
        self._brief_after_control(team, name, control, now)

    def _brief_after_control(self, team: TeamState, name: str, control: Dict[str, Any], now: float) -> None:
        """Resume a deferred briefing after OpenCode's post-start variant picker."""
        if not control.get("brief_after"):
            return
        member = team.member(name)
        if member is not None:
            self._enqueue_briefing(team, member, now)

    def _queue_configured_opencode_variant(self, team: TeamState, name: str, now: float,
                                           requested_by: str, brief_after: bool) -> bool:
        """Apply a member's recorded OpenCode variant after a process/session start.

        OpenCode's full TUI accepts the model on argv but exposes effort only
        through ``/variants``. A rebind with the same session id still needs
        this step because another member may have changed the shared last-used
        variant since this process last ran.
        """
        member = team.member(name)
        if member is None or member.get("kind") != "opencode" or name in team.pending:
            return False
        model, effort = _models.effective_setting(team.roster.get("config"), member)
        lines = _models.post_start_keystrokes("opencode", effort)
        if not lines:
            return False
        pending = Pending(first_ms=now, kind="control", lines=lines, force=True, seqs=[])
        pending.control = {"action": "model", "keystroke": lines[0], "keystrokes": lines,
                           "requested_by": requested_by, "kind": "opencode", "model": None,
                           "effort": effort, "setting": _models.label(model, effort),
                           "restarted": True, "brief_after": bool(brief_after)}
        team.pending[name] = pending
        self.log("{}: {} returned; selecting its recorded OpenCode variant ({})".format(
            team.name, name, "; ".join(repr(k) for k in lines)))
        self.who_dirty = True
        return True

    def advance_restarts(self, now: float) -> None:
        for team in list(self.teams.values()):
            for name, rt in list(team.runtime.items()):
                if isinstance(rt.restart, dict):
                    try:
                        self._advance_restart(team, name, rt, now)
                    except Exception as err:  # noqa: BLE001 - one member's restart must not stop the tick
                        self.log("{}: restart of {} failed: {}: {}".format(team.name, name, type(err).__name__, err))
                        self._restart_failed(team, name, rt, "{}: {}".format(type(err).__name__, err), now)

    def _advance_restart(self, team: TeamState, name: str, rt: MemberRuntime, now: float) -> None:
        """One step of exit -> start -> wait for the session to come back."""
        from herdr_team import swap
        latest = swap.current(team.paths, name)
        if latest.get("swap") != (team.member(name) or {}).get("swap"):
            self._reload_roster(team)
            return
        if swap.active(latest):
            return
        state = rt.restart or {}
        phase = state.get("phase")
        pane_id = str(state.get("pane_id") or "")
        if phase == "exiting":
            if now - float(state.get("since_ms") or now) > RESTART_EXIT_S * 1000.0:
                self._restart_failed(team, name, rt, "did not exit within {:.0f}s".format(RESTART_EXIT_S), now)
                return
            pane = self._pane_row(pane_id)
            if pane is None or pane.get("agent"):
                return  # still up, or not readable yet
            argv = [str(a) for a in state.get("argv") or []]
            # ``agent start`` runs the kind's own binary; the resume argv's first word is that binary.
            # Serialize policy writes with launch submission; a changed setting
            # cancels this queued restart rather than reviving its old bypass.
            try:
                with store.FileLock(team.paths.root / "restore.lock", timeout=0, code="permissions_busy"):
                    doc = store.RosterStore(team.paths).load()
                    row = next((m for m in doc.get("members", []) if m.get("name") == name), {})
                    from herdr_team import staffing
                    if state.get("requested_by") != "human":
                        source = self._board_record(team, state.get("source_seq")) or {}
                        staffing.control_guard(doc, row, source, state, starting=True)
                        staffing.launch_context_guard(roster.Team.from_json(doc), row, self.env)
                    if _permissions.effective(doc.get("config"), row) != state.get("permissions", "yolo"):
                        self._restart_failed(team, name, rt, "permissions changed; resume the member with its saved setting", now)
                        return
                    handle = _launch.start_agent_async(self.api, name, str(state.get("kind") or ""), pane_id, args=argv[1:])
            except HerdrTeamError as err:
                if err.code == "permissions_busy":
                    return
                raise
            state.update({"phase": "starting", "started_ms": now, "handle": handle})
            phase = "starting"
            self.log("{}: {} exited; starting again: {}".format(team.name, name, " ".join(handle.argv)))
            # fall through: a start that already finished (a synchronous API) is judged now, not next tick
        if phase == "starting":
            handle = state.get("handle")
            if handle is not None and handle.done():
                ok, text = handle.result()
                state["handle"] = None
                if not ok and _launch.name_held_by_own_pane(text, pane_id):
                    first = state.get("name_wait_ms")
                    if first is None:
                        state["name_wait_ms"] = now
                        self.log("{}: {}'s name is still held by the agent that just exited; starting it again shortly".format(team.name, name))
                    if now - float(state.get("name_wait_ms") or now) < RESTART_NAME_WAIT_S * 1000.0:
                        state["phase"] = "exiting"  # the pane is empty, so the next tick starts it again
                        return
                if not ok:
                    self._restart_failed(team, name, rt, "agent start failed: {}".format(text[:200] or "unknown error"), now)
                    return
                state["phase"] = "started"
                phase = "started"
                self.log("{}: {} is back; waiting for it to report its session".format(team.name, name))
        if phase == "started":
            # A successful resume normally returns the *same* harness session
            # on the same terminal. Reconciliation therefore has no roster
            # field to change and cannot be the only completion signal. We
            # observed this pane become empty before launching it, so a fresh,
            # ready AgentInfo with the requested kind and recorded session is
            # proof that the replacement process is the intended one.
            member = team.member(name)
            agent = self.fresh_agent(pane_id)
            live_session = roster.session_of(agent)
            expected_session = state.get("session") or (member.get("session") if member is not None else None)
            if state.get("action") == "clear":
                session_ok = live_session is None or not roster.same_session_value(expected_session, live_session)
            else:
                session_ok = live_session is None or roster.same_session_value(expected_session, live_session)
            if (member is not None and agent is not None
                    and agent.get("pane_id") == pane_id
                    and agent.get("agent") == state.get("kind")
                    and agent.get("name") == name
                    and not agent.get("launch_pending")
                    and session_ok):
                self._note_restart_done(team, name, {}, now)
                return
        if phase in ("starting", "started") and now - float(state.get("started_ms") or now) > RESTART_START_S * 1000.0:
            self._restart_failed(team, name, rt, "did not come back within {:.0f}s".format(RESTART_START_S), now)

    def _pane_row(self, pane_id: str) -> Optional[Dict[str, Any]]:
        try:
            result = self.api.request("pane.get", {"pane_id": pane_id}, timeout=5.0)
        except HerdrTeamError:
            return None
        pane = result.get("pane") if isinstance(result, dict) else None
        return pane if isinstance(pane, dict) else None

    def _foreground_argv(self, member: Dict[str, Any]) -> Optional[List[str]]:
        """Best-effort live harness argv for a controlled process restart."""
        pane_id = member.get("pane_id")
        if not isinstance(pane_id, str) or not pane_id:
            return None
        try:
            result = self.api.request("pane.process_info", {"pane_id": pane_id}, timeout=5.0)
        except HerdrTeamError:
            return None
        info = result.get("process_info") if isinstance(result, dict) else None
        processes = info.get("foreground_processes") if isinstance(info, dict) else None
        return _models.foreground_argv(member.get("kind"), processes)

    def _pane_layout_width(self, pane_id: str) -> int:
        """Return ``pane_id``'s layout width, or reject a malformed response."""
        result = self.api.request("pane.layout", {"pane_id": pane_id}, timeout=5.0)
        layout = result.get("layout") if isinstance(result, dict) else None
        if not isinstance(layout, dict):
            raise HerdrTeamError("herdr_protocol", "pane.layout returned no layout", EXIT_UNREACHABLE,
                                 {"method": "pane.layout", "pane_id": pane_id})
        panes = layout.get("panes")
        if isinstance(panes, list):
            for pane in panes:
                if not isinstance(pane, dict) or pane.get("pane_id") != pane_id:
                    continue
                rect = pane.get("rect")
                width = rect.get("width") if isinstance(rect, dict) else None
                if isinstance(width, int) and not isinstance(width, bool) and width > 0:
                    return width
        raise HerdrTeamError("herdr_protocol", "pane.layout returned no width for {}".format(pane_id),
                             EXIT_UNREACHABLE, {"method": "pane.layout", "pane_id": pane_id})

    def _restart_failed(self, team: TeamState, name: str, rt: MemberRuntime, why: str, now: float) -> None:
        state = rt.restart or {}
        rt.restart = None
        rt.control_pending = None
        pending = team.pending.get(name)
        if pending is not None and pending.kind == "control":
            self._finish_pending(team, name, pending, "typed", "restart of {} failed: {}".format(name, why))
        self._append_system(team, "restart_failed", "{}'s restart failed: {}. Bring it back with: herdr-synapse resume {}".format(name, why, name),
                            ["human", "all"], {"member": name, "why": why, "setting": _models.label(state.get("model"), state.get("effort"))})
        self.who_dirty = True

    def _note_restart_done(self, team: TeamState, name: str, update: Dict[str, Any], now: float) -> None:
        """The controlled agent is ready again: complete its restart or fresh clear."""
        rt = team.rt(name)
        state = rt.restart or {}
        rt.restart = None
        setting = _models.label(state.get("model"), state.get("effort"))
        if state.get("action") == "clear":
            if not self._note_cleared(team, name, name, "fresh OpenCode process ready"):
                return
            rt.clear_bootstrap = True
            rt.context = None
            rt.context_session = None
            rt.context_mtime = None
            rt.context_severity = None
            rt.context_read_ms = now
            member = team.member(name)
            if member is not None and isinstance(member.get("pane_id"), str):
                self._clear_tokens(str(member["pane_id"]))
            after = [str(line) for line in state.get("after") or [] if str(line)]
            if after:
                pending = Pending(first_ms=now, kind="control", lines=after, force=True, seqs=[])
                pending.control = {"action": "model", "keystroke": after[0], "keystrokes": after,
                                   "requested_by": state.get("requested_by") or "human", "kind": state.get("kind"),
                                   "model": None, "effort": state.get("effort"), "setting": setting,
                                   "restarted": True, "brief_after": True}
                team.pending[name] = pending
                self.log("{}: {} cleared; selecting its OpenCode variant ({})".format(
                    team.name, name, "; ".join(repr(line) for line in after)))
            elif member is not None:
                self._enqueue_briefing(team, member, now)
            self.who_dirty = True
            return
        if state.get("kind") == "pi":
            # Readiness proves a resumed process, not the requested model/effort.
            # Wait for its fresh native report; a clamped thinking level must
            # not be reported as successfully applied.
            if rt.control_pending is not None:
                rt.control_pending.update(action="model", kind="pi", restarted=True,
                                          typed_at=time.time(),
                                          brief_after=update.get("briefed_at", False) is None)
            pending = team.pending.get(name)
            if pending is not None and pending.control is not None:
                pending.control["action"] = "model"
            rt.context_read_ms = None
            self.who_dirty = True
            return
        self._control_observed(team, name, "restart", "session resumed", now)
        after = [str(line) for line in state.get("after") or [] if str(line)]
        if after:
            pending = Pending(first_ms=now, kind="control", lines=after, force=True, seqs=[])
            pending.control = {"action": "model", "keystroke": after[0], "keystrokes": after,
                               "requested_by": state.get("requested_by") or "human", "kind": state.get("kind"),
                               "model": None, "effort": state.get("effort"), "setting": setting,
                               "restarted": True, "brief_after": update.get("briefed_at", False) is None}
            team.pending[name] = pending
            self.log("{}: {} resumed; selecting its OpenCode variant ({})".format(team.name, name, "; ".join(repr(k) for k in after)))
            self.who_dirty = True
            return
        with_profile = " as profile {}".format(state.get("profile")) if isinstance(state.get("profile"), str) and state.get("profile") else ""
        self._append_system(team, "model_applied", "{} restarted with {}{} (its session was resumed, asked by {})".format(
            name, setting or "its recorded setting", with_profile, state.get("requested_by") or "human"),
                            [name, "all"], {"member": name, "setting": setting, "restarted": True})
        if update.get("briefed_at", False) is None:
            try:
                roster.write_briefing_job(team.paths, str(update.get("name", name)))
            except HerdrTeamError as err:
                self.log("{}: could not enqueue a briefing for {}: {}".format(team.name, name, err.code))

    def _restarting(self, team: TeamState, name: str) -> bool:
        rt = team.runtime.get(name)
        return rt is not None and isinstance(rt.restart, dict)

    def _control_unobserved(self, team: TeamState, name: str, pending: Pending, now: float) -> None:
        """The keystroke landed but nothing changed within ``CONTROL_OBSERVE_S``."""
        rt = team.rt(name)
        control = dict(rt.control_pending or pending.control or {})
        action = str((pending.control or {}).get("action") or "control")
        rt.control_pending = None
        if action == "model":
            self._finish_pending(team, name, pending, "typed", "model change of {} was typed but the transcript has not shown the new model in {:.0f}s".format(name, CONTROL_OBSERVE_S))
            self._brief_after_control(team, name, control, now)
            return
        self._finish_pending(team, name, pending, "typed", "{} of {} was typed but no effect was seen in {:.0f}s".format(action, name, CONTROL_OBSERVE_S))

    def _board_record(self, team: TeamState, seq: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(seq, int):
            return None
        try:
            for record in store.BoardStore(team.paths).read(since_seq=seq - 1):
                if record.get("seq") == seq:
                    return record
        except HerdrTeamError:
            return None
        return None

    def sweep_all_unread(self, now: float) -> None:
        """Run the unread sweep for every team; one bad team never stops the rest."""
        for name, team in list(self.teams.items()):
            try:
                self.sweep_unread(team, now)
            except Exception as err:  # noqa: BLE001 - F-07: the daemon must outlive one bad file/event
                # The dict key, not ``team.name``: a team object broken enough to
                # raise here is broken enough to have no usable name either.
                self.log("{}: unread sweep failed: {}: {}".format(name, type(err).__name__, err))

    def sweep_unread(self, team: TeamState, now: float) -> None:
        """Nudge an idle member holding mail that nothing else will ever wake it for.

        A post addressed to ``all`` creates no pending entry unless it is urgent
        or the operator wrote it, and every agent-side read path is
        turn-triggered: the Claude hooks need a session event, a submitted
        prompt, or a turn ending, and other kinds have no hooks at all. So an
        idle agent whose only unread mail was a teammate's broadcast stayed
        asleep indefinitely. Measured on a live team: a member's broadcast took
        a median of 42 minutes to reach everyone, and 11 of 47 never did.

        The sweep does not make broadcasts interrupt. It creates an ordinary
        non-urgent pending, so every gate still applies, and it does so at most
        once per ``IDLE_SWEEP_AFTER_S`` per member, so a chatty team costs one
        nudge per member per interval rather than one per post.
        """
        if team.sweep_scanned_ms is not None and now - team.sweep_scanned_ms < IDLE_SWEEP_POLL_S * 1000.0:
            return
        team.sweep_scanned_ms = now
        for member in team.members():
            if member.get("kind") == "human" or member.get("status") == "left":
                continue
            name = str(member.get("name") or "")
            terminal = member.get("terminal_id")
            if not name or not terminal:
                continue
            if name in team.pending:
                # The normal path owns a member that already has work -- with one
                # exception (E4): a nudge that landed, was never read, and is sitting on
                # a pane that has been idle ever since. That is the case the ladder's
                # "wait for a completed turn" precondition could not see, and the sweep
                # is the backstop for it.
                self._sweep_landed_pending(team, name, str(terminal), now)
                continue
            last = team.swept_ms.get(name)
            if last is not None and now - last < IDLE_SWEEP_AFTER_S * 1000.0:
                continue
            if not member.get("briefed_at"):
                continue  # a newcomer's briefing covers the backlog; do not double up
            runtime = team.runtime.get(name)
            last_nudge = getattr(runtime, "last_nudge_ms", None) if runtime is not None else None
            if last_nudge is not None and now - last_nudge < IDLE_SWEEP_AFTER_S * 1000.0:
                continue  # it heard from us recently through the normal path
            agent = self.agents.get(str(terminal)) or {}
            if agent.get("agent_status") not in ("idle", "done"):
                continue  # a working member reads the board at its own turn boundary
            try:
                unread = self._unread_mail_seqs(team, name)
            except (HerdrTeamError, OSError):
                continue
            if not unread:
                continue
            team.swept_ms[name] = now
            team.pending[name] = Pending(seqs=unread, first_ms=now)
            self.who_dirty = True
            self.log("{}: {} is idle with {} unread post(s) nothing woke it for; sweeping {}".format(
                team.name, name, len(unread), unread[:6]))

    def _sweep_landed_pending(self, team: TeamState, name: str, terminal: str, now: float) -> None:
        """Make a landed-but-unread nudge eligible again when its pane has simply been idle.

        Bounded by the same ``IDLE_SWEEP_AFTER_S`` interval and the same
        per-member ``swept_ms`` stamp as the ordinary sweep, and it bypasses no
        gate: it only records that there is no turn left to wait for and makes
        the work eligible, then the normal path decides as usual. The re-nudge
        ladder still counts, so this can happen at most as often as the ladder
        already allows.
        """
        pending = team.pending.get(name)
        if pending is None or pending.kind != "nudge" or pending.landed_ms is None:
            return
        if now - pending.landed_ms < IDLE_SWEEP_AFTER_S * 1000.0:
            return
        last = team.swept_ms.get(name)
        if last is not None and now - last < IDLE_SWEEP_AFTER_S * 1000.0:
            return
        stability = self.stability.get(terminal)
        if stability is None or stability.idle_since_ms is None or stability.idle_since_ms > pending.landed_ms:
            return  # it did go working since; the ordinary schedule already sees that
        agent = self.agents.get(terminal) or {}
        if agent.get("agent_status") not in ("idle", "done"):
            return
        team.swept_ms[name] = now
        pending.turn_completed_since_landing = True
        pending.next_eligible_ms = min(pending.next_eligible_ms, now)
        self.who_dirty = True
        self.log("{}: {} has been idle since {} landed unread; letting the gate look again".format(
            team.name, name, pending.seqs[:6]))

    def _arm_follow_up(self, pending: Pending, now: float) -> None:
        """Posts arrived after a landing: let them go out now rather than on the ladder.

        The condition is *evidence* -- a seq above ``landed_seq_max`` -- and no
        longer ``attempts == 1 and not renudges``, which is what broke in the
        live run: the operator's brand-new, non-urgent request landed on a
        pending that had already been re-nudged once, so the exception did not
        apply and the request waited out ``RENUDGE_AFTER_S[1]``. The counter was
        never the point; the point is whether the member has been told about
        *these* posts.

        Bounded twice, because the ladder exists for a reason: one attempt per
        batch (``follow_up_batch_max``) and ``FOLLOW_UP_MAX`` per landing
        schedule. Arming only lifts the *schedule*; every gate still runs, so
        gate 11's ``min_interval_ms`` remains the floor between two nudges and
        the hold it records stays visible. With no new seq nothing here fires
        and the 120/300/600 s ladder holds unchanged.
        """
        if pending.kind != "nudge" or pending.landed_ms is None or pending.follow_ups_used >= FOLLOW_UP_MAX:
            return
        newest = max(pending.seqs) if pending.seqs else 0
        if newest <= pending.follow_up_batch_max:
            return
        pending.follow_up_batch_max = newest
        pending.follow_up_due = True
        pending.next_eligible_ms = now

    def _add_pending(self, team: TeamState, name: str, seq: int, urgent: bool, author: str, now: float, interrupt: bool = False, priority: int = 0) -> None:
        pending = team.pending.get(name)
        if pending is None or pending.kind != "nudge":
            if pending is not None and pending.kind == "brief":
                # The briefing lands first; the seq is kept so the nudge follows once the briefing is
                # acknowledged or given up (``_requeue_deferred``), never dropped.
                if seq not in pending.deferred_seqs:
                    pending.deferred_seqs.append(seq)
                pending.deferred_authors.add(author)
                pending.deferred_urgent = pending.deferred_urgent or urgent
                pending.deferred_interrupt = pending.deferred_interrupt or interrupt
                return
            pending = Pending(first_ms=now)
            team.pending[name] = pending
        if seq not in pending.seqs:
            pending.seqs.append(seq)
            pending.last_added_ms = now
        pending.priority = max(pending.priority, priority)
        pending.urgent = pending.urgent or urgent
        pending.authors.add(author)
        if interrupt:
            pending.interrupt = True
            pending.interrupt_authors.add(author)
        if pending.landed_ms is not None and seq > pending.landed_seq_max:
            if urgent:
                # ``--urgent`` on a post the target has not been shown is the operator
                # saying "now". A brand-new request must not inherit the previous post's
                # place on the re-nudge ladder, which is exactly what the live run saw:
                # 300.04 s of silence, to the centisecond ``RENUDGE_AFTER_S[1]``.
                pending.landed_ms = None
                pending.renudges = 0
                pending.turn_completed_since_landing = False
                pending.next_eligible_ms = now
            else:
                if not self._in_landed_thread(team, pending, seq):
                    self._arm_follow_up(pending, now)

    # -- jobs -------------------------------------------------------------------------

    def consume_jobs(self, now: float) -> None:
        if self.last_jobs_ms is not None and now - self.last_jobs_ms < JOBS_POLL_S * 1000.0:
            return
        self.last_jobs_ms = now
        for team in self.teams.values():
            try:
                names = sorted(os.listdir(team.paths.jobs_dir))
            except OSError:
                continue
            for name in names:
                if not name.endswith(".json") or name.startswith("."):
                    continue
                path = team.paths.jobs_dir / name
                job = store.read_json(path, default=None)
                try:
                    os.unlink(path)
                except OSError:
                    pass
                if isinstance(job, dict):
                    self.counters["jobs"] += 1
                    try:
                        self._run_job(team, job, now)
                    except Exception as err:  # noqa: BLE001 - F-07: the daemon must outlive one bad file/event
                        # A bad job file (reserved member, blank role, disk full) is logged, never fatal.
                        self.counters["phase_errors"] += 1
                        self.log("{}: job {} failed: {}: {}".format(team.name, name, type(err).__name__, err))

    def _run_job(self, team: TeamState, job: Dict[str, Any], now: float) -> None:
        kind = str(job.get("kind") or "")
        member_name = job.get("member")
        member = team.member(str(member_name)) if isinstance(member_name, str) else None
        from herdr_team import swap
        if member is not None:
            latest = swap.current(team.paths, str(member_name))
            if latest.get("swap") and latest.get("swap") != member.get("swap"):
                self._reload_roster(team)
                member = team.member(str(member_name))
            if swap.stale_job(latest, job):
                self._append_system(team, "swap_control_cancelled", "{}: old {} cancelled by agent swap".format(member_name, kind), ["human"])
                return
        self.log("{}: job {} for {}".format(team.name, kind, member_name))
        if kind == "brief":
            if member is None:
                return
            if member.get("kind") == "human" or not member.get("terminal_id"):
                self.log("{}: brief job for {} refused: not an agent member with a terminal".format(team.name, member_name))
                return
            self._enqueue_briefing(team, member, now, force=bool(job.get("force")))
        elif kind == "toast":
            # The CLI never calls notification.show; it asks the daemon (create --new failures, plan 12).
            title = str(job.get("title") or "herdr-synapse {}".format(team.name))
            body = str(job.get("body") or "")
            seqs = [int(s) for s in job.get("seqs") or [] if isinstance(s, int)]
            self.enqueue_toast(team.name, seqs, title, body, str(job.get("sound") or "none"), kind=str(job.get("toast_kind") or "roster"))
        elif kind == "nudge":
            if member is None:
                return
            name = str(member["name"])
            pending = team.pending.get(name)
            if pending is None:
                unread = self._unread_mail_seqs(team, name, retry_terminal=bool(job.get("force")))
                if not unread:
                    self.log("{}: nothing unread for {}; nudge job dropped".format(team.name, name))
                    return
                pending = Pending(seqs=unread, first_ms=now)
                team.pending[name] = pending
            pending.force = pending.force or bool(job.get("force"))
            pending.urgent = pending.urgent or bool(job.get("force"))
            pending.next_eligible_ms = now
            pending.landed_ms = None
        elif kind == "probe":
            if member is None:
                return
            nonce = str(job.get("nonce") or new_nonce())
            agent_kind = str(job.get("agent_kind") or member.get("kind") or "")
            pending = Pending(first_ms=now, kind="probe", lines=[probe_text_for(nonce)], force=True, urgent=True)
            pending.probe = {"nonce": job.get("nonce"), "agent_kind": agent_kind, "requested_ms": now}
            existing = team.pending.get(str(member["name"]))
            if existing is not None and existing.kind in ("brief", "nudge") and existing.landed_ms is None:
                # The probe jumps the queue but must not lose the briefing or nudge already waiting
                # (observed live in M0: a probe sent while the briefing was held dropped the briefing).
                pending.resume = existing
            team.pending[str(member["name"])] = pending
        elif kind == "focus":
            if member is None or not isinstance(member.get("pane_id"), str):
                return
            self.api.request("agent.focus", {"target": member["pane_id"]}, timeout=5.0)
        elif kind == "control":
            self._start_control(team, job, now)
        elif kind == "say":
            self._run_say(team, job, now)
        elif kind == "mute":
            mute = store.read_json(team.paths.mute_json, default=None)
            if not isinstance(mute, dict):
                mute = {}
            key = str(job.get("member") or "*")
            if job.get("unmute"):
                mute.pop(key, None)
            else:
                mute[key] = job.get("until")
            store.write_json(team.paths.mute_json, mute, fsync=False)
        else:
            self.log("{}: unknown job kind {!r}".format(team.name, kind))

    def _canvas_on(self, team: TeamState) -> bool:
        """Whether the team's whiteboard canvas is on now (the briefing says so); False when it cannot be read."""
        from herdr_team import features as _features

        try:
            return bool(_features.team_switch(self.session, team.paths, team.roster).on)
        except (HerdrTeamError, OSError, ValueError):
            return False

    def _canvas_briefing(self, team: TeamState, lines: List[str]) -> List[str]:
        """The briefing as it goes out: the canvas line added or dropped by the switch *now*.

        A team of one from ``prefix+t`` is created, then its canvas is turned on (a canvas is per team),
        so the briefing queued at the join would otherwise miss the line it exists for.
        """
        line = nudge.CANVAS_BRIEFING.format(marker=nudge.MARKER_BRIEFING, cli=nudge.DEFAULT_CLI)
        kept = [text for text in lines if text != line]
        return kept + [line] if self._canvas_on(team) else kept

    def _enqueue_briefing(self, team: TeamState, member: Dict[str, Any], now: float, force: bool = False, compact: bool = False) -> None:
        name = str(member["name"])
        existing = team.pending.get(name)
        if not roster.briefings_enabled(member):
            # This member does not take briefings (``herdr-synapse briefings <name> --off``).
            # A briefing already pending for it is dropped too, so the switch takes effect at
            # once instead of after the next re-brief. Nudges and posts are untouched.
            if existing is not None and existing.kind == "brief":
                del team.pending[name]
                self.log("{}: pending briefing for {} dropped (briefings are off for it)".format(team.name, name))
            else:
                self.log("{}: briefings are off for {}; no briefing sent".format(team.name, name))
            return
        generation = int(member.get("generation") or 1)
        if not force:
            # Exactly-once per generation. A restart storm, a hook and a reconcile, or two
            # queued brief jobs all converge here; only the first one may set a briefing.
            if existing is not None and existing.kind == "brief":
                # Exactly-once is about *sending*, not about the recorded text. A
                # briefing queued before the canvas switch was turned on still has
                # to read as the team is now, both in what will be typed and in the
                # ``brief --format context`` file: refresh the queued lines and
                # send nothing extra (live 2026-12-04, the canvas line was missing
                # from every re-triggered briefing).
                existing.lines = self._canvas_briefing(team, list(existing.lines or []))
                self._write_briefing(team, name, existing.lines)
                self.log("{}: briefing for {} already pending; duplicate trigger dropped".format(team.name, name))
                return
            if member.get("briefed_at") is not None and int(member.get("briefing_generation") or 0) == generation:
                self.log("{}: {} already briefed in generation {}; duplicate trigger dropped".format(team.name, name, generation))
                return
        charter = team.roster.get("charter") if isinstance(team.roster.get("charter"), dict) else None
        headline = None
        if charter and isinstance(charter.get("text"), str):
            headline = " ".join(charter["text"].split())
        teammates = [(str(m.get("name")), str(m.get("role") or ""), bool(m.get("manager")))
                     for m in team.members() if m.get("name") != name and m.get("kind") != "human"]
        brief = member.get("brief") if isinstance(member.get("brief"), str) else None
        canvas = self._canvas_on(team)
        try:
            if compact:
                lines = nudge.compact_reminder(name, team.name, self.cli_path)
            else:
                lines = briefing_lines_for(name, str(member.get("role") or ""), team.name, headline, teammates, brief, self.cli_path, canvas=canvas)
        except (HerdrTeamError, ValueError) as err:
            # ``NudgeTextError`` is a ``ValueError``, not a ``HerdrTeamError``, and the
            # 400-char budget can genuinely overflow on long names with many teammates.
            # Dropping the optional parts still gets the member briefed; raising here
            # left it silently unbriefed forever.
            if compact:
                self.log("{}: compact reminder for {} failed: {}".format(team.name, name, err))
                return
            self.log("{}: full briefing for {} did not fit ({}); falling back to the minimal one".format(team.name, name, err))
            try:
                lines = briefing_lines_for(name, str(member.get("role") or ""), team.name, None, [], None, self.cli_path, canvas=canvas)
            except (HerdrTeamError, ValueError) as inner:
                self.log("{}: cannot brief {} at all: {}".format(team.name, name, inner))
                return
        pending = Pending(first_ms=now, kind="brief", lines=lines)
        existing = team.pending.get(name)
        if existing is not None and existing.kind == "nudge":
            pending.seqs = list(existing.seqs)
            pending.urgent = existing.urgent
            pending.authors = set(existing.authors)
        team.pending[name] = pending
        self._write_briefing(team, name, lines)

    def _write_briefing(self, team: TeamState, name: str, lines: List[str]) -> None:
        """The member's ``brief --format context`` file: the same lines the daemon will type."""
        try:
            store.atomic_write(team.paths.briefing(name), ("\n".join(lines) + "\n").encode("utf-8"), fsync=False)
        except HerdrTeamError:
            pass

    # -- evaluation ---------------------------------------------------------------------

    def evaluate_pending(self) -> None:
        now = self.now_ms()
        for team in self.teams.values():
            # Highest priority first: with one shared gate, an interrupt or an
            # ask addressed to a seat goes before awareness mail, whoever the
            # roster lists first.
            order = sorted(team.pending,
                           key=lambda n: (-(team.pending[n].priority or 0), team.pending[n].first_ms))
            for name in order:
                pending = team.pending.get(name)
                if pending is None:
                    continue
                member = team.member(name)
                if member is None:
                    # An adopted rename re-keys the pending work to the new name (old names resolve for 10 min).
                    renamed = team.member_by_retired_name(name)
                    if renamed is not None and str(renamed.get("name")) not in team.pending:
                        new_name = str(renamed.get("name"))
                        team.pending[new_name] = team.pending.pop(name)
                        self.log("{}: pending work for {} follows the rename to {}".format(team.name, name, new_name))
                        member, name = renamed, new_name
                    else:
                        del team.pending[name]
                        continue
                if member.get("status") == "left":
                    # ``remove`` tombstones the member and clears its tokens, label and Herdr name.
                    # ``_evaluate_member``'s ``present`` check only pauses the TTL, so pending work
                    # for a tombstone never expires and could still be delivered (M8).
                    del team.pending[name]
                    team.runtime.pop(name, None)
                    self.log("{}: {} left the team; dropping its pending work".format(team.name, name))
                    self.who_dirty = True
                    continue
                if pending.kind == "brief" and not roster.briefings_enabled(member):
                    # The switch was flipped while this briefing was waiting: it is dropped here
                    # so the daemon never types it into the member's pane.
                    del team.pending[name]
                    self.log("{}: pending briefing for {} dropped (briefings are off for it)".format(team.name, name))
                    continue
                try:
                    self._evaluate_member(team, member, pending, now)
                except Exception as err:  # noqa: BLE001 - F-07: the daemon must outlive one bad file/event
                    self.counters["phase_errors"] += 1
                    self.log("{}: evaluate {} failed: {}: {}".format(team.name, name, type(err).__name__, err))

    def _refresh_pending_seqs(self, team: TeamState, name: str, pending: Pending) -> int:
        """Gate 1: re-read the cursor and drop read (cursor or seen) and retracted seqs; returns the cursor."""
        cursor, seen = read_cursor_state(team.paths, name)
        if pending.kind == "nudge":
            pending.seqs = [s for s in pending.seqs if s > cursor and s not in seen and s not in team.retracted]
        return cursor

    def _stop_block_hold(self, team: TeamState, name: str, pending: Pending) -> Optional[str]:
        """Plan 12 / SK-08: a Claude Stop-hook block covering the pending seqs suppresses nudges for 10 min."""
        if pending.kind != "nudge" or not pending.seqs:
            return None
        from herdr_team import hooks as _hooks

        state = store.read_json(_hooks._stop_state_path(team.paths, name), default=None)
        if not isinstance(state, dict):
            return None
        blocked_seq = state.get("seq")
        if not isinstance(blocked_seq, int) or isinstance(blocked_seq, bool) or max(pending.seqs) > blocked_seq:
            return None
        stamps = [t for t in (_parse_iso(x) for x in (state.get("blocks") or [])) if t is not None]
        if not stamps:
            return None
        age = time.time() - max(stamps)
        if age < STOP_BLOCK_SUPPRESS_S:
            return "stop hook blocked at #{} {:.0f}s ago".format(blocked_seq, age)
        return None

    def _evaluate_member(self, team: TeamState, member: Dict[str, Any], pending: Pending, now: float) -> None:
        name = str(member["name"])
        from herdr_team import swap
        if swap.active(member):
            return
        rt = team.rt(name)
        # 1. cursor re-read
        cursor, seen = read_cursor_state(team.paths, name)
        if pending.kind == "nudge":
            before = list(pending.seqs)
            pending.seqs = [s for s in pending.seqs if s > cursor and s not in seen and s not in team.retracted]
            if pending.landed_ms is not None and any(s <= cursor or s in seen for s in before):
                latency = now - pending.landed_ms
                if pending.attempt_id:
                    team.ledger.record_outcome(pending.attempt_id, True, latency)
                    pending.attempt_id = None
                    self._maybe_verify_kind(team, str(member.get("kind")))
                self.log("{}: {} read up to #{} ({:.0f} ms after the nudge)".format(team.name, name, cursor, latency))
            if not pending.seqs:
                del team.pending[name]
                self.who_dirty = True
                return
            stop_block = self._stop_block_hold(team, name, pending)
            if stop_block is not None:
                self._note_hold(team, name, pending, gate.HOLD_STOP_BLOCKED, stop_block, now)
                return
        elif pending.kind == "control" and pending.landed_ms is not None:
            # The keystroke is in. Nothing is re-typed: a second ``/compact``
            # would land inside the compaction it is waiting for. The job is
            # closed by ``_control_observed`` when the effect shows up, and
            # only bounded here so it cannot sit open forever.
            control = rt.control_pending
            if (isinstance(control, dict) and control.get("action") == "clear"
                    and member.get("kind") == "codex"):
                agent = self.agents.get(str(member.get("terminal_id") or "")) or {}
                seq = agent.get("state_change_seq")
                gate_seq = pending.gate_seq
                if (agent.get("agent_status") in ("idle", "done")
                        and isinstance(seq, int) and isinstance(gate_seq, int) and seq > gate_seq):
                    self._bootstrap_codex_clear(team, member, now)
                    return
            if now - pending.landed_ms > CONTROL_OBSERVE_S * 1000.0:
                self._control_unobserved(team, name, pending, now)
            return
        elif pending.kind == "brief" and pending.landed_ms is not None:
            # Plan 9.2: an ack is a cursor write (``surfaced_by: cli``, or ``herdr-synapse ack``) made after
            # the landing with seq >= briefing_seq; an untouched cursor on an empty board is not one.
            try:
                cursor_doc = store.Cursors(team.paths).get(name)
            except HerdrTeamError:
                cursor_doc = {}
            written_since = cursor_doc.get("updated") is not None and cursor_doc.get("updated") != pending.brief_cursor_updated and cursor_doc.get("surfaced_by") != "hook"
            if rt.brief_seq is not None and cursor >= rt.brief_seq and written_since:
                del team.pending[name]
                self.log("{}: {} acknowledged the briefing".format(team.name, name))
                self._requeue_deferred(team, name, pending, cursor, now)
                return
            if now - pending.landed_ms > BRIEF_ACK_S * 1000.0:
                if not rt.rebriefed:
                    rt.rebriefed = True
                    pending.landed_ms = None
                    pending.next_eligible_ms = now
                    self.log("{}: {} did not ack the briefing; re-briefing once".format(team.name, name))
                else:
                    del team.pending[name]
                    self.enqueue_toast(team.name, [], "herdr-synapse {}: {} unbriefed".format(team.name, name), "{} never acknowledged its briefing".format(name), "none", kind="outcome")
                    self._requeue_deferred(team, name, pending, cursor, now)
                    return
            else:
                return
        agent = self.agents.get(str(member.get("terminal_id") or ""))
        present = agent is not None and member.get("status") == "active"
        # TTL: ``post_ttl_ms`` (30 min default, ``config.gate`` per team) of target-active time, paused while missing.
        if pending.last_tick_ms is not None and present:
            pending.active_ms += now - pending.last_tick_ms
        pending.last_tick_ms = now
        if pending.kind == "nudge" and pending.active_ms >= team.gate_config.post_ttl_ms:
            self._finish_pending(team, name, pending, "expired", "posts {} to {} expired unread".format(pending.seqs, name))
            return
        # landed but unread: re-nudge only after a completed turn and the schedule
        if pending.landed_ms is not None:
            stability = self.stability.get(str(member.get("terminal_id") or ""))
            if stability is not None and stability.idle_since_ms is not None:
                if stability.idle_since_ms > pending.landed_ms:
                    pending.turn_completed_since_landing = True
                elif now - pending.landed_ms >= team.gate_config.stable_ms_screen:
                    # The pane was already idle when the text landed and has not moved since:
                    # there is no turn to wait for, and waiting for the next
                    # ``agent_status_changed`` edge means waiting for one that will never come.
                    # This is the other half of the live stall: the ladder's precondition could
                    # not be met, so a pending on a quiet pane was held forever (the sweep was
                    # its only recovery). The unbroken idle observation is the evidence -- a
                    # sample gap deletes the window, so nothing is claimed after a blind spell.
                    pending.turn_completed_since_landing = True
            if pending.renudges >= len(RENUDGE_AFTER_S):
                self._finish_pending(team, name, pending, "abandoned", "gave up nudging {} for {}".format(name, pending.seqs))
                return
            wait_s = DIGEST_RENUDGE_S if (pending.kind == "nudge" and len(pending.seqs) >= DIGEST_AFTER) else RENUDGE_AFTER_S[pending.renudges]
            if now - pending.landed_ms < wait_s * 1000.0 or not pending.turn_completed_since_landing:
                # Only a batch that arrived after the landing (``_arm_follow_up``) may go earlier.
                if not (pending.kind == "nudge" and pending.follow_up_due and now >= pending.next_eligible_ms):
                    self._note_hold(team, name, pending, gate.HOLD_RENUDGE_WAIT, "{:.0f}/{:.0f} s{}".format(
                        (now - pending.landed_ms) / 1000.0, wait_s,
                        "" if pending.turn_completed_since_landing else "; no completed turn yet"), now)
                    return
        if now < pending.next_eligible_ms:
            return
        if pending.kind == "nudge" and pending.landed_ms is None and pending.last_added_ms is not None and now - pending.last_added_ms < team.gate_config.burst_window_ms:
            return  # let a same-second burst settle so one nudge covers the whole range (plan 12)
        if name in team.open_intents:
            # A prior daemon sent this without recording a result: count it as sent once,
            # but only for the posts it carried. An intent about other posts says nothing here.
            entry = team.open_intents.pop(name)
            carried = {s for s in (entry.get("seqs") or []) if isinstance(s, int) and not isinstance(s, bool)}
            if pending.landed_ms is None and carried & set(pending.seqs):
                pending.landed_ms = now
                pending.attempts = max(pending.attempts, int(entry.get("attempts") or 1))
                pending.landed_seq_max = max(pending.seqs) if pending.seqs else 0
                pending.attempt_id = str(entry.get("id"))
                self.log("{}: open intent {} for {} counts as sent".format(team.name, entry.get("id"), name))
                return
            self.log("{}: open intent {} for {} was about {}, not {}; ignored".format(team.name, entry.get("id"), name, sorted(carried), pending.seqs))
        self._update_interrupt_state(team, name, str(member.get("kind")), pending, now)
        snapshot = self._snapshot(team, member, agent, rt, now, pending)
        pending_work = self._pending_work(team, pending, cursor, name)
        decision = gate_evaluate(snapshot, pending_work, now, self.global_last_nudge_ms, self._pair_exchanges(team, pending, name, now), config=team.gate_config)
        if not decision.deliver:
            # Gate 10 after the 5 min max-hold needs a detection read to judge the 3 s snapshot
            # stability; only then may the expensive phase run for a focused pane.
            max_hold_elapsed = decision.hold == gate.HOLD_FOCUSED and bool(decision.details.get("focus_max_hold_elapsed"))
            if not max_hold_elapsed:
                self._note_hold(team, name, pending, decision.hold, decision.detail, now, gate_no=(decision.details or {}).get("gate"))
                return
        # Cheap gates passed: fresh agent.get, explain, detection read, then the full gate once more.
        fresh = self.fresh_agent(str(member.get("pane_id")))
        if fresh is None:
            self._note_hold(team, name, pending, "absent", "agent.get failed", now)
            self.reconcile_due = True
            return
        from herdr_team import gate as gate_mod

        if not self._same_occupant(member, fresh):
            self._note_hold(team, name, pending, gate_mod.HOLD_KIND_MISMATCH, "occupant changed", now)
            self.reconcile_due = True
            return
        snapshot = self._snapshot(team, member, fresh, rt, now, pending)
        # Gate 6 (plan 8.2): the stable window is confirmed by this fresh ``agent.get``; log the seq
        # it saw against the polled one so a delivery can be audited from daemon.log alone (M5 ND-01).
        polled_seq = int(agent.get("state_change_seq") or 0) if agent is not None else None
        self.log("{}: {} agent.get re-check: state_change_seq {} -> {} ({}), stable for {:.0f} ms".format(
            team.name, name, polled_seq, snapshot.state_change_seq, snapshot.agent_status, now - (snapshot.stable_since_ms if snapshot.stable_since_ms is not None else now)))
        snapshot.explain = self._explain(str(member.get("pane_id")))
        snapshot.detection_text = self._read_detection(rt, str(member.get("pane_id")), self.now_ms())
        snapshot.detection_stable_since_ms = rt.detection_stable_since_ms
        snapshot.prompt_line = self._prompt_line(team, name, str(member.get("pane_id")), str(member.get("kind")), snapshot.detection_text)
        if member.get("kind") == "pi" and snapshot.detection_text is None:
            snapshot.detection_text = ""  # Distinguish a failed final read from the cheap preflight.
        # Gate 1 again: three socket round trips passed; the member may have run board --new meanwhile
        # (register: "Board read between gate and send -> cursor re-read immediately before the prompt").
        cursor = self._refresh_pending_seqs(team, name, pending)
        if pending.kind == "nudge" and not pending.seqs:
            self.log("{}: {} read the pending posts during the gate; nothing to nudge".format(team.name, name))
            team.pending.pop(name, None)
            self.who_dirty = True
            return
        pending_work = self._pending_work(team, pending, cursor, name)
        decision = gate_evaluate(snapshot, pending_work, now, self.global_last_nudge_ms, self._pair_exchanges(team, pending, name, now), config=team.gate_config)
        if not decision.deliver:
            self._note_hold(team, name, pending, decision.hold, decision.detail or decision.matched_dialog_line, now, gate_no=(decision.details or {}).get("gate"))
            return
        pending.hold = None
        pending.hold_since_ms = None
        self._send(team, member, pending, snapshot, decision, now)

    def _update_interrupt_state(self, team: TeamState, name: str, kind: str, pending: Pending, now: float) -> None:
        """``armed`` when the interrupt may go into a running turn now; else why it waits for idle like an urgent nudge."""
        if not pending.interrupt or pending.kind != "nudge":
            pending.interrupt_state = None
            return
        cfg = team.gate_config
        if kind not in cfg.interrupt_kinds:
            state = "kind_not_allowed"
        elif "human" in pending.interrupt_authors:
            state = "armed"  # the operator is never in cooldown
        else:
            senders = sorted(pending.interrupt_authors)
            cooling = [a for a in senders if (a, name) in team.interrupts_sent and now - team.interrupts_sent[(a, name)] < float(cfg.interrupt_cooldown_ms)]
            state = "cooldown" if senders and len(cooling) == len(senders) else "armed"
        if state != pending.interrupt_state:
            why = "may be typed into the running turn" if state == "armed" else "{}; delivered as an urgent nudge once idle".format(state)
            self.log("{}: interrupt of {} by {}: {}".format(team.name, name, ",".join(sorted(pending.interrupt_authors)) or "?", why))
            pending.interrupt_state = state
            self.who_dirty = True

    def _pending_work(self, team: TeamState, pending: Pending, cursor: int, name: str) -> Any:
        from herdr_team import gate as gate_mod

        seqs = list(pending.seqs)
        force = bool(pending.force)
        if pending.kind in ("brief", "probe", "control"):
            # A briefing, probe or control keystroke has no board seq of its own; the gate still
            # needs one above the cursor, and plan 9.2 gates these on the stable window only
            # (no done_hold, no interval). Every other gate, idle included, still applies.
            force = True
            # Never inherit a seq the member has already read. A briefing that replaced a nudge
            # kept the nudge's seqs, and once the member read past them gate 1 held the briefing
            # -- and every later nudge for that member -- forever (live 2026-12-11, git-pm:
            # held read_before_nudge cursor 123986 >= 123985 for hours).
            seqs = [cursor + 1]
        # Gate 1 sees the same target-active age the TTL check above uses (``config.gate.post_ttl_ms``).
        active_ms = pending.active_ms if pending.kind == "nudge" else None
        interrupt = bool(pending.interrupt and pending.kind == "nudge")
        managers = team.manager_names()
        return gate_mod.PendingWork(seqs, bool(pending.urgent or force), cursor, sorted(pending.authors), force=force, active_ms=active_ms,
                                    interrupt=interrupt, interrupt_ok=interrupt and pending.interrupt_state == "armed",
                                    from_manager=any(name in pending.authors for name in managers),
                                    priority=self._closes_own_ask(team, name, pending.seqs))

    def _closes_own_ask(self, team: TeamState, name: str, seqs: Sequence[int]) -> bool:
        """One of ``seqs`` answers a peer ask ``name`` authored: it is priority mail.

        ``peer_asks.replies_closing_asks`` derives this from the board alone and
        is cached per team until the next ingested record.
        """
        if not seqs or not name:
            return False
        if team.ask_replies is None:
            from herdr_team import peer_asks as _peer_asks

            team.ask_replies = _peer_asks.priority_replies(team.paths)
        return bool(team.ask_replies.get(name, set()) & {int(s) for s in seqs})

    def _pair_exchanges(self, team: TeamState, pending: Pending, name: str, now: float) -> int:
        """Exchanges between ``name`` and each author inside the team's ``pair_window_ms`` (gate 11 pair budget)."""
        best = 0
        window_ms = team.gate_config.pair_window_ms
        for author in pending.authors:
            key = (min(author, name), max(author, name))
            stamps = [t for t in self.pair_exchanges.get(key, []) if now - t < window_ms]
            self.pair_exchanges[key] = stamps
            best = max(best, len(stamps))
        return best

    def _note_hold(self, team: TeamState, name: str, pending: Pending, hold: Optional[str], detail: Optional[str], now: float, gate_no: Optional[int] = None) -> None:
        from herdr_team import gate as gate_mod

        if hold == gate_mod.HOLD_FOCUSED:
            if pending.focus_hold_since_ms is None:
                pending.focus_hold_since_ms = now  # gate 10: the 5 min max-hold clock starts here
        else:
            pending.focus_hold_since_ms = None
        if hold in (gate_mod.HOLD_NAME_MISMATCH, gate_mod.HOLD_KIND_MISMATCH, gate_mod.HOLD_ABSENT):
            self.reconcile_due = True  # adopt a rename, rebind, or mark missing before the next attempt
        if pending.landed_ms is not None:
            # It has been delivered at least once; a new hold is a new episode.
            pending.stall_since_ms = None
            pending.stall_gate = None
            pending.stall_toasted = False
        if pending.hold != hold:
            pending.hold = hold
            pending.hold_since_ms = now
            pending.hold_toasted = False
            self.log("{}: {} held: {}{}".format(team.name, name, hold, (" ({})".format(detail) if detail else "")))
            self.who_dirty = True
        # The stall clock is separate from ``hold_since_ms`` on purpose: while one obstruction
        # sits there the gate alternates it with idle-stability holds, and resetting the clock on
        # each change kept the 10-min escalation from ever firing (live 2026-12-11, git-deep3: a
        # stray backtick, 55 unread, held silently for over an hour). The clock runs while an
        # escalatable hold is current and is cleared once a LATER gate passes, which proves the
        # obstruction is gone; a hold before it proves nothing and leaves the clock running.
        if hold in ESCALATE_HOLDS:
            if pending.stall_since_ms is None:
                pending.stall_since_ms = now
            pending.stall_gate = gate_no
            if now - pending.stall_since_ms > DIALOG_TOAST_AFTER_S * 1000.0 and not pending.stall_toasted:
                pending.stall_toasted = True
                why = ("a draft in its prompt; it cannot receive mail until the line is cleared"
                       if hold == gate_mod.HOLD_DRAFT_PRESENT else "held on {}".format(hold))
                self.enqueue_toast(team.name, pending.seqs, "herdr-synapse {}: {} waiting".format(team.name, name),
                                   "{} has been waiting 10 min: {}".format(name, why), "none", kind="outcome")
        elif gate_no is not None and pending.stall_gate is not None and gate_no > pending.stall_gate:
            pending.stall_since_ms = None
            pending.stall_gate = None
            pending.stall_toasted = False
        if hold in (gate_mod.HOLD_PAIR_BUDGET, gate_mod.HOLD_KIND_MISMATCH):
            # Plan 8.2 gates 3 and 11 (``gate.TOAST_HOLDS``): the human learns about a ping-pong pause or a
            # kind mismatch once, coalesced per (member, reason) per hour (M5 ND-08: no toast was ever sent).
            rt = team.rt(name)
            last = rt.hold_toast_ms.get(hold)
            if last is None or now - last > KIND_UNVERIFIED_TOAST_S * 1000.0:
                rt.hold_toast_ms[hold] = now
                if hold == gate_mod.HOLD_PAIR_BUDGET:
                    title = "herdr-synapse {}: {} ping-pong paused".format(team.name, name)
                    body = "{} and {} hit the pair budget ({}); posts wait for the window".format(name, ", ".join(sorted(pending.authors)) or "a teammate", detail or "")
                else:
                    title = "herdr-synapse {}: {} not nudged".format(team.name, name)
                    body = "{}'s pane hosts another agent kind ({}); posts wait for a rebind".format(name, detail or "kind_mismatch")
                self.enqueue_toast(team.name, pending.seqs, title, body, "none", kind="outcome")
        if hold == gate_mod.HOLD_KIND_UNVERIFIED:
            rt = team.rt(name)
            if rt.kind_unverified_toast_ms is None or now - rt.kind_unverified_toast_ms > KIND_UNVERIFIED_TOAST_S * 1000.0:
                rt.kind_unverified_toast_ms = now
                self.enqueue_toast(team.name, pending.seqs, "herdr-synapse {}: {} not nudged".format(team.name, name), "kind {} is unverified; posts wait for the next read".format(team.member(name).get("kind") if team.member(name) else "?"), "none", kind="outcome")
        pending.next_eligible_ms = max(pending.next_eligible_ms, now + HOLD_REEVALUATE_S * 1000.0 if hold in (gate_mod.HOLD_DIALOG, gate_mod.HOLD_DRAFT_PRESENT, gate_mod.HOLD_FOCUSED, gate_mod.HOLD_SKIP_STATE_UPDATE, gate_mod.HOLD_VISIBLE_BLOCKER, gate_mod.HOLD_STOP_BLOCKED) else now)

    def _check_swap_stalls(self, team: TeamState, now: float) -> None:
        """Toast once when a swap has sat in one phase too long.

        A swap that failed halfway stays *active* (phase not complete/cancelled):
        the member is excluded from reconcile and from every delivery until
        someone runs ``swap <member> --retry`` or ``--cancel``. Nothing said so
        before (live 2026-12-11: a failed swap left a seat with no working pane).
        """
        from herdr_team import swap

        for member in team.members():
            if member.get("kind") == "human":
                continue
            name = str(member.get("name"))
            rt = team.rt(name)
            if not swap.active(member):
                rt.swap_phase = None
                rt.swap_phase_since_ms = None
                rt.swap_stall_toasted = False
                continue
            phase = str((member.get("swap") or {}).get("phase") or "?")
            if rt.swap_phase != phase:
                rt.swap_phase = phase
                rt.swap_phase_since_ms = now
                rt.swap_stall_toasted = False
                continue
            if rt.swap_phase_since_ms is not None and now - rt.swap_phase_since_ms > SWAP_STALL_AFTER_S * 1000.0 and not rt.swap_stall_toasted:
                rt.swap_stall_toasted = True
                self.enqueue_toast(
                    team.name, [],
                    "herdr-synapse {}: {} swap stuck".format(team.name, name),
                    "{}'s swap has sat in phase {} for 10 min and it cannot receive mail; "
                    "see herdr-synapse --team {} swap {} --status, then --retry or --cancel".format(name, phase, team.name, name),
                    "none", kind="outcome")

    def _snapshot(self, team: TeamState, member: Dict[str, Any], agent: Optional[Dict[str, Any]], rt: MemberRuntime, now: float, pending: Optional[Pending] = None) -> Any:
        from herdr_team import gate as gate_mod

        terminal_id = member.get("terminal_id") if isinstance(member.get("terminal_id"), str) else None
        stability = self.stability.get(terminal_id or "")
        mute = read_mute(team.paths)
        until = muted_until(mute, str(member.get("name")), time.time())
        muted_ms: Optional[float] = None
        if until is not None:
            muted_ms = float("inf") if until == float("inf") else now + max(0.0, (until - time.time()) * 1000.0)
        # A probe is the human-requested verification round trip itself, so gate 4 does not apply to it.
        verified = bool(member.get("verified_kind")) or self._kind_trusted(str(member.get("kind"))) or bool(pending is not None and pending.kind == "probe")
        return gate_mod.MemberSnapshot(
            name=str(member.get("name")),
            kind=str(member.get("kind")),
            terminal_id=terminal_id,
            pane_id=agent.get("pane_id") if agent else None,
            agent_kind=agent.get("agent") if agent else None,
            live_name=agent.get("name") if agent and isinstance(agent.get("name"), str) else None,
            focus_hold_since_ms=pending.focus_hold_since_ms if pending is not None else None,
            detection_stable_since_ms=rt.detection_stable_since_ms,
            dialog_hold_since_ms=pending.hold_since_ms if pending is not None and pending.hold == gate_mod.HOLD_DIALOG else None,
            agent_status=str(agent.get("agent_status") or "unknown") if agent else "unknown",
            state_change_seq=int(agent.get("state_change_seq") or 0) if agent else -1,
            launch_pending=bool(agent.get("launch_pending")) if agent else False,
            focused=bool(agent.get("focused")) if agent else False,
            screen_detection_skipped=bool(agent.get("screen_detection_skipped")) if agent else False,
            delivery=str(member.get("delivery") or "nudge"),
            verified_kind=verified,
            stable_since_ms=stability.since_ms if stability else None,
            idle_since_ms=stability.idle_since_ms if stability else None,
            explain=None,
            detection_text=None,
            prompt_line=None,
            muted_until=muted_ms,
            in_flight=rt.in_flight,
            last_nudge_ms=rt.last_nudge_ms,
            pane_stuck_until_ms=rt.pane_stuck_until_ms,
            last_nudge_cursor_seq=rt.last_nudge_cursor_seq,
            follow_up_used=bool(pending.follow_up_used) if pending is not None else False,
        )

    def _kind_trusted(self, kind: str) -> bool:
        """``kinds.json[kind]``: ``verified`` (20 clean round trips), ``trusted`` (owner override), or a passed probe."""
        return roster.kind_trusted(store.read_json(self.session.kinds_json, default=None), kind)

    def _maybe_verify_kind(self, team: TeamState, kind: str) -> None:
        """Plan 8.3: a kind becomes verified after 20 round trips at >= 90 % clean; recorded in kinds.json."""
        if not kind or self._kind_trusted(kind):
            return
        try:
            rate = team.ledger.clean_rate(kind, KIND_VERIFY_WINDOW)
        except HerdrTeamError:
            return
        if rate is None or rate < KIND_VERIFY_CLEAN_RATE:
            return
        doc = store.read_json(self.session.kinds_json, default=None)
        if not isinstance(doc, dict):
            doc = {}
        entry = doc.get(kind) if isinstance(doc.get(kind), dict) else {}
        entry["verified"] = True
        entry["verified_by"] = "ledger"
        entry["clean_rate"] = round(rate, 3)
        entry["verified_at"] = now_iso()
        doc[kind] = entry
        try:
            store.write_json(self.session.kinds_json, doc, fsync=False)
        except HerdrTeamError as err:
            self.log("kinds.json write failed: {}".format(err))
            return
        self.log("kind {} verified: {:.0%} clean over the last {} round trips".format(kind, rate, KIND_VERIFY_WINDOW))
        self.who_dirty = True

    def _same_occupant(self, member: Dict[str, Any], agent: Dict[str, Any]) -> bool:
        return agent.get("terminal_id") == member.get("terminal_id") and agent.get("agent") == member.get("kind")

    def _explain(self, pane_id: str) -> Optional[Dict[str, Any]]:
        try:
            result = self.api.request("agent.explain", {"target": pane_id}, timeout=5.0)
        except HerdrTeamError:
            return None
        explain = result.get("explain") if isinstance(result, dict) else None
        return explain if isinstance(explain, dict) else None

    def _detection_text(self, pane_id: str) -> Optional[str]:
        try:
            result = self.api.request("agent.read", {"target": pane_id, "source": "detection", "format": "text"}, timeout=5.0)
        except HerdrTeamError:
            return None
        return read_text(result)  # ``pane_read``: ``read.text`` (a legacy top-level ``text`` still works)

    def _visible_ansi(self, pane_id: str) -> Optional[str]:
        """``agent.read --source visible --format ansi``: the only read that carries styling (the detection source is plain)."""
        try:
            result = self.api.request("agent.read", {"target": pane_id, "source": "visible", "format": "ansi"}, timeout=5.0)
        except HerdrTeamError:
            return None
        return read_text(result)

    def _prompt_line(self, team: TeamState, name: str, pane_id: str, kind: str, detection_text: Optional[str]) -> Optional[str]:
        """Gate 9 input: the typed draft, with Claude's faint prompt suggestion (ghost text) excluded.

        The plain detection text cannot tell a suggestion from a draft; when
        it shows one, a second read of the visible viewport with styling
        decides (``gate.styled_prompt_line_text``). Only that case costs the
        extra round trip; an empty or unknown prompt line never does.
        """
        draft = gate.prompt_line_text(detection_text, kind)
        if not draft or not draft.strip() or kind != "claude":
            return draft
        typed = gate.styled_prompt_line_text(self._visible_ansi(pane_id), kind)
        if typed is None:
            return draft
        if not typed.strip():
            self.log("{}: {} prompt suggestion (faint ghost text) is not a draft: {!r}".format(team.name, name, draft.strip().splitlines()[0][:40]))
        return typed

    def _read_detection(self, rt: MemberRuntime, pane_id: str, now: float) -> Optional[str]:
        """Detection read plus the gate 10 stability clock: the digest's unchanged-since time."""
        text = self._detection_text(pane_id)
        digest = gate.detection_hash(text) if text is not None else None
        if digest != rt.detection_hash:
            rt.detection_hash = digest
            rt.detection_stable_since_ms = now if digest is not None else None
        elif rt.detection_stable_since_ms is None and digest is not None:
            rt.detection_stable_since_ms = now
        return text

    # -- delivery ---------------------------------------------------------------------------

    def _assert_roster_terminal(self, team: TeamState, member: Dict[str, Any], agent: Dict[str, Any]) -> bool:
        """The hard rule: the target must be this member's roster terminal, in the pane the roster knows.

        A terminal outside the roster counts as ``wrong_target`` (must stay
        zero). A roster terminal that moved to another pane is refused too,
        without the counter: reconcile adopts the new pane id first.
        """
        from herdr_team import swap
        latest = swap.current(team.paths, str(member.get("name")))
        if swap.active(latest) or (latest.get("swap") and latest.get("generation") != member.get("generation")):
            return False
        terminal_id = agent.get("terminal_id")
        roster_terminal = member.get("terminal_id")
        ok = isinstance(terminal_id, str) and terminal_id == roster_terminal and team.member_by_terminal(terminal_id) is not None
        if not ok:
            self.counters["wrong_target"] += 1
            team.ledger.record_wrong_target(str(member.get("name")), terminal_id if isinstance(terminal_id, str) else None, agent.get("pane_id"), "terminal not in roster")
            self.log("{}: REFUSED to prompt {} (terminal {} is not {}'s roster terminal)".format(team.name, agent.get("pane_id"), terminal_id, member.get("name")))
            return False
        if agent.get("pane_id") != member.get("pane_id"):
            self.log("{}: REFUSED to prompt {}: {} now hosts {} but the roster says {}; reconciling first".format(team.name, member.get("name"), agent.get("pane_id"), terminal_id, member.get("pane_id")))
            self.reconcile_due = True
            return False
        return True

    def _lines_for_pending(self, team: TeamState, name: str, pending: Pending, interrupting: bool) -> List[str]:
        """The text one delivery types: briefing/probe lines, or the nudge.

        One place, so the digest threshold and the thread spans are testable
        without the gate and the API around them.
        """
        if pending.kind == "brief":
            return self._canvas_briefing(team, list(pending.lines or []))
        if pending.kind == "probe":
            return list(pending.lines or [])
        if interrupting:
            return [interrupt_text_for(name, pending.seqs, new_nonce(), interrupt_sender(pending))]
        if len(pending.seqs) >= DIGEST_AFTER:
            # A backlog is not read post by post: say how much, how many asks
            # and how old, and let the one read drain every seq it covers.
            return [self._digest_line(team, name, pending, new_nonce())]
        return [nudge_text_for(name, pending.seqs, new_nonce(),
                               spans=self._thread_spans(team, pending.seqs))]

    def _send(self, team: TeamState, member: Dict[str, Any], pending: Pending, snapshot: Any, decision: Any, now: float) -> None:
        name = str(member["name"])
        rt = team.rt(name)
        agent = self.agents.get(str(member.get("terminal_id") or ""))
        if agent is None or not self._assert_roster_terminal(team, member, agent):
            return
        if pending.kind == "brief" and not self.dry_nudge:
            from . import session_names
            if session_names.before_brief(self, team, member):
                pending.next_eligible_ms = now + 500
                return
        # Last guard before the prompt: the cursor may have moved since the gate read it.
        pending.gate_cursor = self._refresh_pending_seqs(team, name, pending)
        if pending.kind == "nudge" and not pending.seqs:
            self.log("{}: {} read the pending posts right before the prompt; nothing to nudge".format(team.name, name))
            team.pending.pop(name, None)
            self.who_dirty = True
            return
        if pending.kind == "control":
            self._send_control(team, member, pending, snapshot, now)
            return
        interrupting = pending.kind == "nudge" and bool(decision.details.get("interrupt"))
        lines = self._lines_for_pending(team, name, pending, interrupting)
        pending.interrupt_sent = interrupting
        pending.attempts += 1
        pending.gate_seq = snapshot.state_change_seq
        attempt_id = "{}-{}-{}".format(name, int(time.time() * 1000), pending.attempts)
        attempt = Attempt(
            id=attempt_id, member=name, kind=str(member.get("kind")), seqs=list(pending.seqs),
            hook_authority=bool(snapshot.screen_detection_skipped), weak_idle=bool(decision.weak_idle), focused=bool(snapshot.focused),
            prompt_line_empty=not snapshot.prompt_line, gate_ms=max(0.0, now - (snapshot.stable_since_ms or now)),
            queue_ms=max(0.0, now - pending.first_ms), attempts=pending.attempts,
            manifest_source=(snapshot.explain or {}).get("manifest_source") if isinstance(snapshot.explain, dict) else None,
            extra={"delivery": "interrupt" if interrupting else pending.kind, "interrupt_by": sorted(pending.interrupt_authors) if interrupting else None,
                   "stable_ms_required": decision.stable_ms_required, "pane_id": snapshot.pane_id, "terminal_id": snapshot.terminal_id},
        )
        team.ledger.record_intent(attempt)
        pending.attempt_id = attempt_id
        rt.in_flight = True
        result = RESULT_TRANSIENT
        details: Dict[str, Any] = {}
        try:
            for index, line in enumerate(lines):
                result, details = self.deliver_line(team, member, line, snapshot.state_change_seq, follow_on=index > 0, pane_id=str(agent.get("pane_id")), in_turn=interrupting)
                if result not in (RESULT_LANDED_WORKING, RESULT_DRY):
                    break
        finally:
            rt.in_flight = False
        team.ledger.record_result(attempt_id, result, details)
        self._apply_result(team, member, pending, result, details, now, follow_up=bool(decision.details.get("follow_up")))

    def deliver(self, member: str, text_lines: List[str], seqs: List[int]) -> str:
        """``agent.prompt`` each line for a roster member (by name, any team); returns the last result."""
        for team in self.teams.values():
            doc = team.member(member)
            if doc is None:
                continue
            agent = self.agents.get(str(doc.get("terminal_id") or "")) or self.fresh_agent(str(doc.get("pane_id")))
            if agent is None or not self._assert_roster_terminal(team, doc, agent):
                return RESULT_WRONG_OCCUPANT
            seq = int(agent.get("state_change_seq") or 0)
            result = RESULT_TRANSIENT
            for index, line in enumerate(text_lines):
                result, _details = self.deliver_line(team, doc, line, seq, follow_on=index > 0, pane_id=str(agent.get("pane_id")))
                if result not in (RESULT_LANDED_WORKING, RESULT_DRY):
                    break
            return result
        raise HerdrTeamError("member_not_found", "{} is not in any roster".format(member), EXIT_REFUSED)

    def deliver_line(self, team: TeamState, member: Dict[str, Any], text: str, gate_seq: int, follow_on: bool = False, pane_id: Optional[str] = None, in_turn: bool = False) -> Tuple[str, Dict[str, Any]]:
        """One ``agent.prompt``; classify the result per plan 8.3.

        The first line of a job waits for ``working``/``blocked``. A
        ``follow_on`` line (the second briefing line, plan 9.2) is typed right
        after the first one started the turn: the PTY actor queues it behind
        that Enter, so it is sent without ``wait`` and counts as landed when
        the server accepted it for the same occupant. An ``in_turn`` line (an
        allowed interrupt) goes into a member that is already working, so it
        is sent without ``wait`` too: Herdr's wait needs a state *change*,
        and a working member makes none (live 2026-09-06: the wait timed out
        after 8 s and the retry typed the interrupt a second time).
        """
        name = str(member["name"])
        pane_id = pane_id or str(member.get("pane_id"))
        if self.dry_nudge:
            self.log("{}: DRY nudge to {} ({}): {}".format(team.name, name, pane_id, text))
            self.counters["nudges"] += 1
            return RESULT_DRY, {"text": text}
        params: Dict[str, Any] = {"target": pane_id, "text": text}
        if not follow_on and not in_turn:
            params["wait"] = {"until": ["working", "blocked"], "timeout_ms": 8000}
        # The call duration is real I/O time, not a scheduling window: measure it on the wall monotonic clock.
        t0 = time.monotonic()
        try:
            response = self.api.request("agent.prompt", params, timeout=PROMPT_TIMEOUT_S)
        except HerdrTeamError as err:
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            return self._classify_error(team, member, err, elapsed_ms, text, gate_seq)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.counters["nudges"] += 1
        agent = response.get("agent") if isinstance(response, dict) else None
        if not isinstance(agent, dict):
            return RESULT_LANDED_WORKING, {"elapsed_ms": elapsed_ms, "note": "no agent snapshot"}
        if agent.get("terminal_id") != member.get("terminal_id") or agent.get("agent") != member.get("kind"):
            return RESULT_WRONG_OCCUPANT, {"elapsed_ms": elapsed_ms, "terminal_id": agent.get("terminal_id"), "agent": agent.get("agent")}
        status = str(agent.get("agent_status") or "")
        seq = int(agent.get("state_change_seq") or 0)
        self._track_stability(agent, self.now_ms())
        if follow_on:
            return RESULT_LANDED_WORKING, {"elapsed_ms": elapsed_ms, "status": status, "seq": seq, "gate_seq": gate_seq, "note": "follow-on line queued behind the first"}
        if in_turn:
            return RESULT_LANDED_WORKING, {"elapsed_ms": elapsed_ms, "status": status, "seq": seq, "gate_seq": gate_seq, "note": "typed into the running turn"}
        if status in ("idle", "done"):
            return RESULT_TRANSIENT, {"elapsed_ms": elapsed_ms, "status": status, "note": "no transition observed"}
        if status == "blocked":
            # The text landed and the agent went straight to a dialog: delivered, the human sees the dialog.
            return RESULT_LANDED_WORKING, {"elapsed_ms": elapsed_ms, "status": status, "seq": seq, "gate_seq": gate_seq, "note": "blocked after landing"}
        if seq == gate_seq or elapsed_ms < self.landed_fast_ms:
            # A working status with the gate's seq, or a wait that returned before the 300 ms
            # text-to-Enter window could even elapse, means the turn was already running.
            return RESULT_LANDED_IN_TURN, {"elapsed_ms": elapsed_ms, "status": status, "seq": seq, "gate_seq": gate_seq}
        return RESULT_LANDED_WORKING, {"elapsed_ms": elapsed_ms, "status": status, "seq": seq, "gate_seq": gate_seq}

    def _classify_error(self, team: TeamState, member: Dict[str, Any], err: HerdrTeamError, elapsed_ms: float, text: str,
                        gate_seq: Optional[int] = None) -> Tuple[str, Dict[str, Any]]:
        code = err.code
        message = (err.message or "").lower()
        details: Dict[str, Any] = {"elapsed_ms": elapsed_ms, "code": code, "message": err.message}
        if code == "herdr_timeout":
            return RESULT_HUNG, details
        if code == "agent_prompt_stalled":
            self._interruptible_sleep(STALLED_READ_DELAY_S)
            detection = self._detection_text(str(member.get("pane_id")))
            line = gate.prompt_line_text(detection, str(member.get("kind")))
            if line and line.strip() and line.strip()[:20] in text:
                details["note"] = "text still on the prompt line"
                return RESULT_NOT_SUBMITTED, details
            # "The prompt line is clear" was read as "a turn ran and finished so fast
            # that the wait missed it". On an already-idle pane it means the opposite:
            # nothing happened at all. A turn moves ``state_change_seq`` twice, so an
            # unchanged seq with an idle status is positive evidence of a non-delivery,
            # and scoring it as a landing is what put the operator's request on the
            # re-nudge ladder for five minutes (H4, live 2026-09-28). A transient
            # failure retries in seconds; a landing waits minutes.
            fresh = self.fresh_agent(str(member.get("pane_id"))) if gate_seq is not None else None
            if isinstance(fresh, dict) and str(fresh.get("agent_status") or "") in gate.IDLE_STATUSES \
                    and int(fresh.get("state_change_seq") or 0) == int(gate_seq or 0):
                details.update(note="idle and unchanged since the send; nothing landed",
                               state_change_seq=int(fresh.get("state_change_seq") or 0))
                return RESULT_TRANSIENT, details
            details["note"] = "fast turn"
            return RESULT_LANDED_WORKING, details
        if code == "agent_prompt_failed":
            if "full" in message and "not accepting" not in message:
                details["pane_stuck"] = True
                return RESULT_HUNG, details
            return RESULT_TRANSIENT, details
        if code == "agent_not_ready":
            details["busy"] = "foreground" in message
            return RESULT_TRANSIENT, details
        if code == "agent_blocked":
            return RESULT_REFUSED, details
        if code in ("agent_not_found", "agent_not_running"):
            self.reconcile_due = True
            return RESULT_TRANSIENT, details
        if code in ("server_not_running", "herdr_protocol"):
            self.ping_failures += 1
            return RESULT_TRANSIENT, details
        details["unknown_code"] = True
        return RESULT_TRANSIENT, details

    def _apply_result(self, team: TeamState, member: Dict[str, Any], pending: Pending, result: str, details: Dict[str, Any], now: float, follow_up: bool = False) -> None:
        name = str(member["name"])
        rt = team.rt(name)
        self.log("{}: {} -> {} {}".format(team.name, name, result, json.dumps(details, ensure_ascii=False)[:300]))
        # Whether *this* attempt was the immediate delivery of a batch that arrived after
        # the last landing. Read before it is cleared, because the bound on those
        # deliveries (``FOLLOW_UP_MAX``) is the only thing standing between H4's fix and
        # the loop the re-nudge ladder exists to prevent.
        was_follow_up = pending.follow_up_due
        pending.follow_up_due = False
        # In-turn text is queued by every supported harness (Claude, Codex,
        # OpenCode, Pi steering), so it is a landing: re-nudged on the
        # schedule after a completed turn, at most ``RENUDGE_AFTER_S`` times.
        # Retried as a transient failure it re-typed every ~60 s until the TTL.
        if result in (RESULT_LANDED_WORKING, RESULT_LANDED_IN_TURN, RESULT_DRY):
            rt.last_nudge_ms = now
            self.global_last_nudge_ms = now
            pending.landed_ms = now
            # Gate 11: the cursor at this landing; a follow-up spends the one exception, a regular landing
            # starts a new schedule and restores it.
            previous_cursor = rt.last_nudge_cursor_seq
            rt.last_nudge_cursor_seq = pending.gate_cursor
            pending.follow_up_used = bool(follow_up)
            if follow_up:
                self.log("{}: {} follow-up nudge inside the interval (cursor {} -> {}); the exception is spent".format(team.name, name, previous_cursor, pending.gate_cursor))
            pending.landed_seq_max = max(pending.seqs) if pending.seqs else 0
            pending.turn_completed_since_landing = False
            pending.transient_failures = 0
            pending.focus_hold_since_ms = None  # a re-nudge on a focused pane waits the full max-hold again
            if was_follow_up:
                pending.follow_ups_used += 1
            else:
                # A first landing or a re-nudge of the same range opens a fresh schedule,
                # so the allowance for posts that arrive after it opens with it.
                pending.follow_ups_used = 0
            pending.follow_up_batch_max = max(pending.follow_up_batch_max, pending.landed_seq_max)
            if pending.attempts > 1 and not follow_up and not was_follow_up:
                pending.renudges += 1  # an immediate follow-up is not a re-nudge on the schedule
            for author in pending.authors:
                key = (min(author, name), max(author, name))
                self.pair_exchanges.setdefault(key, []).append(now)
            if pending.kind == "brief":
                rt.brief_landed_ms = now
                rt.brief_seq = _board_max_seq(team.paths)
                # Per briefing, not per daemon. Nothing ever put this back, so
                # the second clear or compaction of a member's life got one
                # attempt at an unacknowledged briefing and then gave up.
                rt.rebriefed = False
                try:
                    pending.brief_cursor_updated = store.Cursors(team.paths).get(name).get("updated")
                except HerdrTeamError:
                    pending.brief_cursor_updated = None
                self._apply_changes(team, [(name, {"briefed_at": now_iso(), "briefing_seq": rt.brief_seq,
                                                    "briefing_generation": int(member.get("generation") or 1)})])
                self.log("{}: briefing landed for {}".format(team.name, name))
            elif pending.kind == "probe":
                self._record_probe(team, member, pending, result, details, now)
                self._finish_probe(team, name, pending, now)
            else:
                seq_list = ", ".join("#{}".format(s) for s in pending.seqs)
                nudged_extra: Dict[str, Any] = {"seqs": list(pending.seqs)}
                text = "nudged {} for {}".format(name, seq_list)
                if result == RESULT_LANDED_IN_TURN:
                    nudged_extra["in_turn"] = True
                    text += " (queued in a running turn)"
                if pending.interrupt_sent:
                    senders = sorted(pending.interrupt_authors)
                    nudged_extra.update({"interrupt": True, "interrupt_by": senders})
                    text = "interrupted {} for {} (by {})".format(name, seq_list, ", ".join(senders) or "?")
                    for sender in senders:
                        if sender != "human":
                            team.interrupts_sent[(sender, name)] = now
                    pending.interrupt = False  # a re-nudge, if one is needed, follows the ordinary schedule
                    pending.interrupt_state = None
                self._append_system(team, "nudged", text, [name], nudged_extra)
            if result == RESULT_DRY and pending.kind == "nudge":
                pass
            self.who_dirty = True
            return
        if pending.kind == "probe" and (result in (RESULT_HUNG, RESULT_REFUSED, RESULT_WRONG_OCCUPANT) or pending.attempts >= 3):
            self._record_probe(team, member, pending, result, details, now)
            self._finish_probe(team, name, pending, now)
            return
        if result == RESULT_HUNG:
            rt.pane_stuck_until_ms = now + PANE_STUCK_S * 1000.0
            pending.next_eligible_ms = now + PANE_STUCK_S * 1000.0
            return
        if result == RESULT_REFUSED:
            pending.next_eligible_ms = now + HOLD_REEVALUATE_S * 1000.0
            return
        if result == RESULT_WRONG_OCCUPANT:
            # Re-resolve the member before any retry, and back off like a transient failure.
            self.reconcile_due = True
        # transient, not_submitted, wrong_occupant: back off 3 .. 60 s
        pending.transient_failures += 1
        backoff = min(TRANSIENT_BACKOFF_MAX_S, TRANSIENT_BACKOFF_MIN_S * (2 ** (pending.transient_failures - 1)))
        pending.next_eligible_ms = now + backoff * 1000.0

    # -- say: a human line typed into a member now (docs/cli.md section 7) ------------------------

    def _run_say(self, team: TeamState, job: Dict[str, Any], now: float) -> None:
        """Type the ``direct`` record named by the job into its member right now, or record why not.

        Checks kept in both modes: the record's origin, the roster terminal and
        occupant, kind trust, a blocked or unknown state, an open dialog or
        overlay, a draft on the prompt line. ``force`` (the console's ``!!``)
        bypasses exactly ``working`` and ``muted``. Every refusal is a
        ``typed`` board record for the human; nothing is dropped silently.
        The prompt is sent without ``wait`` and confirmed by ``confirm_says``.
        """
        force = bool(job.get("force"))
        requested_name = str(job.get("member") or "")
        seq = job.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq <= 0:
            self.log("{}: say job for {} names no board seq; dropped".format(team.name, requested_name))
            return
        member = team.member(requested_name) or team.member_by_retired_name(requested_name)
        name = str(member.get("name")) if member is not None else requested_name

        def refuse(reason: str, detail: Optional[str] = None) -> None:
            self._say_outcome(team, seq, name, "refused", reason, detail, force, requested_by=job.get("requested_by"))

        requested_at = _parse_iso(job.get("requested_at")) if isinstance(job.get("requested_at"), str) else None
        if requested_at is None or time.time() - requested_at > SAY_MAX_AGE_S:
            return refuse("stale", "job requested at {}; older than {:.0f} s".format(job.get("requested_at"), SAY_MAX_AGE_S))
        try:
            rec = store.BoardStore(team.paths).get(seq)
        except HerdrTeamError:
            rec = None
        from herdr_team import cmd_board as _console_registry

        console_terminal = set(_console_registry.live_console_entries(self.session))
        problem = say_source_problem(rec, requested_name, console_terminal)
        if problem is not None and name != requested_name:
            problem = say_source_problem(rec, name, console_terminal)  # the member was renamed since the CLI wrote both
        if problem is not None and self._say_superuser_source(rec, requested_name):
            problem = None
        if problem is not None:
            self.counters["unverified_skipped"] += 1
            return refuse("unverified_source", problem)
        assert isinstance(rec, dict)
        text = str(rec["text"])
        if member is None or member.get("kind") == "human":
            return refuse("member_not_found", "{} is not an agent member of {}".format(requested_name, team.name))
        pane_id = member.get("pane_id")
        terminal_id = member.get("terminal_id")
        if not isinstance(pane_id, str) or not terminal_id:
            return refuse("absent", "{} has no pane or terminal on the roster".format(name))
        kind = str(member.get("kind") or "")
        if not (bool(member.get("verified_kind")) or self._kind_trusted(kind)):
            return refuse("kind_unverified", "kind {} is not trusted; run: herdr-synapse kinds trust {}".format(kind, kind))
        rt = team.rt(name)
        if rt.in_flight or name in team.say_inflight:
            return refuse("in_flight", "another line is being typed into {}".format(name))
        fresh = self.fresh_agent(pane_id)
        if fresh is None:
            self.reconcile_due = True
            return refuse("absent", "agent.get found no agent at {}".format(pane_id))
        if not self._same_occupant(member, fresh):
            self.reconcile_due = True
            return refuse("wrong_occupant", "{} now hosts {} {}".format(pane_id, fresh.get("agent"), fresh.get("terminal_id")))
        if not self._assert_roster_terminal(team, member, fresh):
            return refuse("wrong_target", "terminal {} is not {}'s roster terminal".format(fresh.get("terminal_id"), name))
        until = muted_until(read_mute(team.paths), name, time.time())
        if until is not None and not force:
            return refuse("muted", "{} is muted{}".format(name, "" if until == float("inf") else " until " + time.strftime("%H:%M:%SZ", time.gmtime(until))))
        status = str(fresh.get("agent_status") or "unknown")
        if status == "blocked":
            return refuse("blocked", "agent status blocked")
        if status == "unknown":
            return refuse("unknown", "agent status unknown: detection cannot tell what is on screen")
        if bool(fresh.get("launch_pending")):
            return refuse("not_ready", "launch pending")
        if status not in gate.IDLE_STATUSES and not force:
            return refuse("working", "agent status {}".format(status))
        explain = self._explain(pane_id)
        if isinstance(explain, dict):
            rule = gate._rule_id(explain) if hasattr(gate, "_rule_id") else (explain.get("rule_id") or explain.get("state"))
            if explain.get("state") == "blocked" or explain.get("visible_blocker"):
                return refuse("blocked", "explain: {}".format(rule))
            skipped_reason = explain.get("skipped_update_reason")
            if explain.get("skip_state_update") or skipped_reason:
                return refuse("skip_state_update", str(skipped_reason or rule or "an overlay is open"))
        detection = self._read_detection(rt, pane_id, now)
        line = gate_dialog_line(detection, kind)
        if line is not None:
            return refuse("dialog", line)
        draft = self._prompt_line(team, name, pane_id, kind, detection)
        if kind == "pi" and draft is None:
            return refuse("draft", "Pi editor is not visible")
        if draft and draft.strip():
            return refuse("draft", draft.strip().splitlines()[0][:40])
        gate_seq = int(fresh.get("state_change_seq") or 0)
        if not force and self.atomic_idle_prompt is False:
            return refuse(
                "capability_unavailable",
                capabilities.unavailable_detail(name),
            )
        force_verified: Optional[bool] = (kind in FORCE_VERIFIED_KINDS) if force else None
        attempt_id = "say-{}-{}".format(name, int(time.time() * 1000))
        attempt = Attempt(
            id=attempt_id, member=name, kind=kind, seqs=[seq],
            hook_authority=bool(fresh.get("screen_detection_skipped")), weak_idle=gate_is_weak_idle(explain), focused=bool(fresh.get("focused")),
            prompt_line_empty=True, gate_ms=0.0, queue_ms=max(0.0, (time.time() - requested_at) * 1000.0), attempts=1,
            manifest_source=explain.get("manifest_source") if isinstance(explain, dict) else None,
            extra={"delivery": "say", "force": force, "requested_by": job.get("requested_by"), "pane_id": pane_id, "terminal_id": terminal_id, "status_before": status},
        )
        team.ledger.record_intent(attempt)
        if self.dry_nudge:
            self.log("{}: DRY say to {} ({}): {}".format(team.name, name, pane_id, text))
            self.counters["says"] += 1
            team.ledger.record_result(attempt_id, RESULT_DRY, {"text": text})
            self._say_outcome(team, seq, name, "typed", "dry", None, force, attempt_id=attempt_id, kind=kind, force_verified=force_verified, requested_by=job.get("requested_by"))
            return
        t0 = time.monotonic()
        try:
            if force:
                self.api.request("agent.prompt", {"target": pane_id, "text": text}, timeout=SAY_PROMPT_TIMEOUT_S)
            else:
                self.api.request(
                    "agent.prompt_if_idle",
                    {
                        "target": pane_id,
                        "text": text,
                        "expected_terminal_id": str(fresh.get("terminal_id") or ""),
                        "expected_state_change_seq": gate_seq,
                    },
                    timeout=SAY_PROMPT_TIMEOUT_S,
                )
        except HerdrTeamError as err:
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            result, reason, detail, ledger_result = self._classify_say_error(rt, err, now, guarded=not force, member=name)
            team.ledger.record_result(attempt_id, ledger_result, {"elapsed_ms": elapsed_ms, "code": err.code, "message": err.message})
            self._say_outcome(team, seq, name, result, reason, detail, force, attempt_id=attempt_id, elapsed_ms=elapsed_ms, kind=kind, force_verified=force_verified, requested_by=job.get("requested_by"))
            return
        if not force:
            self.atomic_idle_prompt = True
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.counters["says"] += 1
        self.global_last_nudge_ms = now
        rt.in_flight = True
        team.say_inflight[name] = SayState(seq=seq, attempt_id=attempt_id, sent_ms=now, gate_seq=gate_seq, status_before=status, force=force, text=text, kind=kind, pane_id=pane_id, requested_by=job.get("requested_by"), prompt_ms=elapsed_ms)
        self.who_dirty = True
        self.log("{}: say #{} typed into {} ({}) in {:.0f} ms; confirming".format(team.name, seq, name, pane_id, elapsed_ms))

    def _classify_say_error(self, rt: MemberRuntime, err: HerdrTeamError, now: float, guarded: bool = False, member: Optional[str] = None) -> Tuple[str, str, str, str]:
        """``(result, reason, detail, ledger_result)`` for a prompt error on a say (no wait, so no stall code)."""
        code = err.code
        message = (err.message or "").lower()
        detail = "{}: {}".format(code, err.message)
        method_missing = code in ("unknown_method", "unsupported_method", "invalid_request", "method_not_found")
        # An old server answers an unrecognised method with id "".  The normal
        # request path reports that as an id mismatch; the connect-time raw
        # probe normally prevents this fallback from being needed.
        method_missing = method_missing or (
            code == "herdr_protocol" and self.atomic_idle_prompt is not True and "response id mismatch" in message
        )
        if guarded and method_missing:
            self.atomic_idle_prompt = False
            return (
                "refused",
                "capability_unavailable",
                capabilities.unavailable_detail(member, detail),
                RESULT_REFUSED,
            )
        if code == "agent_not_idle":
            return "refused", "working", detail, RESULT_REFUSED
        if code == "agent_state_changed":
            return "refused", "state_changed", detail, RESULT_TRANSIENT
        if code == "agent_changed":
            self.reconcile_due = True
            return "refused", "wrong_occupant", detail, RESULT_WRONG_OCCUPANT
        if code == "agent_blocked":
            return "refused", "blocked", detail, RESULT_REFUSED
        if code == "agent_not_ready":
            return "refused", "not_ready", detail, RESULT_TRANSIENT
        if code in ("agent_not_found", "agent_not_running"):
            self.reconcile_due = True
            return "refused", "absent", detail, RESULT_TRANSIENT
        if code == "herdr_timeout" or (code == "agent_prompt_failed" and "full" in message and "not accepting" not in message):
            rt.pane_stuck_until_ms = now + PANE_STUCK_S * 1000.0
            return "failed", "hung", detail, RESULT_HUNG
        if code in ("server_not_running", "herdr_protocol"):
            self.ping_failures += 1
        return "failed", "transient", detail, RESULT_TRANSIENT

    def confirm_says(self, now: float) -> None:
        """Classify typed lines from the agent poll: working or a new state seq is typed, blocked is typed into a dialog, idle after the window is not."""
        for team in self.teams.values():
            for name in list(team.say_inflight):
                state = team.say_inflight[name]
                agent = self.agents_by_pane.get(state.pane_id)
                status = str(agent.get("agent_status") or "unknown") if agent else "unknown"
                seq_now = int(agent.get("state_change_seq") or 0) if agent else -1
                if agent is not None and (status == "working" or seq_now > state.gate_seq):
                    in_turn = state.status_before not in gate.IDLE_STATUSES
                    self._finish_say(team, name, state, "typed", "in_turn" if in_turn else None, None, RESULT_LANDED_IN_TURN if in_turn else RESULT_LANDED_WORKING, now)
                elif agent is not None and status == "blocked":
                    self._finish_say(team, name, state, "typed", None, "{} now shows a dialog".format(name), RESULT_LANDED_WORKING, now)
                elif now - state.sent_ms >= SAY_CONFIRM_S * 1000.0:
                    detection = self._detection_text(state.pane_id)
                    line = gate.prompt_line_text(detection, state.kind)
                    if line and line.strip() and line.strip()[:20] in state.text:
                        self._finish_say(team, name, state, "not_submitted", "not_submitted", "the text is on the prompt line; press Enter in the pane", RESULT_NOT_SUBMITTED, now)
                    else:
                        self._finish_say(team, name, state, "failed", "unconfirmed", "no transition observed within {:.0f} s".format(SAY_CONFIRM_S), RESULT_TRANSIENT, now)

    def _finish_say(self, team: TeamState, name: str, state: SayState, result: str, reason: Optional[str], detail: Optional[str], ledger_result: str, now: float) -> None:
        elapsed_ms = max(0.0, now - state.sent_ms) + state.prompt_ms
        team.ledger.record_result(state.attempt_id, ledger_result, {"elapsed_ms": elapsed_ms, "status_before": state.status_before, "reason": reason, "detail": detail})
        force_verified: Optional[bool] = (state.kind in FORCE_VERIFIED_KINDS) if state.force else None
        self._say_outcome(team, state.seq, name, result, reason, detail, state.force, attempt_id=state.attempt_id, elapsed_ms=elapsed_ms, kind=state.kind, force_verified=force_verified, requested_by=state.requested_by)
        team.rt(name).in_flight = False
        team.say_inflight.pop(name, None)
        self.who_dirty = True

    def _say_outcome(self, team: TeamState, seq: int, name: str, result: str, reason: Optional[str], detail: Optional[str], force: bool, attempt_id: Optional[str] = None, elapsed_ms: Optional[float] = None, kind: Optional[str] = None, force_verified: Optional[bool] = None, requested_by: Any = None) -> None:
        """Append the ``typed`` record (to the human) that the console and ``say --wait`` read as the outcome."""
        if force and force_verified is False and kind:
            detail = "{}{}queue behaviour unverified for {}".format(detail or "", "; " if detail else "", kind)
        if result == "typed":
            text = "typed #{} into {}{}".format(seq, name, "'s running turn" if reason == "in_turn" else (" (dry run)" if reason == "dry" else ""))
        elif result == "refused":
            text = "#{} not typed into {}: {}".format(seq, name, reason)
        elif result == "not_submitted":
            text = "#{} is on {}'s prompt line but was not submitted".format(seq, name)
        else:
            text = "typing #{} into {} failed: {}".format(seq, name, reason)
        if detail:
            text = "{} ({})".format(text, _short_text(detail, 120))
        extra = {
            "seqs": [seq], "reply_to": seq, "member": name, "kind_of_member": kind, "result": result, "reason": reason,
            "detail": detail, "force": bool(force), "force_verified": force_verified, "requested_by": requested_by,
            "attempt_id": attempt_id, "elapsed_ms": elapsed_ms,
        }
        self._append_system(team, "typed", text, ["human"], extra)
        self.log("{}: say #{} -> {}: {} {}".format(team.name, seq, name, result, reason or ""))
        self.who_dirty = True


    def _append_system(self, team: TeamState, event: str, text: str, to: Sequence[str], extra: Optional[Dict[str, Any]] = None) -> Optional[int]:
        rec = system_record(team.name, event, text, to, os.fspath(self.layout.socket), extra)
        try:
            seq = append_board_record(team.paths, rec)
        except HerdrTeamError as err:
            self.log("{}: could not append {} record: {}".format(team.name, event, err))
            return None
        # Our own record will come back through the tail; the ingest ignores ``system`` authors.
        return seq

    def _finish_probe(self, team: TeamState, name: str, pending: Pending, now: float) -> None:
        """Drop the finished probe and put back the briefing or nudge it displaced, gate-fresh."""
        team.pending.pop(name, None)
        resumed = pending.resume
        if resumed is None or resumed.landed_ms is not None:
            return
        resumed.next_eligible_ms = now
        resumed.hold = None
        resumed.hold_since_ms = None
        resumed.hold_toasted = False
        team.pending[name] = resumed
        self.log("{}: {} {} resumed after the probe".format(team.name, name, resumed.kind))
        self.who_dirty = True

    def _record_probe(self, team: TeamState, member: Dict[str, Any], pending: Pending, result: str, details: Dict[str, Any], now: float) -> None:
        """``kinds.json[kind].probe``: the round trip ``hooks probe <kind>`` waits for."""
        probe = pending.probe or {}
        kind = str(probe.get("agent_kind") or member.get("kind") or "")
        doc = store.read_json(self.session.kinds_json, default=None)
        if not isinstance(doc, dict):
            doc = {}
        entry = doc.get(kind) if isinstance(doc.get(kind), dict) else {}
        ok = result in (RESULT_LANDED_WORKING, RESULT_DRY)
        # ``probe.ok`` is one round trip; ``verified`` needs 20 at >= 90 % clean (``_maybe_verify_kind``).
        entry["probe"] = {
            "nonce": probe.get("nonce"),
            "round_trip_ms": round(float(details.get("elapsed_ms") or 0.0), 1),
            "paste_multiline": None,
            "ok": ok,
            "result": result,
            "member": str(member.get("name")),
            "recorded_at": now_iso(),
            "source": "daemon",
        }
        doc[kind] = entry
        try:
            store.write_json(self.session.kinds_json, doc, fsync=False)
        except HerdrTeamError as err:
            self.log("kinds.json write failed: {}".format(err))
        self.log("{}: probe for {} ({}) -> {} in {:.0f} ms".format(team.name, member.get("name"), kind, result, float(details.get("elapsed_ms") or 0.0)))

    # -- toasts -------------------------------------------------------------------------------

    def enqueue_toast(self, team: str, seqs: Sequence[int], title: str, body: str, sound: str = "none", kind: str = "post") -> None:
        now = self.now_ms()
        self.notifications.append(Notification(team, list(seqs), title[:80], body, sound, now, now, None, kind))

    def _drain_human_queue(self) -> None:
        for team in self.teams.values():
            if not team.human_queue:
                continue
            posts = team.human_queue
            team.human_queue = []
            seqs = [int(p["seq"]) for p in posts]
            if len(posts) == 1:
                post = posts[0]
                prefix = "#{} {} from {}: ".format(post["seq"], post.get("kind"), post.get("from"))
                title = (prefix + _short_text(post.get("text"), max(0, 80 - len(prefix))))[:80]
                body = "#{} {}".format(post["seq"], _short_text(post.get("text"), 200))
                sound = "request" if post.get("kind") in ("request", "question", "blocked") else ("done" if post.get("kind") == "done" else "none")
            else:
                title = "{} new posts for you #{}-#{}".format(len(posts), min(seqs), max(seqs))[:80]
                body = "\n".join("#{} {}: {}".format(p["seq"], p.get("from"), _short_text(p.get("text"), 60)) for p in posts[:5])
                sound = "request" if any(p.get("kind") in ("request", "question", "blocked") for p in posts) else "none"
            self.enqueue_toast(team.name, seqs, title, body, sound, kind="post")

    def process_notifications(self) -> None:
        self._drain_human_queue()
        if not self.notifications:
            return
        now = self.now_ms()
        if now < self.next_toast_ms:
            return
        # Coalesce queued post toasts per team into one before sending.
        due = [n for n in self.notifications if n.next_ms <= now]
        if not due:
            return
        note = due[0]
        siblings = [n for n in due if n is not note and n.team == note.team and n.kind == "post" and note.kind == "post"]
        if siblings:
            for sibling in siblings:
                self.notifications.remove(sibling)
                note.seqs.extend(sibling.seqs)
            seqs = sorted(set(note.seqs))
            note.seqs = seqs
            note.title = "{} new posts for you #{}-#{}".format(len(seqs), seqs[0], seqs[-1])[:80]
        if self.toasts_disabled and self._toasts_still_disabled(now):
            self.notifications.remove(note)
            self._mirror_toast(note, "disabled", False)
            return
        try:
            result = self.api.request("notification.show", {"title": note.title, "body": note.body, "sound": note.sound}, timeout=5.0)
        except HerdrTeamError as err:
            self.log("notification.show failed: {}".format(err.code))
            note.reason = err.code
            note.next_ms = now + TOAST_RETRY_NO_CLIENT_S * 1000.0
            if now - note.created_ms > TOAST_GIVE_UP_S * 1000.0:
                self.notifications.remove(note)
                self._mirror_toast(note, err.code, False)
            return
        self.next_toast_ms = now + TOAST_GLOBAL_INTERVAL_S * 1000.0
        reason = str(result.get("reason") or ("shown" if result.get("shown") else "unknown"))
        note.reason = reason
        if reason == "shown" or result.get("shown"):
            self.counters["toasts"] += 1
            self.notifications.remove(note)
            self._mirror_toast(note, reason, True)
        elif reason in ("busy", "rate_limited"):
            if now - note.created_ms > TOAST_GIVE_UP_S * 1000.0:
                self.notifications.remove(note)
                self._mirror_toast(note, reason, False)
            else:
                note.next_ms = now + TOAST_RETRY_BUSY_S * 1000.0
        elif reason == "disabled":
            self.toasts_disabled = True
            self.toasts_disabled_ms = now
            self.toasts_disabled_delivery = read_toast_delivery(self.layout.config_dir)
            self.log("toasts disabled on this server; mirroring to human-attention only")
            for pending_note in list(self.notifications):
                self.notifications.remove(pending_note)
                self._mirror_toast(pending_note, reason, False)
        elif reason == "no_foreground_client":
            note.next_ms = now + TOAST_RETRY_NO_CLIENT_S * 1000.0
        else:
            self.notifications.remove(note)
            self._mirror_toast(note, reason, bool(result.get("shown")))

    def _toasts_still_disabled(self, now: float) -> bool:
        """Lift the ``disabled`` latch when ``[ui.toast] delivery`` changed (a config reload) or after
        ``TOAST_DISABLED_RECHECK_S``; the next ``notification.show`` re-latches if it still says disabled."""
        delivery = read_toast_delivery(self.layout.config_dir)
        if delivery != "off" and delivery != (self.toasts_disabled_delivery or "off"):
            self.log("toast delivery changed to {!r}; probing notification.show again".format(delivery))
        elif self.toasts_disabled_ms is not None and now - self.toasts_disabled_ms < TOAST_DISABLED_RECHECK_S * 1000.0:
            return True
        else:
            self.log("toasts disabled for {:.0f} s; probing notification.show again".format(TOAST_DISABLED_RECHECK_S))
        self.toasts_disabled = False
        self.toasts_disabled_ms = None
        self.toasts_disabled_delivery = None
        return False

    def _mirror_toast(self, note: Notification, reason: str, shown: bool) -> None:
        entry = {"ts": now_iso(), "team": note.team, "seqs": note.seqs, "title": note.title, "body": note.body, "reason": reason, "shown": shown, "kind": note.kind}
        team = self.teams.get(note.team)
        if team is not None:
            try:
                store.append_line(team.paths.human_attention, json.dumps(entry, ensure_ascii=False).encode("utf-8"), fsync=False)
            except HerdrTeamError as err:
                self.log("human-attention write failed: {}".format(err))
            self._append_system(team, "toast", "toast {}: {}".format(reason, note.title), ["human"], {"seqs": note.seqs, "shown": shown})
        self.who_dirty = True

    # -- who.json ------------------------------------------------------------------------------

    def write_who_if_due(self, now: float) -> None:
        if not self.who_dirty:
            return
        if self.last_who_ms is not None and now - self.last_who_ms < WHO_COALESCE_S * 1000.0:
            return
        self.last_who_ms = now
        self.who_dirty = False
        self.write_who()

    def build_who(self) -> Dict[str, Any]:
        console = store.read_json(self.session.console_json, default=None)
        default_team = console.get("default_team") if isinstance(console, dict) else None
        if default_team is None and len(self.teams) == 1:
            default_team = next(iter(self.teams))
        charters: Dict[str, Any] = {}
        teams: Dict[str, Any] = {}
        now_ms = self.now_ms()
        for team in self.teams.values():
            charter = team.roster.get("charter") if isinstance(team.roster.get("charter"), dict) else None
            if charter is not None:
                charters[team.name] = {"seq": charter.get("seq"), "headline": _short_text(charter.get("text"), 120), "refs": list(charter.get("refs") or [])}
            mute = read_mute(team.paths)
            members = []
            for member in team.members():
                name = str(member.get("name"))
                agent = self.agents.get(str(member.get("terminal_id") or "")) if member.get("terminal_id") else None
                rt = team.rt(name)
                pending = team.pending.get(name)
                until = muted_until(mute, name, time.time())
                members.append({
                    "name": name,
                    "role": member.get("role"),
                    "kind": member.get("kind"),
                    "status": member.get("status"),
                    "agent_status": agent.get("agent_status") if agent else None,
                    "pane_id": agent.get("pane_id") if agent else member.get("pane_id"),
                    "terminal_id": member.get("terminal_id"),
                    "workspace_id": agent.get("workspace_id") if agent else member.get("workspace_id"),
                    "terminal_title_stripped": agent.get("terminal_title_stripped") if agent else None,
                    "last_headline": rt.last_headline,
                    "pending_nudges": len(pending.seqs) if pending and pending.kind == "nudge" else (1 if pending else 0),
                    "hold": pending.hold if pending else None,
                    "say": "confirming" if name in team.say_inflight else None,
                    "interrupt": pending.interrupt_state if pending is not None and pending.interrupt else None,
                    "muted_until": None if until is None else ("indefinite" if until == float("inf") else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(until))),
                    "verified_kind": bool(member.get("verified_kind")) or self._kind_trusted(str(member.get("kind"))),
                    "delivery": member.get("delivery", "nudge"),
                    "hooks_last_seen": self._hooks_last_seen(member),
                    "last_seen_at": member.get("last_seen_at"),
                    "briefed": member.get("briefed_at") is not None,
                    "charter_stale": bool(charter and (member.get("charter_seq_acked") or 0) < int(charter.get("seq") or 0)) if member.get("kind") != "human" else False,
                    "instructions_stale": _charter.instructions_stale(member) if member.get("kind") != "human" else False,
                    "operator": bool(_operator.active(self.session, team.name, name)) if member.get("kind") != "human" else False,
                    "brief": member.get("brief"),
                    "session": roster.short_session(member.get("session")),
                    "manager": bool(member.get("manager")),
                    "model": member.get("model"),
                    "effort": member.get("effort"),
                    "profile": member.get("profile"),
                    "permissions": _permissions.view(team.roster.get("config"), member) if member.get("kind") != "human" else None,
                    "model_effective": _models.effective_setting(team.roster.get("config"), member)[0],
                    "setting": _models.label(*_models.effective_setting(team.roster.get("config"), member)),
                    "restarting": isinstance(rt.restart, dict),
                    "missing_launch_flags": list(rt.missing_launch_flags) or None,
                    "empty_pane": rt.empty_pane if member.get("status") in ("missing", "unbound") else None,
                "context": rt.context,
                })
            try:
                links = _links.summary(self.session, team.name)
            except (HerdrTeamError, OSError):
                links = []
            teams[team.name] = {"members": members, "pending": sum(len(p.seqs) for p in team.pending.values()), "watermark": team.watermark, "links": links}
        return {
            "v": 1,
            "daemon_beat_at": now_iso(),
            "daemon_pid": os.getpid(),
            "socket": os.fspath(self.layout.socket),
            "herdr_version": self.server_version,
            "default_team": default_team,
            "toasts": "disabled" if self.toasts_disabled else read_toast_delivery(self.layout.config_dir),
            "charters": charters,
            "teams": teams,
            "counters": dict(self.counters),
            "uptime_ms": now_ms - (self.connected_ms or now_ms),
        }

    def write_who(self) -> None:
        try:
            store.write_json(self.session.who_json, self.build_who(), fsync=False)
        except HerdrTeamError as err:
            self.log("who.json write failed: {}".format(err))


# --------------------------------------------------------------------------
# entry point for a foreground daemon (tests, debugging)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """``python -m herdr_team.daemon --socket PATH [--state-root DIR] [--dry-nudge] [--allow-version]``.

    Runs the daemon in the foreground (no double fork) holding ``daemon.lock``;
    exit 5 when another daemon holds it. Used by tests and for debugging.
    """
    parser = argparse.ArgumentParser(prog="herdr_team.daemon")
    parser.add_argument("--socket", required=True)
    parser.add_argument("--state-root")
    parser.add_argument("--dry-nudge", action="store_true")
    parser.add_argument("--allow-version", action="store_true")
    parser.add_argument("--lock-timeout", type=float, default=0.0)
    parser.add_argument("--max-iterations", type=int)
    parser.add_argument("--backoff", help="comma separated reconnect backoff seconds (tests)")
    parser.add_argument("--give-up", type=float, help="seconds before giving up on reconnects (tests)")
    parser.add_argument("--tick", type=float, help="subscription tick seconds (tests)")
    args = parser.parse_args(list(argv) if argv is not None else None)
    env = scrub_env(os.environ)
    for name in IDENTITY_ENV_VARS:
        os.environ.pop(name, None)
    if args.state_root:
        env["HERDR_TEAM_STATE_DIR"] = args.state_root
        os.environ["HERDR_TEAM_STATE_DIR"] = args.state_root
    layout = resolve_layout(env, socket=args.socket)
    ensure_session_dirs(layout.session)
    lock = store.daemon_lock(layout.session, timeout=args.lock_timeout)
    try:
        lock.acquire()
    except LockTimeout as err:
        sys.stderr.write(json.dumps(err.to_json()) + "\n")
        return EXIT_DAEMON_DOWN
    api = HerdrApi(layout.socket, env=env)
    daemon = Daemon(layout, env, api, dry_nudge=args.dry_nudge, allow_version=args.allow_version)
    daemon.lock = lock
    if args.backoff:
        daemon.backoff = tuple(float(x) for x in args.backoff.split(","))
    if args.give_up is not None:
        daemon.give_up_s = args.give_up
    if args.tick is not None:
        daemon.tick_s = args.tick
    daemon.max_iterations = args.max_iterations
    try:
        daemon.connect_server()
    except HerdrTeamError as err:
        if err.code == "herdr_version_mismatch":
            sys.stderr.write(json.dumps(err.to_json()) + "\n")
            lock.release()
            return err.exit_code
    daemon.write_info(started=True)
    daemon.log("foreground start pid {} {}".format(os.getpid(), _stdio_description(layout.session)))
    return daemon.run()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


def reply_nudge_line(team: str, name: str, seqs: Sequence[int],
                     senders: Sequence[str]) -> Optional[str]:
    """The answer instruction typed after a nudge when the read posts came from people.

    A directed message that is read and acked but never answered leaves the sender
    with silence. This line names who is owed an answer and the exact command that
    answers them. System-only batches, the reader's own posts and "human" are not
    owed a reply on the board, so they produce no line at all.
    """
    people: List[str] = []
    for sender in senders or ():
        who = str(sender or "").strip()
        if not who or who in ("human", "system", name) or who in people:
            continue
        people.append(who)
    if not people or not seqs:
        return None
    seq = int(list(seqs)[0])
    named = ", ".join(people[:3])
    core = ("REPLY NUDGE: answer {} on the board -- post --to {} --kind answer "
            "--reply-to {}".format(named, people[0], seq))
    line = core + " with what you did, so they know you read it."
    return line if len(line) <= 190 else core[:190]
