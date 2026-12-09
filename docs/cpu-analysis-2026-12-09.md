# CPU Analysis — 2026-12-09

Durable record of an investigation into "large CPU usage" on this machine: what was
actually consuming CPU, what was fixed, what was measured before and after, and what
remains. Every number below is measured on this host (24 logical cores, AMD Ryzen
Threadripper PRO 7945WX, Windows 11 Pro). "core%" means percent of **one** logical
core; machine% = core% / 24.

Owner request: turn collie's history back on (bounded) and find/resolve the CPU
hog. The collie half is recorded in §7. This document is the CPU half.

---

## 1. Summary

| Finding | Status |
|---|---|
| `BoardStore.read(last=N)` re-parsed every archive segment to slice its tail; the lead-escalation scan ran it for every team every 30 s | **Fixed.** 4241 ms → 284 ms per all-team pass (re-measured, §2.1; 4620 → 240 at the first measurement); `_escalate_unanswered_lead_questions` went **22.3% → 2.3%** of daemon CPU |
| Daemon is a small share of the machine: ≈14–57 % of one core across three 15 s samples, 3.1 % and 5.34 % of the machine in two paired 30 s samples | Confirmed; no further daemon action urgent. The daemon's own absolute share varies between samples, so every figure is quoted with its sample (§3) |
| Two concurrent full `pytest` suites ran that evening (mine + another session's) | ≈109–110% of one core while both ran — **processes, not code**; the rule that avoids it is a single runner per host. Both have since finished |
| 88 leaked `gateway-autobalance` processes (768 MB; 78 of them 10–15 h old, still present and still 88 on re-count) | **Not fixed** — separate tool; see §5 |
| `_refresh_workdir` now the daemon's top phase (37.0%) | Characterised; bounded fix proposed in §4, not required to meet the CPU goal |
| 30 failures in the full suite (26 unique test units) | **All pre-existing or environmental.** 25 of 26 reproduce at pristine `HEAD` in a tree with none of my changes, verified by set difference; the 26th is a load-flaky 3 s timeout that passes in isolation — see §8 |
| Other top consumers: EDR `ekrn`, Zed, System, `herdr`, SearchIndexer, vmmemWSL, WmiPrvSE, and other `python` processes | Outside this repo; enumerated in §3. Total machine load moved 58 % → 29 % between two 15 s samples the same evening, so it is quoted per sample, never as a fixed figure |

**Bottom line:** the large, code-caused CPU cost in the daemon was one archive-read
pattern; it is fixed and verified. What is left of "large CPU" on this machine is
dominated by other people's/other tools' processes, not by herdr-synapse.

---

## 2. The fix: newest-first archive tail reads

### 2.1 The defect

`daemon._escalate_unanswered_lead_questions` asks the board for its most recent
2,000 records (`board_store.read(last=LEAD_ESCALATE_LOOKBACK, include_retracted=False)`,
`LEAD_ESCALATE_LOOKBACK = 2000`). A tail lives entirely in the **newest** archive
segments, but `read_detailed` computed it by concatenating **every** segment
(`read_archive_range(since, high)`) and only then slicing the end. The scan runs
for every team every `LEAD_ESCALATE_POLL_S = 30.0` seconds.

Measured cost of the old path, whole archive → keep last 2,000 (3 iterations each,
re-measured 2026-12-09 on the live boards after the fix landed):

| Team | Segments | Archive size | Whole-walk (old) | Newest-first (new) | Same records |
|---|---:|---:|---:|---:|---|
| git | 19 | 77.1 MB | 1965 ms | 64 ms | yes |
| model-experts | 13 | 52.4 MB | 1893 ms | 67 ms | yes |
| synapse | 2 | 7.8 MB | 313 ms | 91 ms | yes |
| directors | 1 | 0.3 MB | 71 ms | 62 ms | yes |
| opencove / repo | 0 | 0 | ~3 ms | ~3 ms | n/a |
| **All teams** | | | **≈4241 ms** | **≈284 ms** | **yes for every team** |

"Old" is the real pre-fix path, not an approximation: read
`read_archive_range(0, active_first)` — the whole archive below the live board's
first seq — plus the live board, `_dedupe_sorted`, then take the last 2,000. An
earlier attempt at this table read `read_archive_range(0, 2**62)` alone, which
omits the live board and returns records that are already archived; that
comparison reported "same records: NO" for every team. It was a defect in the
benchmark, not in the fix. With the live board included the record sequences are
identical for all four teams with an archive.

Per 30 s pass that is ~4.2 s → ~0.28 s, i.e. ≈16% of one core recovered on this
machine's board sizes — and it grows with archive size, which is exactly what made
it a runaway. The board has also grown since the first measurement (git 18→19
segments, 72.9→77.1 MB), which is why the absolute numbers move while the ratio
does not.

py-spy attribution, daemon before the fix (`_output/spy_daemon.raw`):
`Daemon._escalate_unanswered_lead_questions` **22.3 %** of daemon samples.
After the fix, daemon 67388 (`_output/spy_daemon2.raw`): **2.8 %**; a later sample
of daemon 63204 (`_output/spy_daemon3.raw`) shows **2.3 %**.

### 2.2 The change (`herdr_team/store.py`)

Added `BoardStore.read_archive_newest(low, high, want, …)` — walk `archive_segments()`
in reverse, stop as soon as `want` records **survive the filters**, and a static
`_survivors(...)` that applies the same `to`/`from_name`/`kind`/`thread`/
`include_retracted` filters without side effects. `read_detailed` routes the
tail-window case (`last` set, `since == 0`, no `thread`) through it; every other
query keeps the whole-archive walk exactly as before.

Applying the filters *during* accumulation (not to raw records) is what makes the
early stop safe: a tail whose newest records are retracted must not under-read.

### 2.3 Verification

- `tests/test_store_board.py::TailWindowOverAnArchiveTests` (added): 40 records
  across ≥4 rotated segments; `test_tail_matches_a_whole_archive_read` compares
  against a hand-rolled whole-archive reference over `last ∈ {1,3,7,20,100,10000}`
  × `include_retracted ∈ {True,False}`; `test_tail_reads_only_the_newest_segments`
  spies `_read_segment` and asserts fewer files are touched;
  `test_retracted_newest_records_do_not_under_read`; and a thread/filtered-tail
  test that pins the fall-back to the whole-archive path.
- Equivalence on the **live** boards: the §2.1 table is one measurement per team
  over three iterations, asserting identical record sequences between the old
  whole-archive path and the new newest-first path. Re-runnable from the method
  in §2.1.
- Fail-first: with the branch disabled the new test class fails —
  `test_tail_reads_only_the_newest_segments`, `1 failed, 3 passed, 12 subtests`
  (`_output/pytest_tailwindow_oldcode.txt`); with it enabled, `4 passed` +
  12 subtests (`_output/pytest_tailwindow.txt`).
- Targeted suite (`test_native_mode.py`, `test_store_board.py`, `test_store.py`):
  154 passed, 1 skipped, 15 subtests (`_output/pytest_native_store.txt`).

---

## 3. Machine-wide picture (measured, 15 s and 30 s windows)

Machine: 24 logical cores. Sample 2026-12-09 ~12:55, no calm-window attempt:

```
logical cores: 24, sample window: 15 s
  Id Name            CPUDelta CorePct
3632 ekrn                24.5   163.3     <- EDR, top consumer
20060 Zed               17.75   118.3
    4 System             17.47   116.5
38940 herdr             15.17   101.1
20656 SearchIndexer     13.02    86.8
25184 vmmemWSL          10.61    70.7
 6060 WmiPrvSE          10.31    68.8
63740 git                9.22    61.5
42112 python (pytest A)  9.12    60.8
60776 python (pytest B)  7.31    48.8
31540 collie             5.70    38.0
63204 python (daemon)    2.11    14.1
```

- **Total measured ≈ 1400 core% ≈ 58 % of the 24-core machine**, and the top rows
  are EDR/Zed/System/herdr/SearchIndexer/WSL — none of them herdr-synapse code.
- Repeat sample 15 min later, same script: the ordering holds (System 155,
  ekrn 147, herdr 105, WmiPrvSE 96, SearchIndexer 85, pytest A 70, pytest B 66,
  vmmemWSL 63, Zed 54, **daemon 34**, collie 16). One row in that sample is the
  measurement itself: `powershell` at 57.8 % is the script enumerating
  `Get-Process`. The tool is inside the measurement; subtract it when quoting the
  total.
- 30 s window against the live daemon, two samples ~1 h apart:
  `daemon_core_pct 37.6`, `machine_total_core_pct 1212.9` (50.5 % of machine) →
  **daemon 3.1 % of the machine**; and later `daemon_core_pct 49.3`,
  `machine_total_core_pct 923.8` (38.5 %) → **daemon 5.34 %**. The daemon's own
  core% rose while the machine total fell; in both samples it is a single-digit
  share of the machine. It is not the source of "large CPU usage" at machine
  level — it only looked large in py-spy because sampling was scoped to that
  process.
- **Two concurrent pytest suites** (PID 42112 = this session's, PID 60776 = another
  session's, own `_output/fullsuite2.txt`) together ≈ 110 % of one core, i.e. more
  than the daemon. Duplicate full-suite runs are themselves a major, easily
  avoided CPU source on this host.
- 88 leaked `gateway-autobalance` processes (44 pairs, ~4–26 MB each; 39 pairs
  ~11 h old). Little CPU each, but see §5.
- **Machine load is bursty, not a fixed ceiling.** A third 15 s sample the same
  evening (same script, after the full suite had finished) totals **693 core% = 29 %**
  of the machine, less than half the first sample. `python` is still the top
  *name* (8 processes, 145 core%) but now led by PID 60512 (89.8 core%, 193 MB — not
  the daemon; `python` is a name, not an identity), then vmmemWSL 101.6, herdr 78.5,
  SearchIndexer 71.5, ekrn 64.9, WmiPrvSE 62.2, System 61.4, **daemon 63204 at 56.5**.
  The ordering of the top rows changes between samples; the constant is that the
  daemon is one of a dozen similar-sized consumers, not the outlier. Quote the
  sample and its timestamp whenever a total is used — a single reading here is not
  a machine profile.

For honest per-process numbers, always take **CPU deltas** over a window
(`$_.CPU` is a lifetime total); Task Manager's instantaneous % is unreliable on an
overloaded host.

---

## 4. `_refresh_workdir` — the daemon's current top phase (37.0%), left as-is

After the store fix, a fresh 25 s py-spy sample of daemon 63204 (1,329 samples;
percentages recomputed from `_output/spy_daemon3.raw` for this document — a
stack counts toward every `Daemon.*` frame on it) attributes daemon CPU as:

```
37.0 %  Daemon._refresh_workdir        <- top
15.5 %  Daemon._queue_team
13.5 %  Daemon._evaluate_member
 9.2 %  Daemon.build_who
 6.6 %  Daemon._unread_mail_seqs
 3.2 %  Daemon._hooks_last_seen
 2.3 %  Daemon._escalate_unanswered_lead_questions   (was 22.3 %)
 2.2 %  Daemon._load_work
 2.1 %  Daemon._stop_requested_by_file
```

`_refresh_workdir` (`daemon.py:4507`) runs from `_reload_roster`, which
`scan_teams` calls for every team on every pass (`scan_teams` is 2 s-gated but is
called with `force=True` on connect). Inside it, `document_sync.scan` is gated to
once per 2 s per team (`team.document_scan_at`), but `workdir.render` is on the
**ungated** path and runs every call.

Measured `workdir.render` (3 iterations each, `_output/prof_render.txt`):

| Team | Members | ms/render |
|---|---:|---:|
| git | 20 | 91 |
| synapse | 6 | 65 |
| directors | 5 | 48 |
| model-experts | 11 | 47 |
| (opencove/repo have no `project_dir`) | | |

≈250 ms of render CPU for all teams per pass, dominated (per py-spy leaf frames) by
`FolderGuard.write` → `document_sync.look` → `Path.open` (re-reading every mirrored
file to prove it already holds the expected bytes: 31.9% of `_refresh_workdir`
samples are in `Path.open`), plus `charter.get_instructions` (12.6 %),
`store.read_json`, `workdir.repair_creation_scaffolds` and `instance_id`.

**Why it is not changed here:** the semantics are load-bearing. `render` re-emits
unreported holds/copies each pass, and `_refresh_workdir` is what *spends* them
(`document_sync.mark_reported`). Several tests call it twice in a row and require
the second call to re-render and consume the report
(`tests/test_daemon.py:4230-4263` — the three log-once tests;
`tests/test_auto_sync_context_oracle.py:258-267` — failed delivery must not
consume, successful delivery must; `tests/test_workdir.py` and
`tests/test_folder_invariant.py` also drive it directly, some deliberately resetting
`team.document_scan_at = None` to force a pass). Any gate must therefore be an
explicit force/invalidation signal, not a bare wall-clock interval, or those
contracts break.

**A safe form, if pursued later:** keep `render` on every call only when something
it renders for has changed — a roster revision, a failed `mark_reported`, or a
`guard` state whose `reports()` is non-empty — and skip the full mirror render
otherwise. That preserves "the second call consumes the report" (report non-empty
⇒ render runs) while removing the steady-state re-read. It needs its own measured
before/after and a fail-first test on the skip path; it is not needed to meet the
current CPU goal (daemon is ≈3 % of the machine).

**Cheaper measurement is now available, post-date:** `e3cc061` added
`PHASE_SLOW_MS = 500.0` — `_run_phase` (`daemon.py`, the wrapper around every tick
phase) logs `tick phase <name> slow: <ms>` to stderr whenever a phase exceeds
500 ms. That is the built-in replacement for the py-spy sampling used above and
should be the first tool consulted for any follow-up. Caveat: 500 ms is a high
floor, and `_refresh_workdir` at ≈250 ms per all-team pass stays silent under it —
lower `PHASE_SLOW_MS` (e.g. 50) for a profiling session rather than editing every
call site. The daemon running at the time of writing (pid 63204, digest
`f57164d9ea961e3d`) predates that commit but the file is live-loaded per start, so
a `daemon start --replace` picks it up.

Related smaller costs seen and understood, not changed:
`Cursors.get` → `BoardStore.max_seq()` ≈ 2.5 ms/call (tail scan 1.4 ms +
`_archive_max` 0.5 ms: `read_json(index.json)` + `os.listdir` each call);
`_stop_requested_by_file` re-reads `daemon.stop` per subscription loop (needed —
Windows delivers no SIGTERM to a detached process).

---

## 5. `gateway-autobalance` process leak (separate tool, not fixed here)

At sample time (and re-confirmed 2026-12-09 ~13:55): **88** `python` processes whose
command line is
`Resources\Tools\gateways\llm_management\v2\scripts\gateway-autobalance.py`.
Measured facts:

- Interpreter is `AppData\Roaming\uv\tools\litellm\Scripts\python.exe`; 84 distinct
  command lines across the 88, so they are not a single fixed invocation.
- 88 distinct parent PIDs, mostly `cmd.exe` — one process per spawn event, no
  supervisor holding them.
- Ages cluster: **78 are 10–15 h old (oldest 12.5 h, started 01:27)**, 10 are under
  6 h, and they started on **10 distinct minutes** — i.e. a periodic trigger adds a
  batch each time and nothing ever exits. Total resident **768 MB**.
- Each idles at ~0–0.36 s CPU, so they are not a CPU hog individually. 88 resident
  processes are a memory and observability problem, not this investigation's top
  consumer.

They live in `Resources\Tools\gateways\`, **outside this repo**; the fix belongs
there (find what spawns it on a timer without an exit path, and add
single-instance + age limits). Not touched in this session — killing another
tool's processes without its owner is not this repo's call.

---

## 6. How the daemon was measured (reusable)

- **First choice, after `e3cc061`:** the daemon's own tick-phase log. Any phase
  over `PHASE_SLOW_MS` (500 ms) prints `tick phase <name> slow: <ms>` to stderr.
  Lower the constant for a profiling run; it is far cheaper than attaching a
  sampler and needs no elevated privileges.
- py-spy 0.4.4, user site:
  `C:/Users/LOU/AppData/Roaming/Python/Python312/Scripts/py-spy.exe`
  `record -p <pid> -d <sec> --format raw -o _output/spy.raw` then aggregate `stack count`
  lines: leaf frame is last, callers extend leftward. (No `--duration` flag on
  `record`; `python -m py_spy` does not exist — the console script is the entry.)
  It is a sampling profiler: percentages are sample shares, so a phase that wakes
  rarely but runs long shows up differently from one that wakes every tick. The
  tick-phase log measures the latter directly.
- Daemon status/restart:
  `python -m herdr_team.cli daemon status --json`
  `python -m herdr_team.cli daemon start --replace --json`
- Per-process CPU deltas: PowerShell script capturing `$_.CPU` before/after a
  window (see `scratchpad/gap.ps1`, `daemonbl.ps1` in the session scratchpad);
  `ps -p` cannot see Windows PIDs.
- Bash-tool quoting mangles `$_`/`$p` inside `powershell -Command` — write a `.ps1`
  and run with `-File`.
- cProfile per-team render and the archive benchmark scripts are reproducible from
  the method described in §2.1 / §4 (`_output/prof_render.txt` retained).

---

## 7. Collie history (bounded) — status

Re-enabled against a bounded source, not the ~24–30 GB live `~/.claude/projects`
tree:

- `.env`: `COLLIE_TRANSCRIPT=true`,
  `COLLIE_TRANSCRIPT_ROOT=C:\Users\LOU\.claude\collie-transcripts` (bounded root).
- Bridge process honours `COLLIE_TRUSTED_USER`; HTTP 200 verified, no empty-user
  warning. Bridge CPU ≈ 22–38 % of one core (normal for its polling).
- The user's email address is configuration data and is **not** reproduced in this
  document.

---

## 8. Test failures: the 30 in the full run, attributed

Full run 2026-12-09: **30 failed, 5485 passed, 47 skipped, 7924 subtests** in
51 m 50 s (`_output/pytest_full_final.txt`). The 30 lines are **26 unique test
units** — two units report three times each, once per failing subtest parameter
(`test_available.py::CreateWithProfilesTests::…` under `spawn='x:opencode'`,
`'x:opencode/explore'`, `'x:opencode/nope'`; and
`test_folder_invariant.py::FolderInvariantExtendedOracleTests::…` under seeds 4,
19 and 29): 30 lines − 2 units × (3 lines − 1) = 26.

Attribution used three independent passes:

1. Re-running the failing five files **in isolation** in the working tree — 22
   failed, 178 passed (`_output/pytest_isolate1.txt`).
2. Running **the same five files** against a pristine `git archive HEAD` export
   (`9c9d4d1`, taken 12:57 — before `e3cc061` landed at 13:24) with the repo's
   real `pytest.ini` — 22 failed, 178 passed, the same 20 units (`comm` empty in
   both directions), so isolation and `HEAD` agree exactly.
3. A targeted run against that same export of every unit the five files did not
   cover — the `test_deliverable_round_trip`, `test_folder_invariant`,
   `test_folder_invariant_fifth` and `test_say_backend` units listed below.

A correction to an earlier version of this section: a first export attempt
aborted at collection (`FileNotFoundError: [WinError 2]`, only `herdr_team` and
`tests` had been extracted), and the "export vs working tree" file comparison
that briefly stood in for step 2 had compared a list against its own grep output
rather than two runs. Step 2 above is the real run and was re-executed to
confirm. The conclusion is unchanged; the earlier shortcut is recorded only so
the method is not repeated.

**Result: every one of the 26 is pre-existing or environmental. None is caused
by this work.** The real `HEAD` export run and the isolation run agree exactly
(22 lines / 20 units, `comm` empty both ways), so isolation is a faithful
stand-in for `HEAD`. Comparing the full run's 26 units to the export's 20:
`comm -23` leaves 6 units that only appeared under full-suite load, and
`comm -13` leaves **zero** — nothing the export fails is absent from my run.
Five of those 6 reproduce in the targeted export run (both
`LegacyDataLimitTests`; the `test_folder_invariant` oracle at seeds 4/19/29; the
`_fifth` oracle at seed 4; the `way='members'` finding script). The sixth,
`test_say_backend.py::SayCommandTests::test_wait_returns_the_outcome`, is a 3 s
`say` timeout that passes at `HEAD` and passes in isolation in both trees.
**25 of 26 reproduce at pristine `HEAD`; the 26th is load-flaky.**

| Group | Lines in full run (units) | Cause | Reproduced at pristine HEAD? |
|---|---:|---|---|
| `test_available.py` (10 units, incl. 3 `spawn=` subtests), `test_hook_shim.py` (7), `test_review_findings.py` (2), `test_schedules.py` (1) | 22 | Host-shaped: spawning real harnesses (`opencode`, a bogus python), shim quoting, POSIX process-group kill on Windows | **Yes** — all 22 in a 55.8 s run of these five files against the export |
| `test_folder_invariant.py` seeds 4/19/29 and `test_folder_invariant_fifth.py` seed 4 + `way='members'` | 5 subfailures | `PermissionError [WinError 5]` raised by the **test's own** `Disk.__init__` (`tests/test_folder_invariant.py:312`, `linked.is_dir()`) on a `canvas-assets` component mid-run. A bare directory symlink in `%TEMP%` works on this host (verified), so the trigger is the state the oracle puts it in — an intermediate symlink or an ACL left by a failed teardown — not a missing host capability. **Test-harness bug, not product code.** | **Yes** — the same 4 seeds fail from the export in 8 m 19 s |
| `test_deliverable_round_trip.py::LegacyDataLimitTests` (2) | 2 | Parser lookahead vs the documented legacy limit — see §8.1 | **Yes** — both fail in the export |
| `test_say_backend.py::SayCommandTests::test_wait_returns_the_outcome` | 1 | 3 s `say --timeout` against a live daemon under the parallel full-suite load; `say_timeout` came back with the job queued but no typed outcome | **No** — passes in isolation in both trees; load-flaky |

### 8.1 `LegacyDataLimitTests` — the one that needs a decision

- `test_legacy_semicolon_inside_one_entry_splits`
- `test_legacy_prose_with_key_value_truncates_at_the_boundary`

> Note on the base commit: the export used `9c9d4d1`, taken 12:57. `HEAD` has
> since moved to `e3cc061` (another lane: `verify_tick` bulk-read bounding +
> `PHASE_SLOW_MS` tick-phase logging). It touches `daemon.py`, `work_store.py`
> and `test_native_mode.py` — none of the failing files — so the attribution
> above is unaffected. It does *not* contain any working-tree change of mine.

**Not caused by this work.** Verified by exporting a pristine `git archive HEAD`
(commit `9c9d4d1`) to a scratch dir and calling `work_store.parse_native_comments`
directly: HEAD returns `evidence == []` where the tests expect `["D9"]` /
`["94616d9"]`. The tests' last edit was `369cf2d`; `_split_list_value`'s
lookahead regex (`…(?=\s+[A-Za-z_][A-Za-z0-9_]*=|$)`, which requires the `evidence`
token to be the last `key=` before another `key=` or end of line) arrived with
`45caa70` (W-90). With the prose in the fixture (`evidence=D9 live on git team: …`)
the lookahead no longer matches, so the parser returns `None`, not the documented
legacy limit. The two tests pin a *documented* limit and now disagree with the
parser — one of them is wrong, and someone must decide which. Logged here rather
than fixed, because changing the parser affects live attempt reconstruction.

---

## 9. What landed vs what is left

**Landed:** commit `902abb4` on `cima/lane-split-fork`, fast-forward from
`e3cc061`, pushed to the `fork` remote (`chpetoutlook/herdr-synapse`) and verified
there by `ls-remote` plus a blob read of each path. Three declared paths:
`herdr_team/store.py` (tail-window archive read, +62), `tests/test_store_board.py`
(the new test class, +76), and `docs/cpu-analysis-2026-12-09.md` (this document).
Committed bytes were re-hashed against the working-tree bytes and match; the
targeted suites were then re-run against the committed state: 4 passed / 12
subtests for `TailWindowOverAnArchiveTests` (`_output/pytest_postw574_tailwindow.txt`)
and 154 passed / 1 skipped / 15 subtests for the store, native-mode and board
files together (`_output/pytest_postw574_broad.txt`).

Other modified/untracked files in the tree (`cli.py`, `paths.py`, `render.py`,
`workdir.py`, `attribution.py`, `test_cli.py`, `test_daemon.py`, `test_export.py`,
`test_workdir.py`, `tools/revert_control.py` and its tests) are **other lanes'
work**, not this analysis — they are in the same worktree and are not mine to
commit; all 17 entries were left untouched by this commit. `e3cc061` (`daemon.py`,
`work_store.py`, `test_native_mode.py`) landed during the analysis and belongs to
another lane.

**Left for later, in priority order:**
1. Single pytest runner per host (an easy ~1 core) — two suites ran concurrently.
2. The `LegacyDataLimitTests` vs parser disagreement (§8.1): decide whether the
   documented legacy limit or `_split_list_value`'s lookahead (`45caa70`, W-90) is
   right. It fails at pristine `HEAD`, so it is not a fix-first-for-CI problem —
   it is a semantics decision that changes live attempt reconstruction.
3. The `canvas-assets` `PermissionError` in `test_folder_invariant.py:312` (§8):
   the oracle's own `Disk.__init__` should `lstat` before `is_dir()`, and the
   symlink case should be handled explicitly. Test-harness only.
4. `gateway-autobalance` leak — owner repo `Resources\Tools\gateways` (§5).
5. Optional `_refresh_workdir` steady-state skip (§4), with its own measurement.

**On the collie half (§7):** bounded history is live; no action outstanding.
