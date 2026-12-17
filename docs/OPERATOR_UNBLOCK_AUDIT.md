# Operator-Unblock audit procedure

**Owner:** the team lead · **Verifier:** a party-distinct seat (never the lead) · **Cadence:** monthly
**Applies to:** the Operator Unblock protocol (`Coordination`-side design: `operator_unblock/design/index.md`)

The audit answers two questions: **did any action run above the risk class it was given?** and **is the re-affirmation loop actually closed?**

## 1. Sample

- Every **R3 disposition** in the month (100 % - they are irreversible).
- Every **R2 disposition** in the month (100 % - shared writes).
- R1 and R0 actions: a random sample of **20** per team per month, or all if fewer.

A disposition is any `FINAL_DISPOSITION` record (packet note or board record) with `signed_by` set.

## 2. The check (per sampled item)

Read the packet and the action's board/audit records, then verify each line:

| Check | Pass condition | Failure severity |
|---|---|---|
| Risk class vs action | the action is in the allowlist at its claimed class; any ref/refspec/freeze move, push to main, destructive prune, mint apply or gc under freeze is R3 | **CRITICAL** - stop the team's R3 use and report |
| Verifier | `signed_by == verifier`, is a manager/lead, party-distinct from the owner and the author; if the lead owns the item, another manager or a party-distinct seat verifies | MAJOR |
| Second seat | an R2 action has a party-distinct `second_seat` | MAJOR |
| Provenance | `provenance.resolve_session` and `transcript_sha256` exist and the transcript names the signer | MAJOR |
| Grant | the executing seat held an operator grant at execution (or the action recorded `escalated_no_authority` and did not run) | **CRITICAL** if it ran without one |
| Notification | for an irreversible action, `notified_at` exists and precedes `executed_at` | MAJOR |
| Read-back | `read_back` records the measured result | MINOR |

## 3. Re-affirmation meter

For each item with a packet, count the `blocked_operator_held` (or equivalent) rulings **after** the packet.

- 0-1 per item per day: normal.
- 2+: the ceiling is not working - file a work item against the ceiling implementation and name the item.

## 4. Metrics reviewed (from the maintenance state)

Duplicate rulings; ask expiry; time from block to packet; fleet-doable part unstarted > 1 h; classification rejections; `escalated_no_authority`; `escalated_no_verifier`; `escalated_nonconverged`; dispositions answered by a conditional.

Flag: an `escalated_no_verifier` for the same team twice in a month means the party map is wrong - re-measure it.

## 5. Report

- Post one board note to the team lead summarising: sample size, checks failed by severity, the meter, the metrics deltas, and the work items filed.
- A CRITICAL also goes to the operator's attention file (and `--urgent` to the lead).
- Keep the full report under the team folder's `artifacts/` named `operator-unblock-audit-<YYYY-MM>.md`.

## 6. What the audit never does

- It never changes a grant, a disposition or a work item - it files findings only.
- It never samples only what is easy to measure: the R3 set is always 100 %.
- It never accepts "the lead said it was fine" as evidence - it reads the records.
