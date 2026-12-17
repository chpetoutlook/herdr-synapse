# Superuser Panes — Operator Authority from a Harness Pane

## Overview

A **superuser** is a pane or harness session that has been *designated* in a
server-side registry. A command that the server can confirm came from that
pane may exercise operator authority without a human at the keyboard.

A designation is not a roster role and not an `operator grant`:

| | Operator grant | Superuser designation |
| --- | --- | --- |
| Belongs to | a roster member | a pane or harness session |
| Reaches | one team | one team, or the whole session with `--global`; **and needs no team at all** — it can create a team, or join one, before it belongs to any |
| Expires | after 12 h by default (`--ttl 0` for never) | no expiry; until revoked |
| Needs membership | yes | no — the pane need not belong to any team |
| How proven | live grant checked on every use | registry entry **plus** one of three confirmations (below) |

The designation is the authority. Environment variables are only *lookup
keys*; they never grant anything on their own.

---

## Quick Start

### 1. Designate the pane

```bash
# A pane id, e.g. w1S:p7 (GLOBAL designation by default: reaches every team)
herdr-synapse superuser designate --pane w1S:p7

# The old per-team mirror instead
herdr-synapse superuser designate --pane w1S:p7 --team-only

# Bind a specific harness session id to the pane as well
herdr-synapse superuser designate --pane w1S:p7 --session <session-id>

# Inspect and revoke
herdr-synapse superuser list
herdr-synapse superuser revoke --pane w1S:p7
```

`designate` and `revoke` pass the operator gate. Under the operator delegation
policy (2026-12-11) a team's manager (its lead) or its operator-grant holder may
make a designation, per-team or `--global`; each write records which authority
acted. A `--global` designation reaches every team in the session and is the
broadest grant the CLI offers. Designations are unlimited and independent —
every active entry is honoured — and `designate` is idempotent for the same pane
or session.

### 2. Use the pane

Any command run from that pane — with `HERDR_PANE_ID`, or the harness session
id, present in its environment — is resolved as the designated superuser. The
pre-built `bin/synapse-superuser.cmd` launcher is provided as a convenience,
but it is byte-for-byte the ordinary `herdr-synapse.cmd` launcher: it is **not**
an authority token. The designation is what matters.

A designated seat needs **no team** to act. The designation is asked before
the "not inside a pane" (`team_required`) gate and before the harness-marker
refusal, on every platform — so the first two jobs a superuser does, creating a
team and joining one, work from a pane that belongs to no team yet:

```bash
# No --team hint, no membership: the designation is enough.
herdr-synapse create new-team --leader <member>   # a fresh team still needs --leader
herdr-synapse add new-team <target>
```

### 3. Verify

```bash
herdr-synapse me
herdr-synapse superuser list --json
```

`me` reports the resolved author (`name`, `kind`, `via`). A board record from
that seat carries `kind: "superuser"` and an `origin` naming the confirmed
`pane_id` and `session_id`. Its `from` line names the agent seat behind the
designation when a roster member is bound to that pane (the authority layer
still resolves the seat as the operator; `from` falls back to `human` only
when no seat can be named).

---

## How authority is confirmed

A designation matches only when the caller presents a pane id or harness
session id that selects it. The caller must then be confirmed as that pane by
one of three facts, strongest first:

1. **The process tree** places the process in the pane
   (`confirm_pane_ancestry`). This is a kernel fact and cannot be forged.
2. **The Herdr server's session attribution**: the pane's own agent reported
   the same harness session id this process carries (`pane.list` →
   `agent_session.value`). This is the path for shared-server harnesses such
   as **OpenCode on Windows**, where every command descends from the server
   and from whichever pane happened to start it, so the tree is not merely
   unavailable — it is wrong.
3. **A trusted executable in the caller's ancestry**: a process named
   `synapse-superuser.exe` or `synapse_superuser.exe`
   (`platform_compat.SUPERUSER_EXE_VARS`). This is the original W-16 marker
   and still works where such a process is actually the interpreter.

The designated pane must also be a real pane on the current session
(`pane.list`). If a designation matches but none of the three facts confirms
it, the command is refused `pane_mismatch` — never silently downgraded to
“not a member”. A broken or unreadable registry fails closed: it grants
nothing. The whole path is skipped under `pytest` (`_in_test_environment`).

Why not trust `HERDR_PANE_ID` alone: it is an environment variable, so a
caller can point it at another pane. Measured on the live server
(2026-10-30), a non-member pane that set another pane's `HERDR_PANE_ID` was
granted authority over two teams it did not belong to. Requiring a
server-side fact is what closes that hole. The residual risk of confirmation
2 is stated plainly: the claim is still the harness session id in the
environment, which `pane list` can show; it is weaker than the process tree
and stronger than a bare pane variable. Without it, every designated OpenCode
seat on Windows would be unusable — its CLI would refuse `pane_mismatch` on
every call, including `superuser revoke`.

---

## What you get

| Capability | Ordinary agent | Superuser |
| --- | --- | --- |
| Post to the board, read the charter | ✅ | ✅ |
| Claim and settle work | ✅ | ✅ |
| Set the charter | ❌ | ✅ |
| Set rules and instructions | ❌ | ✅ |
| Appoint a manager | ❌ | ✅ |
| Grant or revoke operator authority | ❌ | ✅ |
| Designate or revoke a superuser pane | ❌ | ✅ (`--global` included) |
| Dissolve a team, remove members, wipe | ❌ | ✅ |

A superuser can pass authority on; delegate chains record `granted_by` and
every use is audited.

---

## Audit trail

Every superuser action is written as a `superuser_action` audit event, and a
designation or revocation also appends a `superuser_designated` system record
to the board. A resolved author records where the authority came from:

```json
{
  "kind": "superuser",
  "via": "outside",
  "origin": {
    "designation_source": "designation",
    "pane_id": "w1S:p7",
    "session_id": "…"
  }
}
```

The authority write itself appears in the team's `audit.jsonl` and, where it
is a board event, in `board.jsonl`.

---

## Storage

| File | Role |
| --- | --- |
| `<session>/superuser_designations.json` | **Authoritative** registry (`DesignationRegistry`): pane/session, who designated it, when, revoked-at, source |
| `<team>/superuser-designation.json` | Secondary per-team mirror the daemon reads to reroute asks |
| `<session>/superuser-designation.json` | Mirror for a `--global` designation |

Designations survive daemon and server restarts; they are not tied to a
terminal process. Revoking one marks the registry entry revoked and removes
the mirror.

---

## Security model

| Aspect | Detail |
| --- | --- |
| Detection | Registry entry **and** one of: process tree, server session attribution, trusted executable |
| Scope | One pane/session per designation; unlimited designations; `--global` spans the session |
| Env vars | Lookup keys only — a forged `HERDR_PANE_ID` alone grants nothing |
| Mismatch | `pane_mismatch` (refused and audited), never “not a member” |
| Broken registry | Fails closed |
| Audit | Every action as `superuser_action`; designation/revoke also a board record |
| Revocation | Immediate; `superuser revoke --pane <id>` |
| Test environment | The designation path is skipped under `pytest` |

---

## Troubleshooting

| Issue | Fix |
| --- | --- |
| `pane_mismatch` | The registry matches but the caller could not be confirmed. Check `HERDR_PANE_ID` / the harness session id, and that the pane id exists on this session (`pane list`). On OpenCode/Windows this normally means the session id is missing. |
| `not_a_member` | The pane is not designated, or the designation is for a different pane. Run `herdr-synapse superuser list`; a designation is not an `operator grant`. |
| Designation “does nothing” | `synapse-superuser.cmd` alone grants nothing. Designate the pane, then run from that pane. |
| A pane was re-created | A new terminal can get a new pane id; re-designate the new pane. |
| Stale designation after a seat left | Revoke by pane id; designations do not depend on roster membership. |
| Audit missing | Superuser writes go to the team's `audit.jsonl`; check the team the command resolved (`--team`). |

---

## What a superuser is not

There is **no `resolve` command**, no `config.superuser` block, and no
built-in autonomous cross-team resolution engine. A superuser is a seat that
can run the operator's commands; whatever autonomy it shows is the agent
running in that pane following its instructions. Cross-team coordination is
done with the ordinary commands:

```bash
# Read another team's work
herdr-synapse --team <other> work list --all
herdr-synapse --team <other> board --new

# Speak to another team's seat or its manager
herdr-synapse --team <other> post --to team:<other> "…"
herdr-synapse --team <other> post --to <member> "…"

# Lend authority to a seat for a bounded time
herdr-synapse --team <other> operator grant <member> --ttl 2h --note "…"
```

`operator grant --all --team <team> [--ttl D] [--note T]` grants every current
agent member of that team in one call (each grant is announced and audited).

---

## Related files

| File | Purpose |
| --- | --- |
| `herdr_team/superuser_designations.py` | `DesignationRegistry`: authoritative storage, idempotent designate, revoke, list |
| `herdr_team/identity.py` | `_designated_superuser_author`, `_designated_pane_confirmed`, `_is_superuser_process`, `Author.superuser` |
| `herdr_team/platform_compat.py` | `SUPERUSER_EXE_VARS`, `panes_for_session_ids`, `session_ids_in_env` |
| `herdr_team/cmd_roster.py` | `_run_superuser` (`list`/`designate`/`revoke`), `_strictly_human`, `_human_only` |
| `herdr_team/charter.py` | `require_human()` superuser check |
| `bin/synapse-superuser.cmd` | Convenience launcher (identical to `herdr-synapse.cmd`; not an authority token) |

---

## Summary

1. **A designation grants authority**, not a launcher and not an environment
   variable.
2. The registry (`<session>/superuser_designations.json`) says *which* pane;
   the process tree, the server's `agent_session` attribution, or a trusted
   `synapse-superuser.exe` ancestor proves *that this process is it*.
3. Designations are unlimited, per-pane/session, do not expire, and survive
   restarts; `superuser list` shows them and `superuser revoke` ends one
   immediately.
4. Every action is audited as `superuser_action`; a mismatch is refused
   `pane_mismatch`, never silently downgraded.
5. There is no separate autonomous resolution engine — a superuser runs the
   normal operator commands.
