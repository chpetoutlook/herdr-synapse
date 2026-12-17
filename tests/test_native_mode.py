"""Unit tests for opt-in beads-native mode (CC-01..CC-05).

No live beads DB and no live team state: bd calls are mocked.
"""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from herdr_team import work as W
from herdr_team import work_store as WS
from herdr_team.errors import HerdrTeamError


def team(native=True, mode=WS.MODE_BEADS_TIER4_PARALLEL):
    return SimpleNamespace(
        name="synapse",
        config={"work_backend": mode, "beads_native": native, "beads_db": "C:/scratch/.beads"},
    )


class ConfigTests(unittest.TestCase):
    def test_flag_is_scoped_to_parallel_mode(self):
        self.assertTrue(WS.native_enabled(team()))
        self.assertFalse(WS.native_enabled(team(native=False)))
        self.assertFalse(WS.native_enabled(team(mode=WS.MODE_JSON)))
        self.assertFalse(WS.native_enabled(team(mode=WS.MODE_BEADS_TIER4)))

    def test_error_type(self):
        # W-71: it used to be a RuntimeError, which cli.main does not catch, so
        # a clean refusal escaped as a traceback with no machine-readable code.
        self.assertTrue(issubclass(WS.NativeWriteError, HerdrTeamError))
        self.assertTrue(issubclass(WS.NativeWriteError, Exception))


class GrammarTests(unittest.TestCase):
    def test_round_trip_all_prefixes(self):
        comments = [
            {"author": "Test", "created_at": "2026-11-24T21:00:01Z",
             "text": "CLAIM: owner=alice gen=1 at=2026-11-24T21:00:01Z"},
            {"author": "Test", "created_at": "2026-11-24T21:00:02Z",
             "text": "ATTEMPT #1: owner=alice gen=1 claimed=2026-11-24T21:00:01Z "
                     "settled=2026-11-24T21:00:02Z outcome=succeeded summary=first pass "
                     "deliverables=d1;d2 evidence=e1;e2 submissions=1 closed=true"},
            {"author": "Test", "created_at": "2026-11-24T21:00:03Z",
             "text": "REVIEW REQUESTED: by=bob at=2026-11-24T21:00:03Z"},
            {"author": "Test", "created_at": "2026-11-24T21:00:04Z",
             "text": "REVIEW CHANGES: by=bob at=2026-11-24T21:00:04Z note=fix the thing"},
            {"author": "Test", "created_at": "2026-11-24T21:00:05Z",
             "text": "BLOCKED: reason=waiting on gate by=bob at=2026-11-24T21:00:05Z blocked_from=in_progress"},
            {"author": "Test", "created_at": "2026-11-24T21:00:06Z",
             "text": "RULING: outcome=accepted status=done by=human at=2026-11-24T21:00:06Z\n"
                     "summary: ruled done\nevidence: C-matrix-1.txt / C-matrix-2.txt"},
        ]
        parsed = WS.parse_native_comments(comments)
        self.assertEqual(len(parsed["attempts"]), 1)
        attempt = parsed["attempts"][0]
        self.assertEqual(attempt["owner"], "alice")
        self.assertEqual(attempt["gen"], 1)
        self.assertEqual(attempt["summary"], "first pass")
        self.assertEqual(attempt["deliverables"], ["d1", "d2"])
        self.assertEqual(attempt["evidence"], ["e1", "e2"])
        self.assertEqual(attempt["submissions"], 1)
        self.assertTrue(attempt["closed"])
        self.assertEqual(parsed["review_by"], ["bob"])
        self.assertEqual(parsed["status"], W.STATUS_DONE)
        self.assertEqual(parsed["block_reason"], "waiting on gate")
        self.assertEqual(parsed["blocked_from"], "in_progress")
        self.assertEqual(parsed["rulings"][0]["evidence"],
                         ["C-matrix-1.txt", "C-matrix-2.txt"])

    def test_unknown_and_malformed_lines_are_skipped(self):
        parsed = WS.parse_native_comments([
            {"text": "totally free-form prose", "created_at": "x"},
            {"text": "ATTEMPT #bogus: owner=alice", "created_at": "x"},
            {"text": "UNBLOCKED: by=bob at=2026-11-24T21:00:07Z", "created_at": "x"},
        ])
        self.assertEqual(parsed["attempts"], [])
        self.assertIsNone(parsed["block_reason"])
        self.assertEqual(len(parsed["history"]), 1)

    def test_a_settle_after_a_changes_verdict_is_the_newer_truth(self):
        """A later settle supersedes an earlier verdict.

        W-359 was reviewed "changes" at 17:34 and then settled PARTIAL at 21:27.
        Reading comment order alone reported changes_requested, hiding that the
        item was waiting on a ruling (2026-12-02).
        """
        parsed = WS.parse_native_comments([
            {"created_at": "2026-12-02T06:17:51Z",
             "text": "CLAIM: owner=git-helper2 n=1 gen=5 at=2026-12-02T06:17:49.939Z"},
            {"created_at": "2026-12-02T16:59:54Z",
             "text": "ATTEMPT #1: owner=git-helper2 gen=5 claimed=2026-12-02T06:17:49.939Z "
                     "settled=2026-12-02T16:59:51.143Z outcome=succeeded summary=done"},
            {"created_at": "2026-12-02T17:34:38Z",
             "text": "REVIEW CHANGES: by=git-plan at=2026-12-02T17:34:36.344Z note=fix it"},
            {"created_at": "2026-12-02T21:27:19Z",
             "text": "ATTEMPT #5: owner=git-helper2 gen=5 claimed=- "
                     "settled=2026-12-02T21:27:14.331Z outcome=partial summary=applied"},
        ])
        self.assertEqual(parsed["status"], W.STATUS_PARTIAL)

    def test_a_partial_settle_is_not_a_raw_status_mismatch(self):
        """bd cannot express PARTIAL; the outcome label carries it."""
        normalize = WS.Tier4ParallelWorkStore._normalize_status_for_verify
        bead = {"status": "in_progress", "assignee": "git-helper2",
                "labels": ["synapse-outcome:partial", "synapse-work-id:W-359"]}
        self.assertEqual(normalize(bead), W.STATUS_PARTIAL)
        self.assertEqual(normalize({"status": "in_progress", "labels": []}),
                         W.STATUS_IN_PROGRESS)
    def test_close_reopen_and_cancel_free_text_survives_the_round_trip(self):
        """W-93: the three remaining free-text emitters escape, and the reader
        reads them back.

        CLOSED/REOPENED/CANCELLED were the only emitters still writing raw free
        text, and the parser kept only op/at/by -- so a close note, a reopen
        defect or a cancel reason was written to the bead and discarded on every
        native read. The text below deliberately contains ' kinds=' and ' by=',
        the tokens W-90/W-92 built the escaping for: without the escape the
        reason is truncated at the first ' by=' and its author becomes whatever
        followed that token.
        """
        AT = "2026-12-09T12:00:00Z"
        cases = [
            ("close", "note", "closed: note contains reasons"),
            ("reopen", "defect", "rework: summary=kinds=evidence by=someone at=elsewhere"),
            ("cancel", "reason", "dropped: reason has by= and at= and kinds= inside"),
        ]
        for op, field, free_text in cases:
            with self.subTest(op=op):
                event = {"op": op, "at": AT, "by": "alice", "actor": "alice",
                         "note": free_text, "reason": free_text, field: free_text}
                written = WS._native_comment(event, "alice")
                self.assertTrue(written, "the %s emitter wrote nothing" % op)
                # escaped, so the free text cannot impersonate structured tokens
                self.assertIn("%20", written)
                parsed = WS.parse_native_comments(
                    [{"text": written, "author": "alice", "created_at": AT}])
                history = parsed["history"]
                self.assertEqual(len(history), 1)
                record = history[-1]
                self.assertEqual(record[field], free_text)
                # and the structured fields after the free text are still right
                self.assertEqual((record["by"], record["at"]), ("alice", AT))

    def test_a_comment_written_before_the_escape_still_reads_back(self):
        """The escape is additive: raw text written by an older build parses.

        _nunescape must be a no-op on anything without a %XX sequence, or every
        historical close/reopen/cancel note would be lost by adding the reader.
        """
        raw_comment = "REOPENED: defect=plain old reason by=bob at=2026-12-01T00:00:00Z"
        parsed = WS.parse_native_comments(
            [{"text": raw_comment, "author": "bob",
              "created_at": "2026-12-01T00:00:00Z"}])
        record = parsed["history"][-1]
        self.assertEqual(record["defect"], "plain old reason")
        self.assertEqual((record["by"], record["at"]),
                         ("bob", "2026-12-01T00:00:00Z"))



class NativeWriteTests(unittest.TestCase):
    def test_comment_failure_is_explicit_and_propagates(self):
        calls = []
        original_run_bd = WS._run_bd
        original_bead_id = WS._native_bead_id

        def fake_bd(args, **kwargs):
            calls.append(args[0])
            if args[0] == "update":
                return 0, "", ""
            if args[0] == "comments":
                return 3, "", "injected comment failure"
            return 0, "", ""

        WS._run_bd = fake_bd
        WS._native_bead_id = lambda _team, _wid: "bd-test"
        try:
            with self.assertRaises(WS.NativeWriteError) as ctx:
                WS.native_write(team(), {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1}, "alice")
            self.assertIn("lifecycle comment failed", str(ctx.exception))
            self.assertIn("update", calls)
            self.assertIn("comments", calls)
        finally:
            WS._run_bd = original_run_bd
            WS._native_bead_id = original_bead_id

    def test_review_uses_native_state_dimension(self):
        calls = []
        original_run_bd = WS._run_bd
        original_bead_id = WS._native_bead_id

        def fake_bd(args, **kwargs):
            calls.append(args)
            return 0, "", ""

        WS._run_bd = fake_bd
        WS._native_bead_id = lambda _team, _wid: "bd-test"
        try:
            WS.native_write(team(), {"op": W.OP_REVIEW, "id": "W-1", "verdict": "changes"}, "bob")
            state_calls = [a for a in calls if a and a[0] == "set-state"]
            self.assertEqual(len(state_calls), 1)
            self.assertEqual(state_calls[0][2], "synapse_review=changes")
        finally:
            WS._run_bd = original_run_bd
            WS._native_bead_id = original_bead_id


class UnblockRestoresTheInterruptedStandingTests(unittest.TestCase):
    """An unblock restores the standing the block interrupted.

    Live defect (2026-12-08, surfaced by the lead's own `work unblock W-51`
    and `W-54`): native_write sent every unblock to `in_progress` while
    W._apply restored `blocked_from`. A row blocked before anyone claimed it
    (cache `assigned`) came back as `in_progress` on the bead and `assigned` in
    the cache - a permanent status_mismatch that no verb could repair, because
    the BLOCKED comment recorded `blocked_from=-` and so knew nothing to
    restore.
    """

    def _write(self, event):
        calls = []
        original_run_bd = WS._run_bd
        original_bead_id = WS._native_bead_id

        def fake_bd(args, **kwargs):
            calls.append(args)
            return 0, "", ""

        WS._run_bd = fake_bd
        WS._native_bead_id = lambda _team, _wid: "bd-test"
        try:
            WS.native_write(team(), event, "alice")
        finally:
            WS._run_bd = original_run_bd
            WS._native_bead_id = original_bead_id
        return calls

    def test_an_unblock_of_an_unclaimed_row_leaves_the_bead_assigned(self):
        calls = self._write({"op": W.OP_UNBLOCK, "id": "W-1", "by": "alice",
                             "blocked_from": W.STATUS_ASSIGNED})
        updates = [a for a in calls if a and a[0] == "update"]
        status = [a[a.index("--status") + 1] for a in updates if "--status" in a]
        self.assertEqual(status, ["open"], "assigned is beads' open + assignee")

    def test_an_unblock_of_a_started_row_leaves_the_bead_in_progress(self):
        calls = self._write({"op": W.OP_UNBLOCK, "id": "W-1", "by": "alice",
                             "blocked_from": W.STATUS_IN_PROGRESS})
        updates = [a for a in calls if a and a[0] == "update"]
        status = [a[a.index("--status") + 1] for a in updates if "--status" in a]
        self.assertEqual(status, ["in_progress"])

    def test_an_unblock_with_no_recorded_standing_still_moves_forward(self):
        calls = self._write({"op": W.OP_UNBLOCK, "id": "W-1", "by": "alice"})
        updates = [a for a in calls if a and a[0] == "update"]
        status = [a[a.index("--status") + 1] for a in updates if "--status" in a]
        self.assertEqual(status, ["in_progress"])

    def test_the_block_comment_carries_the_standing_it_interrupted(self):
        # The comment is the only view a native read has, so a block that omits
        # the field leaves the bead with nothing to restore from.
        comment = WS._native_comment(
            {"op": W.OP_BLOCK, "id": "W-1", "by": "alice", "at": "t",
             "reason": "waiting", "blocked_from": W.STATUS_ASSIGNED}, "alice")
        self.assertIn("blocked_from=assigned", comment)

    def test_the_round_trip_through_the_comment_and_back_agrees(self):
        # block -> comment -> parse -> unblock event -> replay is the whole
        # native path for this transition. It must end where the cache began.
        items = {}
        W._apply(items, {"op": W.OP_CREATE, "id": "W-1", "title": "t",
                         "owner": "alice", "by": "human", "at": "2026-12-08T00:00:00Z"})
        self.assertEqual(items["W-1"].status, W.STATUS_ASSIGNED)
        parsed = WS.parse_native_comments([{
            "created_at": "2026-12-08T00:01:00Z",
            "text": WS._native_comment(
                {"op": W.OP_BLOCK, "id": "W-1", "by": "alice",
                 "at": "2026-12-08T00:01:00Z", "reason": "waiting",
                 "blocked_from": W.STATUS_ASSIGNED}, "alice"),
        }])
        self.assertEqual(parsed["blocked_from"], W.STATUS_ASSIGNED)
        W._apply(items, {"op": W.OP_BLOCK, "id": "W-1", "by": "alice",
                         "at": "2026-12-08T00:01:00Z", "reason": "waiting",
                         "blocked_from": parsed["blocked_from"]})
        self.assertEqual(items["W-1"].status, W.STATUS_BLOCKED)
        W._apply(items, {"op": W.OP_UNBLOCK, "id": "W-1", "by": "alice",
                         "at": "2026-12-08T00:02:00Z",
                         "blocked_from": parsed["blocked_from"]})
        self.assertEqual(items["W-1"].status, W.STATUS_ASSIGNED)


class UpdateBriefRoundTripTests(unittest.TestCase):
    """`work update` must write a brief the reader can read back.

    Live defect (2026-12-07, reproduced on W-51): the native mirror joined the
    event's brief into one lowercase line ("target: ...; acceptance: ...")
    while the reader matched capitalised, line-anchored keys. Every updated
    brief therefore read back empty - and the same write erased the previous
    brief from the bead. The writer now shares `_make_description` with the
    create path and the reader is `_brief_from_description`.
    """

    def test_a_brief_update_reads_back_and_keeps_untouched_fields(self) -> None:
        calls = []
        original_run_bd = WS._run_bd
        original_bead_id = WS._native_bead_id
        original_load = W.load

        def fake_bd(args, **kwargs):
            calls.append(list(args))
            return 0, "", ""

        WS._run_bd = fake_bd
        WS._native_bead_id = lambda _team, _wid: "bd-test"
        W.load = lambda _team: {
            "W-1": W.Item(id="W-1", title="t", requester="r", created_at="c",
                          brief={"target": "old target", "deliverable": "keep me"})
        }
        try:
            WS.native_write(team(), {"op": W.OP_UPDATE, "id": "W-1",
                                     "brief": {"target": "new target",
                                               "acceptance": "all green"}}, "alice")
        finally:
            WS._run_bd = original_run_bd
            WS._native_bead_id = original_bead_id
            W.load = original_load

        writes = [a for a in calls if a and a[0] == "update" and "--description" in a]
        self.assertEqual(len(writes), 1, "the update wrote no description")
        desc = writes[0][writes[0].index("--description") + 1]
        brief = WS._brief_from_description(desc)
        self.assertEqual(brief.get("target"), "new target")
        self.assertEqual(brief.get("acceptance"), "all green")
        self.assertEqual(brief.get("deliverable"), "keep me",
                         "an untouched brief field was erased by the update")
        self.assertIn("synapse-work-id: W-1", desc)

    def test_the_create_and_update_writers_agree(self) -> None:
        item = W.Item(id="W-2", title="t", requester="r", created_at="c",
                      brief={"target": "a: b", "constraints": "no change",
                             "acceptance": "c"})
        self.assertEqual(WS._brief_from_description(WS._make_description(item)), item.brief)

    def test_a_created_item_hands_its_brief_to_the_mirror(self) -> None:
        """The create path dropped the brief: `add_mirror` got an item with none.

        Live defect found by W-52's verifier (2026-12-08) and reproduced on five
        freshly registered rows: `work add` carried the brief in the event, the
        mirror built the bead from an item without it, and every created row
        read back `brief {}` because a native read loads the bead, not the event.
        """
        captured = []
        calls = []
        original_run_bd = WS._run_bd
        original_store = WS.BeadsWorkStore

        class FakeStore:
            def add_mirror(self, _team, item):
                captured.append(item)
                return "bd-test"

        def fake_bd(args, **kwargs):
            calls.append(list(args))
            return 0, "", ""

        WS._run_bd = fake_bd
        WS.BeadsWorkStore = FakeStore
        try:
            WS.native_write(team(), {"op": W.OP_CREATE, "id": "W-9", "title": "t",
                                     "brief": {"target": "a target",
                                               "acceptance": "green",
                                               "not_a_field": "dropped"}}, "alice")
        finally:
            WS._run_bd = original_run_bd
            WS.BeadsWorkStore = original_store

        self.assertEqual(len(captured), 1, "the create never reached the mirror")
        self.assertEqual(captured[0].brief, {"target": "a target", "acceptance": "green"})
        self.assertEqual(WS._brief_from_description(WS._make_description(captured[0])),
                         captured[0].brief,
                         "the created bead's description is not readable back")

    def test_a_cache_miss_merges_onto_the_beads_own_brief(self) -> None:
        calls = []
        original_run_bd = WS._run_bd
        original_bead_id = WS._native_bead_id
        original_load = W.load
        original_native_bead = WS._native_bead

        def fake_bd(args, **kwargs):
            calls.append(list(args))
            return 0, "", ""

        WS._run_bd = fake_bd
        WS._native_bead_id = lambda _team, _wid: "bd-test"
        WS._native_bead = lambda _team, _bead: {
            "description": "Target: bead target\nDeliverable: bead deliverable\nsynapse-work-id: W-3"
        }
        W.load = lambda _team: {}
        try:
            WS.native_write(team(), {"op": W.OP_UPDATE, "id": "W-3",
                                     "brief": {"acceptance": "green"}}, "alice")
        finally:
            WS._run_bd = original_run_bd
            WS._native_bead_id = original_bead_id
            WS._native_bead = original_native_bead
            W.load = original_load

        writes = [a for a in calls if a and a[0] == "update" and "--description" in a]
        self.assertEqual(len(writes), 1, "the update wrote no description")
        desc = writes[0][writes[0].index("--description") + 1]
        self.assertEqual(WS._brief_from_description(desc),
                         {"target": "bead target", "deliverable": "bead deliverable",
                          "acceptance": "green"})

    def test_an_unreadable_brief_is_not_overwritten(self) -> None:
        """No complete view of the brief means no write: erasure is not recoverable."""
        calls = []
        warnings = []
        original_run_bd = WS._run_bd
        original_bead_id = WS._native_bead_id
        original_load = W.load
        original_native_bead = WS._native_bead
        original_warn = WS._warn_native

        def fake_bd(args, **kwargs):
            calls.append(list(args))
            return 0, "", ""

        WS._run_bd = fake_bd
        WS._native_bead_id = lambda _team, _wid: "bd-test"
        WS._native_bead = lambda _team, _bead: {}
        WS._warn_native = lambda _team, message: warnings.append(message)
        W.load = lambda _team: {}
        try:
            WS.native_write(team(), {"op": W.OP_UPDATE, "id": "W-4",
                                     "brief": {"target": "new"}}, "alice")
        finally:
            WS._run_bd = original_run_bd
            WS._native_bead_id = original_bead_id
            WS._native_bead = original_native_bead
            WS._warn_native = original_warn
            W.load = original_load

        self.assertFalse([a for a in calls if a and a[0] == "update" and "--description" in a],
                         "an unreadable brief was overwritten with the event alone")
        self.assertTrue(any("not mirrored" in w for w in warnings), "the skip was silent")


class StoreFallbackTests(unittest.TestCase):
    """Incident 2026-12-02: a beads outage killed every item verb team-wide.

    ``get_store`` used to hand a beads-native team the cache-only store when bd
    did not answer; every item verb then died with
    ``AttributeError: 'JsonWorkStore' object has no attribute 'load_item_native'``
    (W-349 and all 15 open items on the git team). The native store must be
    kept, and no store may be missing the native read.
    """

    def setUp(self):
        self._orig_available = WS.BeadsWorkStore.available
        WS.BeadsWorkStore.available = lambda _self, _team=None: False

    def tearDown(self):
        WS.BeadsWorkStore.available = self._orig_available

    def test_a_native_team_keeps_its_beads_store_when_beads_is_down(self):
        store = WS.get_store(team())
        self.assertIsInstance(store, WS.BeadsWorkStore)
        self.assertEqual(store.load_item_native(team(), "W-349"), None)

    def test_a_non_native_team_still_falls_back_to_the_cache(self):
        store = WS.get_store(team(native=False))
        self.assertIsInstance(store, WS.JsonWorkStore)

    def test_the_cache_store_has_the_native_read(self):
        self.assertIsNone(WS.JsonWorkStore().load_item_native(team(), "W-349"))


class FormulaNativeTests(unittest.TestCase):
    """`work add --template` must create one authoritative bead per step.

    Before this, ``_add_from_formula`` called ``W.append`` (the derived cache)
    and ``WS.mirror_add``, which is a no-op under native mode. A formula then
    produced cache-only phantoms: no bead, invisible to ``work list``/``show``
    and to ``work verify`` (which iterates beads), and ``gate_add`` failed with
    "has no bead yet". bd is mocked; the formula and the team are real files.
    """

    def setUp(self):
        import json as _json
        import os
        from pathlib import Path
        from support import TempState
        from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli

        self._json = _json
        self._env_no_daemon = env_no_daemon
        self._json_out = json_out
        self._run_cli = run_cli
        self._live_api = live_api

        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        db = Path(self.ts.tmp) / "scratch-beads"
        doc = self.ts.write_team_json()
        doc["config"] = {
            "work_backend": WS.MODE_BEADS_TIER4_PARALLEL,
            "beads_native": True,
            "beads_db": os.fspath(db),
        }
        from herdr_team import store
        store.write_json(self.ts.team.team_json, doc)

        formulas = db / "formulas"
        formulas.mkdir(parents=True)
        (formulas / "demo.formula.toml").write_text(
            'name = "demo"\n'
            "[[steps]]\n"
            'name = "first"\n'
            'title = "First {target}"\n'
            'assignee = "alpha-worker"\n'
            "[[steps]]\n"
            'name = "second"\n'
            'title = "Second"\n'
            'deps = ["first"]\n'
            'gate = "approval:reviewer signs off"\n',
            encoding="utf-8",
        )

        self.beads = []
        self.dep_adds = []
        self.gate_creates = []
        self._orig_run_bd = WS._run_bd
        WS._run_bd = self._fake_bd
        self.addCleanup(setattr, WS, "_run_bd", self._orig_run_bd)

    def _fake_bd(self, args, timeout=15, db_path=None):
        """A minimal bd: create/list/show/dep/gate, enough for the native seam."""
        if args and args[0] == "create":
            bead = {"id": "bd-{}".format(len(self.beads) + 1),
                    "title": args[1],
                    "labels": [args[i + 1] for i, a in enumerate(args) if a == "--label"],
                    "status": "open", "assignee": None, "dependencies": []}
            self.beads.append(bead)
            return 0, "Created issue: {}\n".format(bead["id"]), ""
        if args and args[0] == "list":
            label = args[args.index("--label") + 1] if "--label" in args else ""
            rows = [b for b in self.beads if label and label in b["labels"]]
            return 0, self._json.dumps(rows), ""
        if args and args[0] == "show":
            row = next((b for b in self.beads if b["id"] == args[1]), None)
            return (0, self._json.dumps(row), "") if row else (1, "", "not found")
        if args and args[0] == "dep":
            self.dep_adds.append((args[2], args[3]))
            return 0, "", ""
        if args and args[0] == "gate":
            self.gate_creates.append(list(args))
            return 0, "", ""
        return 0, "", ""

    def cli(self, *argv):
        return self._run_cli(["--json"] + list(argv),
                             self._env_no_daemon(self.ts, HERDR_PANE_ID="w2:p2"),
                             self._live_api())

    def test_each_formula_step_gets_its_own_bead_and_ordered_deps(self):
        code, payload, err = self._json_out(self.cli(
            "work", "add", "--template", "demo", "--var", "target=thing"))
        self.assertEqual(code, 0, err)

        self.assertEqual(len(payload["work"]), 2)
        # Two authoritative beads, labelled with their W-ID, in step order.
        self.assertEqual([b["title"] for b in self.beads], ["First thing", "Second"])
        self.assertEqual([b["labels"][1] for b in self.beads],
                         ["synapse-work-id:W-1", "synapse-work-id:W-2"])
        # The step chain lives in bd's graph, not only in the cache.
        self.assertEqual(self.dep_adds, [("bd-2", "bd-1")])
        # The gate now resolves against a real bead (previously "has no bead yet").
        self.assertEqual([g[:4] for g in self.gate_creates],
                         [["gate", "create", "--blocks", "bd-2"]])

    def test_native_add_with_deps_wires_the_bead_graph(self):
        """The same defect existed on a plain `work add --deps`."""
        self.assertEqual(self._json_out(self.cli("work", "add", "Parent"))[0], 0)
        code, payload, err = self._json_out(self.cli(
            "work", "add", "Child", "--deps", "W-1"))
        self.assertEqual(code, 0, err)

        self.assertEqual([b["title"] for b in self.beads], ["Parent", "Child"])
        self.assertEqual(self.dep_adds, [("bd-2", "bd-1")])


class BatchReadTests(unittest.TestCase):
    """`work next` / `work sync` must not pay one bd call per item.

    Measured on the live git team (117 beads): ``load_for_display`` took ~72s
    and ``sync_pull`` ~150s because every active item ran its own
    ``bd list``/``bd state``/``bd comments`` and every synced item its own
    ``bd show``. The batch paths reconstruct from one
    ``bd list --include-comments`` and compare from one ``bd list``.
    """

    def setUp(self):
        import json as _json
        self._json = _json
        self._orig_run_bd = WS._run_bd
        self._orig_available = WS.BeadsWorkStore.available
        self.calls = []
        WS.BeadsWorkStore.available = lambda _self, _team=None: True
        WS._NUDGE_OVERLAY_CACHE.clear()

    def tearDown(self):
        WS._run_bd = self._orig_run_bd
        WS.BeadsWorkStore.available = self._orig_available
        WS._NUDGE_OVERLAY_CACHE.clear()
        # The positive availability cache is process-wide state.
        WS._TEAM_AVAILABLE_CACHE.clear()

    def _bd(self, rows, extra=None):
        def fake(args, **kwargs):
            self.calls.append(list(args))
            if args[0] == "list":
                return 0, self._json.dumps(rows), ""
            if extra is not None:
                return extra(args)
            return 1, "", "unexpected bd call"
        WS._run_bd = fake

    def _bead(self, wid, bead_id="bd-1", status="in_progress", labels=None,
              comments=None, deps=None, assignee="git-head", title="T"):
        row = {
            "id": bead_id,
            "title": title,
            "description": "synapse-work-id: {}".format(wid),
            "status": status,
            "assignee": assignee,
            "created_by": "Test",
            "created_at": "2026-12-05T04:00:00Z",
            "updated_at": "2026-12-05T05:00:00Z",
            "labels": list(labels if labels is not None else
                           ["team:git", "synapse-work-id:{}".format(wid)]),
            "dependencies": list(deps or []),
        }
        if comments is not None:
            row["comments"] = list(comments)
            row["comment_count"] = len(comments)
        return row

    def test_snapshot_reconstruction_needs_no_bd_call(self):
        def boom(*_a, **_k):
            raise AssertionError("snapshot reconstruction issued a bd call")
        WS._run_bd = boom
        bead = self._bead("W-1", labels=[
            "team:git", "synapse-work-id:W-1", "synapse_review:none",
            "synapse-review-by:git-plan",
        ], comments=[
            {"author": "Git-Head", "created_at": "2026-12-05T06:20:27Z",
             "text": "CLAIM: owner=git-head n=1 gen=98 at=2026-12-05T06:20:27.593Z"},
            {"author": "Git-Head", "created_at": "2026-12-05T06:30:00Z",
             "text": "ATTEMPT #1: owner=git-head gen=98 claimed=2026-12-05T06:20:27Z "
                     "settled=2026-12-05T06:30:00Z outcome=succeeded summary=done "
                     "deliverables=d1 evidence=e1 submissions=1 closed=true"},
        ])
        item = WS.bead_to_item(team(), bead, {"bd-1": "W-1"}, snapshot=True,
                               wid_counts={"W-1": 1})
        self.assertIsNotNone(item)
        self.assertEqual(item.id, "W-1")
        self.assertEqual(item.bead_id, "bd-1")
        self.assertEqual(item.status, W.STATUS_IN_PROGRESS)
        self.assertEqual(item.review_by, ["git-plan"])
        self.assertEqual([(a.n, a.owner, a.outcome) for a in item.attempts],
                         [(1, "git-head", "succeeded")])

    def test_a_ref_comment_reconstructs_the_reference(self):
        """W-144: refs ride the bead as REF comments on a native read."""
        WS._run_bd = lambda *_a, **_k: (1, "", "no bd calls expected")
        bead = self._bead("W-1", labels=["synapse-work-id:W-1"], comments=[
            {"author": "alice", "created_at": "2026-12-13T00:00:00Z",
             "text": "REF: action=add team=beta id=W-2 role=blocks by=alice at=2026-12-13T00:00:00Z"}])
        item = WS.bead_to_item(team(), bead, {"bd-1": "W-1"}, snapshot=True, wid_counts={"W-1": 1})
        self.assertIsNotNone(item)
        self.assertEqual([(r["team"], r["id"], r["role"]) for r in item.refs],
                         [("beta", "W-2", "blocks")])

    def test_the_item_type_labels_reconstruct_the_type_and_fill(self):
        """W-228 read side: task_type:/fill_role:/fill_team: come back on a native read."""
        WS._run_bd = lambda *_a, **_k: (1, "", "no bd calls expected")
        bead = self._bead("W-1", labels=["synapse-work-id:W-1", "task_type:docs",
                                         "fill_role:analysis", "fill_role:organizer",
                                         "fill_team:git"])
        item = WS.bead_to_item(team(), bead, {"bd-1": "W-1"}, snapshot=True, wid_counts={"W-1": 1})
        self.assertEqual(item.task_type, "docs")
        self.assertEqual(item.fill, {"by": "role", "roles": ["analysis", "organizer"], "team": "git"})
        plain = WS.bead_to_item(team(), self._bead("W-2", bead_id="bd-2", labels=["synapse-work-id:W-2"]),
                                {"bd-2": "W-2"}, snapshot=True, wid_counts={"W-2": 1})
        self.assertIsNone(plain.task_type)
        self.assertEqual(plain.fill, {})

    def test_snapshot_reads_the_review_state_from_the_label(self):
        """``bd state`` is a label query, so the snapshot label is authoritative."""
        WS._run_bd = lambda *_a, **_k: (1, "", "no bd calls expected")
        awaiting = WS.bead_to_item(
            team(), self._bead("W-1", labels=["synapse-work-id:W-1", "synapse_review:awaiting"]),
            {"bd-1": "W-1"}, snapshot=True, wid_counts={"W-1": 1})
        changes = WS.bead_to_item(
            team(), self._bead("W-2", bead_id="bd-2",
                               labels=["synapse-work-id:W-2", "synapse_review:changes"]),
            {"bd-2": "W-2"}, snapshot=True, wid_counts={"W-2": 1})
        self.assertEqual(awaiting.status, W.STATUS_IN_REVIEW)
        self.assertEqual(changes.status, W.STATUS_CHANGES)

    def test_load_for_nudges_is_one_bd_read(self):
        rows = [
            self._bead("W-1", "bd-1", comments=[
                {"author": "a", "created_at": "2026-12-05T06:00:00Z",
                 "text": "CLAIM: owner=git-head n=1 gen=1 at=2026-12-05T06:00:00Z"}]),
            self._bead("W-2", "bd-2", status="closed", assignee=None, comments=[]),
        ]
        self._bd(rows)
        items = WS.load_beads_for_nudges(team())
        self.assertEqual(len(self.calls), 1)
        self.assertIn("--include-comments", self.calls[0])
        self.assertEqual(len(items), 2)
        self.assertEqual(items["W-1"].status, W.STATUS_IN_PROGRESS)
        self.assertEqual([(a.n, a.owner) for a in items["W-1"].attempts], [(1, "git-head")])

    def test_a_failed_settle_is_not_hidden_by_the_closed_bead(self):
        """A failed attempt closes the bead; `work list` must still say failed.

        The fast projection maps every closed bead to ``done`` and the native
        overlay only replaced active rows, so a failed item disappeared from
        `work list` (and from the daemon's and supervisor's view) and its
        adjudication never ran. Found by the S2-7 rehearsal, 2026-12-05.
        """
        rows = [
            self._bead("W-1", "bd-1", status="closed", comments=[
                {"author": "git-head", "created_at": "2026-12-05T06:00:00Z",
                 "text": "CLAIM: owner=git-head n=1 gen=1 at=2026-12-05T06:00:00Z"},
                {"author": "git-head", "created_at": "2026-12-05T06:10:00Z",
                 "text": "ATTEMPT #1: owner=git-head gen=1 claimed=2026-12-05T06:00:00Z "
                         "settled=2026-12-05T06:10:00Z outcome=failed summary=x "
                         "deliverables=- evidence=- submissions=1 closed=true"},
            ]),
            self._bead("W-2", "bd-2", status="closed", comments=[
                {"author": "git-head", "created_at": "2026-12-05T06:20:00Z",
                 "text": "CLAIM: owner=git-head n=1 gen=1 at=2026-12-05T06:20:00Z"},
                {"author": "git-head", "created_at": "2026-12-05T06:30:00Z",
                 "text": "ATTEMPT #1: owner=git-head gen=1 claimed=2026-12-05T06:20:00Z "
                         "settled=2026-12-05T06:30:00Z outcome=partial summary=y "
                         "deliverables=- evidence=- submissions=1 closed=true"},
            ]),
        ]
        self._bd(rows)
        items = WS.load_beads_for_nudges(team())
        self.assertEqual(items["W-1"].status, W.STATUS_FAILED)
        self.assertEqual(items["W-2"].status, W.STATUS_PARTIAL)
        self.assertEqual([(a.n, a.outcome) for a in items["W-1"].attempts],
                         [(1, "failed")])

    def test_a_supervisor_note_does_not_move_the_work_clock(self):
        """Only lifecycle comments advance ``updated_at``.

        The supervisor records each presentation as a comment on the work bead.
        Counting those as movement pushed the row clock forward under the
        supervisor's own notes: the 7-minute claim deadline measured 417s at
        t=8 because three presentations had advanced it, so the deadline
        escalation never fired (S2-7 rehearsal, 2026-12-05).
        """
        bead = self._bead("W-1", labels=["team:git", "synapse-work-id:W-1"],
                          comments=[
            {"author": "git-head", "created_at": "2026-12-05T06:00:00Z",
             "text": "CLAIM: owner=git-head n=1 gen=1 at=2026-12-05T06:00:00Z"},
            {"author": "supervisor", "created_at": "2026-12-05T09:00:00Z",
             "text": "SUPERVISOR: present rung=1 kind=r step=claim attempt=0"},
            {"author": "git-head", "created_at": "2026-12-05T09:30:00Z",
             "text": "just a free-form note, not a lifecycle event"},
        ])
        item = WS.bead_to_item(team(), bead, {"bd-1": "W-1"}, snapshot=True,
                               wid_counts={"W-1": 1})
        self.assertEqual(item.updated_at, "2026-12-05T06:00:00Z")
        self.assertEqual(item.status, W.STATUS_IN_PROGRESS)

    def test_sync_pull_compares_every_item_with_one_list(self):
        import types
        store = WS.BeadsWorkStore()
        store._json = types.SimpleNamespace(load=lambda _team: {
            "W-1": W.Item(id="W-1", title="a", requester="Test", created_at="x", status=W.STATUS_IN_PROGRESS, bead_id="bd-1"),
            "W-2": W.Item(id="W-2", title="b", requester="Test", created_at="x", status=W.STATUS_IN_PROGRESS, bead_id="bd-2"),
            "W-3": W.Item(id="W-3", title="c", requester="Test", created_at="x", status=W.STATUS_IN_PROGRESS, bead_id="bd-3"),
        })
        rows = [
            self._bead("W-1", "bd-1", status="in_progress"),
            self._bead("W-2", "bd-2", status="closed"),
            self._bead("W-3", "bd-3", status="blocked"),
        ]
        self._bd(rows)
        changed = store.sync_pull(team())
        self.assertEqual(sorted(changed), ["W-2", "W-3"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0], "list")

    def test_sync_pull_falls_back_for_a_bead_outside_the_team_label(self):
        import types
        store = WS.BeadsWorkStore()
        store._json = types.SimpleNamespace(load=lambda _team: {
            "W-1": W.Item(id="W-1", title="a", requester="Test", created_at="x", status=W.STATUS_IN_PROGRESS, bead_id="bd-9"),
        })

        def extra(args):
            if args[0] == "show":
                return 0, self._json.dumps([{"id": "bd-9", "status": "closed"}]), ""
            return 1, "", "unexpected"
        self._bd([], extra=extra)
        changed = store.sync_pull(team())
        self.assertEqual(changed, ["W-1"])
        self.assertEqual([c[0] for c in self.calls], ["list", "show"])

    def test_load_for_nudges_falls_back_when_include_comments_is_unknown(self):
        """An older bd must not lose the native overlay to a missing flag."""
        rows = [self._bead("W-1", "bd-1")]

        def fake(args, **kwargs):
            self.calls.append(list(args))
            if "--include-comments" in args:
                return 2, "", "Error: unknown flag: --include-comments"
            if args[0] == "list":
                return 0, self._json.dumps(rows), ""
            if args[0] == "state":
                return 0, "none", ""
            if args[0] == "comments":
                return 0, "[]", ""
            return 1, "", "unexpected"
        WS._run_bd = fake
        items = WS.load_beads_for_nudges(team())
        self.assertEqual(list(items), ["W-1"])
        self.assertTrue(any("--include-comments" in c for c in self.calls))
        # The fallback really reconstructed the item natively.
        self.assertTrue(any(c[0] == "state" for c in self.calls))
        self.assertTrue(any(c[0] == "comments" for c in self.calls))

    def test_bead_statuses_is_one_list_and_fails_closed(self):
        self._bd([self._bead("W-1", "bd-1", status="in_progress")])
        statuses = WS.BeadsWorkStore().bead_statuses(team())
        self.assertEqual(statuses, {"bd-1": "in_progress"})
        self.assertEqual(len(self.calls), 1)

        WS.BeadsWorkStore.available = lambda _self, _team=None: False
        self.assertIsNone(WS.BeadsWorkStore().bead_statuses(team()))


class StuckStateTests(unittest.TestCase):
    """The 2026-12-05 git deadlock: a refused transition still moved the bead.

    ``_native_append`` wrote the authoritative bead (status + lifecycle
    comment) and only then let ``W.append`` validate. A claim on approved W-418
    was refused by the state machine but had already reopened the bead to
    in_progress; W-425 collected three CLAIM comments for one attempt that
    never settled. Refusals must leave no trace.
    """

    def test_a_refused_claim_never_reaches_the_bead(self):
        from unittest import mock

        from herdr_team import cmd_work

        item = W.Item(id="W-1", title="t", requester="human", created_at="t",
                      status=W.STATUS_DONE, owner="alice")
        author = SimpleNamespace(name="alice")
        written = []
        store_stub = SimpleNamespace(load_item_native=lambda *a: None)
        with mock.patch.object(W, "load", return_value={"W-1": item}), \
             mock.patch.object(WS, "get_store", return_value=store_stub), \
             mock.patch.object(WS, "native_write", side_effect=lambda *a, **k: written.append(a)):
            with self.assertRaises(Exception) as ctx:
                cmd_work._native_append(
                    team(), author, {}, {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1})
        self.assertEqual(getattr(ctx.exception, "code", None), "work_not_claimable")
        self.assertEqual(written, [], "the bead was written before the refusal")

    def test_a_claim_on_a_bead_with_an_open_attempt_is_refused_even_when_the_cache_is_stale(self):
        """The cache can show no attempt; beads is the truth.

        This is the W-425 loop: the JSON cache said the item was unclaimed, so
        a claim validated and each one appended another CLAIM comment to the
        same attempt. The fresh bead read is what must gate the write.
        """
        from unittest import mock

        from herdr_team import cmd_work

        stale = W.Item(id="W-1", title="t", requester="human", created_at="t",
                       status=W.STATUS_ASSIGNED, owner="alice")
        open_attempt = W.Attempt(n=1, owner="alice", gen=1, claimed_at="t")
        fresh = W.Item(id="W-1", title="t", requester="human", created_at="t",
                       status=W.STATUS_IN_PROGRESS, owner="alice",
                       attempts=[open_attempt])
        written = []
        store_stub = SimpleNamespace(load_item_native=lambda *a: fresh)
        with mock.patch.object(W, "load", return_value={"W-1": stale}), \
             mock.patch.object(WS, "get_store", return_value=store_stub), \
             mock.patch.object(WS, "native_write", side_effect=lambda *a, **k: written.append(a)):
            with self.assertRaises(Exception) as ctx:
                cmd_work._native_append(
                    team(), SimpleNamespace(name="alice"), {},
                    {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1})
        self.assertEqual(getattr(ctx.exception, "code", None), "work_already_claimed")
        self.assertEqual(written, [], "a stale cache let the duplicate claim reach the bead")

    def test_a_stale_cache_is_rechecked_once_before_refusing(self):
        from unittest import mock

        from herdr_team import cmd_work

        attempt = W.Attempt(n=1, owner="alice", gen=1, claimed_at="t",
                            settled_at="t", outcome="succeeded")
        stale = W.Item(id="W-1", title="t", requester="human", created_at="t",
                       status=W.STATUS_IN_PROGRESS, owner="alice", attempts=[attempt])
        fresh = W.Item(id="W-1", title="t", requester="human", created_at="t",
                       status=W.STATUS_IN_REVIEW, owner="alice",
                       review_by=["git-plan"], attempts=[attempt, ])
        written = []
        store_stub = SimpleNamespace(load_item_native=lambda *a: fresh)
        with mock.patch.object(W, "load", return_value={"W-1": stale}), \
             mock.patch.object(WS, "get_store", return_value=store_stub), \
             mock.patch.object(WS, "native_write", side_effect=lambda *a, **k: written.append(a)), \
             mock.patch.object(W, "append", return_value=({"W-1": fresh}, {"W-1": fresh}, {})):
            cmd_work._native_append(
                team(), SimpleNamespace(name="git-plan"), {},
                {"op": W.OP_REVIEW, "id": "W-1", "by": "git-plan", "verdict": "approved"})
        self.assertEqual(len(written), 1, "the authoritative item was not consulted")

    def test_a_claim_on_a_closed_bead_is_refused_before_bd_update(self):
        from unittest import mock

        import json as _json

        calls = []

        def fake_bd(args, **kwargs):
            calls.append(args)
            if args and args[0] == "show":
                return 0, _json.dumps([{"id": "bd-1", "status": "closed"}]), ""
            return 0, "", ""

        with mock.patch.object(WS, "_native_bead_id", return_value="bd-1"), \
             mock.patch.object(WS, "_run_bd", side_effect=fake_bd):
            with self.assertRaises(Exception) as ctx:
                WS.native_write(team(), {"op": W.OP_CLAIM, "id": "W-1", "by": "alice", "gen": 1}, "alice")
        self.assertEqual(getattr(ctx.exception, "code", None), "work_not_claimable")
        self.assertNotIn("update", [c[0] for c in calls])
        self.assertNotIn("reopen", [c[0] for c in calls])

    def test_a_claim_after_approval_is_a_phantom(self):
        parsed = WS.parse_native_comments([
            {"created_at": "2026-12-05T09:55:16Z",
             "text": "CLAIM: owner=git-head n=1 gen=98 at=2026-12-05T09:55:13.281Z"},
            {"created_at": "2026-12-05T09:59:11Z",
             "text": "ATTEMPT #1: owner=git-head gen=98 claimed=2026-12-05T09:55:13.281Z "
                     "settled=2026-12-05T09:59:09.261Z outcome=succeeded summary=done"},
            {"created_at": "2026-12-05T10:06:03Z",
             "text": "REVIEW APPROVED: by=git-plan at=2026-12-05T10:06:01.202Z note=-"},
            {"created_at": "2026-12-05T10:34:54Z",
             "text": "CLAIM: owner=git-head n=1 gen=98 at=2026-12-05T10:34:52.035Z"},
            {"created_at": "2026-12-05T10:38:21Z",
             "text": "CLAIM: owner=git-head n=1 gen=98 at=2026-12-05T10:38:19.570Z"},
        ])
        self.assertEqual(parsed["status"], W.STATUS_DONE)
        self.assertEqual(len(parsed["attempts"]), 1)
        self.assertEqual(parsed["attempts"][0]["settled_at"], "2026-12-05T09:59:09.261Z")
        self.assertEqual([h["op"] for h in parsed["history"]].count("claim_ignored"), 2)

    def test_a_reclaim_before_settling_keeps_one_attempt(self):
        parsed = WS.parse_native_comments([
            {"created_at": "2026-12-05T10:16:52Z",
             "text": "CLAIM: owner=git-head n=1 gen=98 at=2026-12-05T10:16:50.682Z"},
            {"created_at": "2026-12-05T10:47:12Z",
             "text": "CLAIM: owner=git-head n=1 gen=98 at=2026-12-05T10:47:10.998Z"},
            {"created_at": "2026-12-05T12:14:29Z",
             "text": "CLAIM: owner=git-head n=1 gen=98 at=2026-12-05T12:14:27.689Z"},
        ])
        self.assertEqual(len(parsed["attempts"]), 1)
        self.assertEqual(parsed["attempts"][0]["claimed_at"], "2026-12-05T12:14:27.689Z")
        self.assertIsNone(parsed["attempts"][0]["settled_at"])
        self.assertEqual(parsed["status"], W.STATUS_IN_PROGRESS)

    def test_a_claim_after_changes_starts_a_new_attempt(self):
        """The W-425 loop after review: attempt 1 settled, changes, then re-claim.

        Every CLAIM comment used to be written with n=1, so the re-claim
        collapsed into the settled attempt 1 and the comment-derived status
        stayed changes_requested. The item never moved, the supervisor claimed
        it again on every pass, and each pass added another CLAIM comment.
        """
        parsed = WS.parse_native_comments([
            {"created_at": "2026-12-05T12:14:29Z",
             "text": "CLAIM: owner=git-head n=1 gen=98 at=2026-12-05T12:14:27.689Z"},
            {"created_at": "2026-12-05T16:52:30Z",
             "text": "ATTEMPT #1: owner=git-head gen=98 claimed=2026-12-05T12:14:27.689Z "
                     "settled=2026-12-05T16:52:27.299Z outcome=succeeded summary=done"},
            {"created_at": "2026-12-05T17:00:39Z",
             "text": "REVIEW CHANGES: by=git-plan at=2026-12-05T17:00:31.569Z note=rework"},
            {"created_at": "2026-12-05T17:07:16Z",
             "text": "CLAIM: owner=git-head n=2 gen=98 at=2026-12-05T17:07:11.167Z"},
        ])
        self.assertEqual([a["n"] for a in parsed["attempts"]], [1, 2])
        self.assertEqual(parsed["attempts"][1]["settled_at"], None)
        self.assertEqual(parsed["status"], W.STATUS_IN_PROGRESS,
                         "a re-claim after changes must move the item back to in_progress")

    def test_a_claim_event_carries_the_attempt_number_the_bead_will_record(self):
        """The comment is written before W.append replays the event.

        If the event has no ``n`` the comment defaults to 1 (the old bug), so
        the number has to be decided from the authoritative item in
        ``_native_append`` -- the same number ``W.append`` will store.
        """
        from unittest import mock

        from herdr_team import cmd_work

        settled = W.Attempt(n=1, owner="git-head", gen=98, claimed_at="t",
                            settled_at="t", outcome="succeeded")
        item = W.Item(id="W-1", title="t", requester="human", created_at="t",
                      status=W.STATUS_CHANGES, owner="git-head", attempts=[settled])
        seen = []

        def fake_append(_team, event, before=None):
            seen.append(event)
            return {"W-1": item}, {"W-1": item}, event

        with mock.patch.object(W, "load", return_value={"W-1": item}), \
             mock.patch.object(WS, "native_write", return_value="bd-1"), \
             mock.patch.object(W, "append", side_effect=fake_append):
            cmd_work._native_append(
                team(), SimpleNamespace(name="git-head"), {},
                {"op": W.OP_CLAIM, "id": "W-1", "by": "git-head", "gen": 98})
        self.assertEqual(seen[0].get("n"), 2,
                         "the claim event must carry the new attempt number")

    def test_a_comment_moves_the_activity_stamp(self):
        # `bd comments add` does not bump the bead's updated_at, so the daemon
        # called an actively claimed item "quiet for 6 h" and nudged it on a loop.
        bead = {
            "id": "bd-1", "status": "in_progress", "assignee": "git-head",
            "updated_at": "2026-12-05T10:16:52Z",
            "labels": ["synapse-work-id:W-425", "synapse-review-by:git-plan"],
            "comments": [
                {"created_at": "2026-12-05T12:14:29Z",
                 "text": "CLAIM: owner=git-head n=1 gen=98 at=2026-12-05T12:14:27.689Z"},
            ],
        }
        item = WS.bead_to_item(team(), bead, {"bd-1": "W-425"}, snapshot=True)
        self.assertEqual(item.updated_at, "2026-12-05T12:14:29Z")


class SyncPushTests(unittest.TestCase):
    """`work sync --push` must never mirror the same W-ID twice.

    2026-12-05: 51 JSON rows had lost ``bead_id``; 6 of the 7 non-final ones
    already had their bead. The old push path could only create, so in
    non-native mode it made a duplicate and in native mode it silently skipped.
    """

    def test_beads_by_work_id_reads_the_team_once(self):
        from unittest import mock

        calls = []

        def fake_bd(args, **kwargs):
            calls.append(args[0])
            return 0, json.dumps([
                {"id": "bd-1", "labels": ["team:git", "synapse-work-id:W-1"]},
                {"id": "bd-2", "labels": ["team:git", "synapse-work-id:W-2"]},
                {"id": "bd-2-dup", "labels": ["team:git", "synapse-work-id:W-2"]},
                {"id": "bd-3", "labels": ["team:git"]},
            ]), ""

        with mock.patch.object(WS.BeadsWorkStore, "available", return_value=True), \
             mock.patch.object(WS, "_run_bd", side_effect=fake_bd):
            mapping = WS.BeadsWorkStore().beads_by_work_id(team())
        self.assertEqual(mapping, {"W-1": "bd-1", "W-2": "bd-2"})
        self.assertEqual(calls, ["list"], "resolution must be one batch read, not per item")

    def test_add_mirror_returns_an_existing_bead_instead_of_creating_a_second(self):
        from unittest import mock

        created = []
        item = W.Item(id="W-1", title="t", requester="human", created_at="t")

        def fake_bd(args, **kwargs):
            created.append(list(args))
            return 0, "", ""

        with mock.patch.object(WS.BeadsWorkStore, "available", return_value=True), \
             mock.patch.object(WS.BeadsWorkStore, "_bead_id_for_work_id", return_value="bd-9"), \
             mock.patch.object(WS, "_run_bd", side_effect=fake_bd):
            got = WS.BeadsWorkStore().add_mirror(team(), item)
        self.assertEqual(got, "bd-9")
        self.assertEqual(created, [], "a second bead was created for an existing W-ID")


class _TeamPaths:
    """Minimal TeamPaths stand-in: root for work.jsonl, config for beads."""

    def __init__(self, root):
        self.root = root
        self.name = "synapse"
        self.team = "synapse"
        self.config = {"work_backend": WS.MODE_BEADS_TIER4_PARALLEL,
                       "beads_native": True, "beads_db": "C:/scratch/.beads"}

    def __fspath__(self):
        return str(self.root)


def _event(op, wid, at="2026-12-05T00:00:00Z", **fields):
    row = {"op": op, "id": wid, "at": at}
    row.update(fields)
    return json.dumps(row, sort_keys=True)


def _bead(bead_id, wid, status, title="T"):
    return {"id": bead_id, "title": title, "status": status,
            "labels": ["team:synapse", "synapse-work-id:" + wid],
            "assignee": "alice", "created_at": "2026-12-05T00:00:00Z",
            "updated_at": "2026-12-05T01:00:00Z"}


class RebuildCarryTests(unittest.TestCase):
    """A rebuild must not discard events written while it runs.

    2026-12-05: `rebuild_cache` read `bd list` once, then truncated and rewrote
    work.jsonl. W-427's `create` landed inside that window and vanished; the next
    run lost W-437..W-446 (ten items), which `work verify` then reported as
    `json_missing`. The rebuild must carry its own concurrent tail.
    """

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = WS.Path(self._tmp.name)
        self.team = _TeamPaths(self.root)
        self.path = self.root / "work.jsonl"
        self.path.write_text(_event("create", "W-1", title="One") + "\n", encoding="utf-8")
        self._orig_run_bd = WS._run_bd
        self._orig_available = WS.BeadsWorkStore.available
        WS.BeadsWorkStore.available = lambda _self, _team=None: True

    def tearDown(self):
        WS._run_bd = self._orig_run_bd
        WS.BeadsWorkStore.available = self._orig_available
        self._tmp.cleanup()

    def test_event_written_during_the_run_is_carried(self):
        path = self.path
        calls = []

        def fake(args, **kwargs):
            if args[0] == "list":
                calls.append(list(args))
                if len(calls) == 1:
                    # A peer writes while the rebuild is between snapshot and swap.
                    with path.open("a", encoding="utf-8") as fh:
                        fh.write(_event("create", "W-2", title="Two") + "\n")
                        # ... including a create for a row the snapshot already lists:
                        # replaying it would double-create the item.
                        fh.write(_event("create", "W-1", title="One") + "\n")
                return 0, json.dumps([_bead("bd-1", "W-1", "open", "One")]), ""
            return 1, "", "unexpected"

        WS._run_bd = fake
        result = WS.rebuild_cache(self.team)

        self.assertEqual(result["carried"], 1, "the concurrent create was dropped")
        items = W.load(self.team)
        self.assertEqual(sorted(items), ["W-1", "W-2"])
        raw = self.path.read_text(encoding="utf-8").splitlines()
        creates = [line for line in raw
                   if json.loads(line).get("op") == "create"
                   and json.loads(line).get("id") == "W-1"]
        self.assertEqual(len(creates), 1, "the carried duplicate create was replayed")


class DuplicateWorkIdTests(unittest.TestCase):
    """A work id carried by many beads must be named as such.

    2026-12-05: 32 children of `W-428` inherited `synapse-work-id:W-428` from a
    bulk `bd create --parent` without `--no-inherit-labels`, so the register saw
    one row where the board had 32 tasks and `verify` reported it only as status
    and assignee mismatches against that one row.
    """

    def test_children_sharing_a_work_id_are_reported(self):
        from herdr_team import tier4

        beads = [
            {"id": "bd-1", "labels": ["team:git", "synapse-work-id:W-1"]},
            {"id": "bd-2", "labels": ["team:git", "synapse-work-id:W-2"]},
            {"id": "bd-3", "labels": ["team:git", "synapse-work-id:W-2"]},
            {"id": "bd-4", "labels": ["team:git"]},
        ]

        dupes = tier4._duplicate_work_ids(beads)

        self.assertEqual(dupes, [{"work_id": "W-2", "beads": ["bd-2", "bd-3"], "count": 2}])

    def test_no_duplicates_is_empty(self):
        from herdr_team import tier4

        beads = [{"id": "bd-1", "labels": ["synapse-work-id:W-1"]},
                 {"id": "bd-2", "labels": ["synapse-work-id:W-2"]}]
        self.assertEqual(tier4._duplicate_work_ids(beads), [])


class AdoptMissingTests(unittest.TestCase):
    """A bead created after the last rebuild must be adoptable by a pull.

    2026-12-05: a rebuild could not adopt a `create` written after its own
    snapshot (W-437..W-446), and `work sync --pull` only ever mapped items the
    cache already had, so the only reconciler was another rebuild.
    """

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = WS.Path(self._tmp.name)
        self.team = _TeamPaths(self.root)
        path = self.root / "work.jsonl"
        path.write_text(_event("create", "W-1", title="One", owner="alice") + "\n",
                        encoding="utf-8")
        self._orig_run_bd = WS._run_bd
        self._orig_available = WS.BeadsWorkStore.available
        WS.BeadsWorkStore.available = lambda _self, _team=None: True
        WS._run_bd = lambda args, **kwargs: (
            (0, json.dumps([_bead("bd-1", "W-1", "open", "One"),
                            _bead("bd-2", "W-2", "in_progress", "Two")]), "")
            if args[0] == "list" else (1, "", "unexpected"))

    def tearDown(self):
        WS._run_bd = self._orig_run_bd
        WS.BeadsWorkStore.available = self._orig_available
        self._tmp.cleanup()

    def test_pull_adopts_a_bead_the_cache_never_saw(self):
        store = WS.BeadsWorkStore()
        self.assertNotIn("W-2", W.load(self.team))

        store.sync_pull(self.team, adopt_missing=True)

        self.assertEqual(store.last_adopted, ["W-2"])
        self.assertIn("W-2", W.load(self.team))

    def test_a_plain_pull_still_only_reads(self):
        store = WS.BeadsWorkStore()
        store.sync_pull(self.team)
        self.assertEqual(store.last_adopted, [])
        self.assertNotIn("W-2", W.load(self.team))


class RepairTerminalTests(unittest.TestCase):
    """A row whose bead closed between rebuilds must be repairable in place.

    2026-12-05: `work sync --pull` refused (`work_not_active`) because the native
    path considered W-427 already done, printed `pulled 0`, and the cache kept a
    non-final row that only another rebuild could clear.
    """

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = WS.Path(self._tmp.name)
        self.team = _TeamPaths(self.root)
        path = self.root / "work.jsonl"
        path.write_text("\n".join([
            _event("create", "W-9", title="Nine", owner="alice"),
            _event("claim", "W-9", by="alice", gen=1),
        ]) + "\n", encoding="utf-8")
        self._orig_run_bd = WS._run_bd
        self._orig_available = WS.BeadsWorkStore.available
        WS.BeadsWorkStore.available = lambda _self, _team=None: True
        WS._run_bd = lambda args, **kwargs: (
            (0, json.dumps([_bead("bd-9", "W-9", "closed", "Nine")]), "")
            if args[0] == "list" else (1, "", "unexpected"))

    def tearDown(self):
        WS._run_bd = self._orig_run_bd
        WS.BeadsWorkStore.available = self._orig_available
        self._tmp.cleanup()

    def test_closed_bead_settles_the_stale_cache_row(self):
        store = WS.BeadsWorkStore()
        self.assertEqual(W.load(self.team)["W-9"].status, W.STATUS_IN_PROGRESS)

        repaired = store.repair_terminal(self.team)

        self.assertEqual(repaired, ["W-9"])
        self.assertEqual(W.load(self.team)["W-9"].status, W.STATUS_DONE)

    def test_a_final_row_is_not_repaired_twice(self):
        store = WS.BeadsWorkStore()
        store.repair_terminal(self.team)
        self.assertEqual(store.repair_terminal(self.team), [])


class AdoptBeadTests(unittest.TestCase):
    """A bead that inherited its epic's work id must be able to get its own.

    2026-12-05: 32 children of `W-428` carried `synapse-work-id:W-428` because a
    bulk `bd create --parent` ran without `--no-inherit-labels`. The detector
    names the defect; this verb repairs it without creating a second bead and
    without renumbering any id another bead already holds.
    """

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = WS.Path(self._tmp.name)
        self.team = _TeamPaths(self.root)
        self.path = self.root / "work.jsonl"
        self.path.write_text(_event("create", "W-428", title="Epic") + "\n", encoding="utf-8")
        self._orig_run_bd = WS._run_bd
        self._orig_available = WS.BeadsWorkStore.available
        WS.BeadsWorkStore.available = lambda _self, _team=None: True
        self.calls = []
        self.rows = [
            {"id": "bd-epic", "title": "Epic", "status": "open", "parent_id": None,
             "labels": ["team:synapse", "synapse-work-id:W-428"], "comments": []},
            {"id": "bd-child", "title": "Child", "status": "open", "parent_id": "bd-epic",
             "labels": ["team:synapse", "synapse-work-id:W-428",
                        "synapse-epic:W-428"], "comments": []},
        ]

        def fake(args, **kwargs):
            self.calls.append(list(args))
            if args[0] == "list":
                return 0, json.dumps(self.rows), ""
            if args[0] == "label" and args[1] == "remove":
                for row in self.rows:
                    if row["id"] in args[2:-1]:
                        row["labels"] = [l for l in row["labels"] if l != args[-1]]
                return 0, "", ""
            if args[0] == "label" and args[1] == "add":
                row = next(r for r in self.rows if r["id"] == args[2])
                row["labels"] += args[3].split(",")
                return 0, "", ""
            return 1, "", "unexpected {}".format(args)

        WS._run_bd = fake

    def tearDown(self):
        WS._run_bd = self._orig_run_bd
        WS.BeadsWorkStore.available = self._orig_available
        self._tmp.cleanup()

    def test_a_child_gets_the_next_id_and_is_adopted(self):
        result = WS.adopt_beads(self.team, ["bd-child"], epic="W-428")

        self.assertEqual(result["errors"], [])
        self.assertEqual(result["adopted"], [{"bead": "bd-child", "work_id": "W-429"}])
        self.assertIn("synapse-work-id:W-429",
                      next(r for r in self.rows if r["id"] == "bd-child")["labels"])
        item = W.load(self.team)["W-429"]
        self.assertEqual(item.epic, "W-428")
        self.assertEqual(item.bead_id, "bd-child")

    def test_the_epic_itself_is_left_alone(self):
        result = WS.adopt_beads(self.team, ["bd-child"], epic="W-428")
        self.assertEqual(result["adopted"][0]["work_id"], "W-429")
        epic = next(r for r in self.rows if r["id"] == "bd-epic")
        self.assertEqual(epic["labels"].count("synapse-work-id:W-428"), 1)
        self.assertIn("W-428", W.load(self.team))

    def test_a_bead_with_its_own_id_is_refused(self):
        self.rows[1]["labels"] = ["team:synapse", "synapse-work-id:W-5",
                                  "synapse-epic:W-428"]
        result = WS.adopt_beads(self.team, ["bd-child"], epic="W-428")
        self.assertEqual(result["adopted"], [])
        self.assertEqual(result["skipped"][0]["bead"], "bd-child")
        self.assertIn("already carries W-5", result["skipped"][0]["why"])

    def test_dry_run_assigns_without_writing(self):
        result = WS.adopt_beads(self.team, ["bd-child"], epic="W-428", dry_run=True)
        self.assertEqual(result["plan"][0]["work_id"], "W-429")
        self.assertEqual(result["adopted"], [])
        self.assertFalse([c for c in self.calls if c[:2] == ["label", "remove"]])
        self.assertFalse([c for c in self.calls if c[:2] == ["label", "add"]])
        self.assertNotIn("W-429", W.load(self.team))


class RepairDepsTests(unittest.TestCase):
    """A dependency added in beads after the create event must reach the cache.

    2026-12-05: the pull reconciled status and ownership only, so the blocking
    edges of W-437 and W-441..W-446 never reached the cache and `work verify`
    reported `deps_mismatch` that no verb could clear without a full rebuild.
    """

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = WS.Path(self._tmp.name)
        self.team = _TeamPaths(self.root)
        path = self.root / "work.jsonl"
        path.write_text("\n".join([
            _event("create", "W-1", title="One", deps=[]),
            _event("create", "W-2", title="Two", deps=[]),
            _event("claim", "W-2", by="alice", gen=1),
        ]) + "\n", encoding="utf-8")
        self._orig_run_bd = WS._run_bd
        self._orig_available = WS.BeadsWorkStore.available
        WS.BeadsWorkStore.available = lambda _self, _team=None: True

        def bead(bead_id, wid, extra=None):
            row = _bead(bead_id, wid, "open")
            if extra:
                row.update(extra)
            return row

        self.rows = [
            bead("bd-1", "W-1"),
            bead("bd-2", "W-2", {"status": "in_progress",
                                 "dependencies": [{"id": "bd-1", "type": "blocks"}]}),
        ]
        WS._run_bd = lambda args, **kwargs: (
            (0, json.dumps(self.rows), "") if args[0] == "list" else (1, "", "unexpected"))

    def tearDown(self):
        WS._run_bd = self._orig_run_bd
        WS.BeadsWorkStore.available = self._orig_available
        self._tmp.cleanup()

    def test_the_bead_edge_reaches_the_live_row(self):
        store = WS.BeadsWorkStore()
        self.assertEqual(W.load(self.team)["W-2"].deps, [])

        repaired = store.repair_deps(self.team)

        self.assertEqual(repaired, ["W-2"])
        self.assertEqual(W.load(self.team)["W-2"].deps, ["W-1"])

    def test_an_aligned_row_is_not_rewritten(self):
        store = WS.BeadsWorkStore()
        store.repair_deps(self.team)
        self.assertEqual(store.repair_deps(self.team), [])

    def test_parent_child_edges_are_not_dependencies(self):
        self.rows[1]["dependencies"] = [{"id": "bd-1", "type": "parent-child"}]
        self.assertEqual(WS.BeadsWorkStore().repair_deps(self.team), [])


class RepairReviewByTests(unittest.TestCase):
    """A bead's `synapse-review-by:` label must reach the cache, even when the
    row is already settled.

    2026-12-05: W-439 settled in the cache but its bead names `git-plan` as
    reviewer, so verify reported `cache_fresh:false` with `stale_items:["W-439"]`
    forever -- no verb updates a final row.
    """

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = WS.Path(self._tmp.name)
        self.team = _TeamPaths(self.root)
        path = self.root / "work.jsonl"
        path.write_text("\n".join([
            _event("create", "W-3", title="Three", review_by=[]),
            _event("claim", "W-3", by="alice", gen=1),
            _event("settle", "W-3", by="alice", gen=1, outcome="succeeded",
                   summary="done"),
        ]) + "\n", encoding="utf-8")
        self._orig_run_bd = WS._run_bd
        self._orig_available = WS.BeadsWorkStore.available
        WS.BeadsWorkStore.available = lambda _self, _team=None: True
        row = _bead("bd-3", "W-3", "closed")
        row["labels"] = row["labels"] + ["synapse-review-by:git-plan"]
        self.row = row
        WS._run_bd = lambda args, **kwargs: (
            (0, json.dumps([self.row]), "") if args[0] == "list" else (1, "", "unexpected"))

    def tearDown(self):
        WS._run_bd = self._orig_run_bd
        WS.BeadsWorkStore.available = self._orig_available
        self._tmp.cleanup()

    def test_the_label_reaches_a_settled_row(self):
        store = WS.BeadsWorkStore()
        item = W.load(self.team)["W-3"]
        self.assertEqual(item.status, W.STATUS_DONE)
        self.assertEqual(item.review_by, [])

        repaired = store.repair_review_by(self.team)

        self.assertEqual(repaired, ["W-3"])
        self.assertEqual(W.load(self.team)["W-3"].review_by, ["git-plan"])

    def test_an_aligned_row_is_not_rewritten(self):
        store = WS.BeadsWorkStore()
        store.repair_review_by(self.team)
        self.assertEqual(store.repair_review_by(self.team), [])

    def test_a_removed_label_clears_the_cache_reviewer(self):
        self.row["labels"] = [lab for lab in self.row["labels"]
                              if not lab.startswith("synapse-review-by:")]
        store = WS.BeadsWorkStore()
        store.repair_review_by(self.team)
        # Seed a reviewer that the bead no longer names.
        WS.append_review_by_repair(self.team, W.load(self.team)["W-3"],
                                   ["git-plan"], "bd-3")
        self.assertEqual(store.repair_review_by(self.team), ["W-3"])
        self.assertEqual(W.load(self.team)["W-3"].review_by, [])


class VerifyHistoryTests(unittest.TestCase):
    """Every verify run must leave a re-derivable record.

    2026-12-05: `work.verify.json` is overwritten each run, so the 108-divergence
    run quoted in the stall dossier could not be tied to any retained artifact.
    """

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = WS.Path(self._tmp.name)
        self.team = _TeamPaths(self.root)
        (self.root / "work.jsonl").write_text(
            _event("create", "W-1", title="One") + "\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_each_run_appends_one_history_line(self):
        store = WS.Tier4ParallelWorkStore()
        result = {"total": 1, "divergent": 0, "critical": 0, "warning": 0,
                  "divergences": [], "beads_native": True,
                  "cache_fresh": True, "stale_items": []}
        store._save_verify_state(self.team, result)
        result["divergent"] = 2
        store._save_verify_state(self.team, result)

        path = self.root / "work.verify.history.jsonl"
        rows = [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["divergent"], 0)
        self.assertEqual(rows[1]["divergent"], 2)
        self.assertEqual(rows[1]["cache_fresh"], True)


class NativeStatusFromTheBulkReadTests(unittest.TestCase):
    """`_bead_native_status` must resolve from the row it is given.

    Live cost, 2026-12-09: each call paid `bd state` + `bd comments` (~2 x 1s),
    and verify made 30 of them for the synapse team, so every five-minute verify
    blocked the daemon's tick for 40-55s. Both facts are already on the row: the
    state dimension is the `synapse_review:<value>` label (`bd state` extracts
    exactly that), and `--include-comments` streams the comment bodies on the
    same `bd list` process. These pin the fast path and keep the CLI fallbacks
    for a caller holding a bare row.
    """

    def setUp(self):
        self._orig_run_bd = WS._run_bd
        self.addCleanup(setattr, WS, "_run_bd", self._orig_run_bd)
        self.calls = []

    def _spy(self, rows=()):
        def fake(args, **_kw):
            self.calls.append(list(args))
            return 0, json.dumps(list(rows)), ""
        WS._run_bd = fake

    def test_the_state_label_is_the_status_and_costs_no_subprocess(self):
        self._spy()
        bead = {"id": "bd-1", "status": "closed",
                "labels": ["team:synapse", "synapse-work-id:W-1",
                           "synapse_review:awaiting"]}
        self.assertEqual(WS._bead_native_status(team(), bead), W.STATUS_IN_REVIEW)
        self.assertEqual(self.calls, [], "a labelled row must not call bd")
        bead["labels"][-1] = "synapse_review:changes"
        self.assertEqual(WS._bead_native_status(team(), bead), W.STATUS_CHANGES)
        self.assertEqual(self.calls, [])

    def test_inline_comments_are_parsed_without_a_bd_call(self):
        self._spy()
        bead = {"id": "bd-1", "status": "in_progress",
                "labels": ["team:synapse", "synapse-work-id:W-1", "synapse_review:none"],
                "comments": [{"author": "Bob", "created_at": "2026-12-09T00:00:00Z",
                              "text": "REVIEW REQUESTED: by=bob at=2026-12-09T00:00:00Z"}]}
        self.assertEqual(WS._bead_native_status(team(), bead, inline_comments=True),
                         W.STATUS_IN_REVIEW)
        self.assertEqual(self.calls, [], "inline comments must not call bd")

    def test_a_bare_row_still_falls_back_to_the_cli(self):
        def fake(args, **_kw):
            self.calls.append(list(args))
            if args[0] == "state":
                return 0, "changes", ""
            return 1, "", "unexpected"
        WS._run_bd = fake
        bare = {"id": "bd-1", "status": "in_progress"}
        self.assertEqual(WS._bead_native_status(team(), bare), W.STATUS_CHANGES)
        self.assertEqual([c[0] for c in self.calls], ["state"])

    def test_verify_reads_comments_on_the_one_bulk_list_and_never_per_bead(self):
        """The whole property, through verify: one `bd list`, no `bd state`/`bd comments`."""
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = WS.Path(tmp.name)
        tpaths = _TeamPaths(root)
        (root / "work.jsonl").write_text(
            _event("create", "W-1", title="One") +
            _event("create", "W-2", title="Two") + "\n", encoding="utf-8")
        # W-1: cache says in_review, bead is closed + awaiting -> agrees, no
        # divergence and no stale (a review-request comment supplies the state).
        rows = [
            {"id": "bd-1", "title": "One", "status": "in_progress", "assignee": "alice",
             "labels": ["team:synapse", "synapse-work-id:W-1", "synapse_review:none"],
             "comments": [{"author": "Bob", "created_at": "2026-12-09T00:00:00Z",
                           "text": "REVIEW REQUESTED: by=bob at=2026-12-09T00:00:00Z"}]},
            {"id": "bd-2", "title": "Two", "status": "open", "assignee": "alice",
             "labels": ["team:synapse", "synapse-work-id:W-2", "synapse_review:none"]},
        ]
        orig_available = WS.BeadsWorkStore.available
        self.addCleanup(setattr, WS.BeadsWorkStore, "available", orig_available)
        WS.BeadsWorkStore.available = lambda _self, _team=None: True

        def fake(args, **_kw):
            self.calls.append(list(args))
            verb = args[0]
            if verb == "list" and "--label" in args:
                return 0, json.dumps(rows), ""
            if verb == "list" and "--label-pattern" in args:
                return 0, "[]", ""
            if verb == "gate":
                return 0, '{"gates": []}', ""
            if verb == "merge-slot":
                return 0, "{}", ""
            return 1, "", "unexpected verb {}".format(verb)
        WS._run_bd = fake

        store = WS.Tier4ParallelWorkStore()
        store.verify(tpaths)

        verbs = [c[0] for c in self.calls]
        self.assertNotIn("state", verbs, "verify must not read state per bead")
        self.assertNotIn("comments", verbs, "verify must not read comments per bead")
        bulk = [c for c in self.calls if c[0] == "list" and "--label" in c]
        self.assertEqual(len(bulk), 1,
                         "verify must do exactly one team-labelled bulk list for its rows")
        # And the bulk read must have asked for the comment bodies it relies on:
        self.assertIn("--include-comments", bulk[0])


class ClearResolvedFaultTests(unittest.TestCase):
    """A write fault must not outlive the condition that produced it.

    2026-12-05: `no bead for W-441 (op=settle)` was recorded before the legacy
    row-resolution fix and still made verify report `cache_fresh:false` at
    21:01, although W-441's bead existed. Only a full rebuild cleared faults.
    """

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = WS.Path(self._tmp.name)
        self.team = _TeamPaths(self.root)
        (self.root / "work.jsonl").write_text("\n".join([
            _event("create", "W-9", title="Nine", owner="alice"),
            _event("claim", "W-9", by="alice", gen=1),
        ]) + "\n", encoding="utf-8")
        (self.root / "work.native-fault.json").write_text(
            "no bead for W-9 (op=settle)", encoding="utf-8")
        self._orig_run_bd = WS._run_bd
        self._orig_available = WS.BeadsWorkStore.available
        WS.BeadsWorkStore.available = lambda _self, _team=None: True
        self.rows = []
        WS._run_bd = lambda args, **kwargs: (0, json.dumps(self.rows), "")

    def tearDown(self):
        WS._run_bd = self._orig_run_bd
        WS.BeadsWorkStore.available = self._orig_available
        self._tmp.cleanup()

    def test_the_fault_is_cleared_once_the_row_resolves(self):
        self.rows = [_bead("bd-9", "W-9", "in_progress")]
        store = WS.BeadsWorkStore()
        self.assertEqual(store.clear_resolved_fault(self.team),
                         "no bead for W-9 (op=settle)")
        self.assertFalse((self.root / "work.native-fault.json").exists())

    def test_the_fault_stays_while_the_row_does_not_resolve(self):
        store = WS.BeadsWorkStore()
        self.assertIsNone(store.clear_resolved_fault(self.team))
        self.assertTrue((self.root / "work.native-fault.json").exists())

    def test_a_fault_that_names_no_row_is_left_alone(self):
        (self.root / "work.native-fault.json").write_text(
            "cache write refused", encoding="utf-8")
        self.rows = [_bead("bd-9", "W-9", "in_progress")]
        self.assertIsNone(WS.BeadsWorkStore().clear_resolved_fault(self.team))
        self.assertTrue((self.root / "work.native-fault.json").exists())


class AdoptClaimRepairTests(unittest.TestCase):
    """A pull must adopt the claim the bead already holds, not take it itself.

    2026-12-05: `sync --pull` mapped `bead in_progress` to a claim attributed to
    the puller, so a row another seat claimed between rebuilds either got
    `work_taken` or let the puller take the bead (W-433). The bead names its
    owner; the repair is a cache claim under that owner.
    """

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.root = WS.Path(self._tmp.name)
        self.team = _TeamPaths(self.root)
        path = self.root / "work.jsonl"
        path.write_text(_event("create", "W-7", title="Seven", owner="alice") + "\n",
                        encoding="utf-8")
        self._orig_run_bd = WS._run_bd
        self.calls = []
        WS._run_bd = lambda args, **kwargs: (self.calls.append(list(args)), (0, "", ""))[1]

    def tearDown(self):
        WS._run_bd = self._orig_run_bd
        self._tmp.cleanup()

    def test_the_claim_is_recorded_under_the_beads_owner(self):
        item = W.load(self.team)["W-7"]

        self.assertTrue(WS.append_claim_repair(self.team, item, "alice", generation=2))

        after = W.load(self.team)["W-7"]
        self.assertEqual(after.status, W.STATUS_IN_PROGRESS)
        self.assertEqual(after.owner, "alice")
        self.assertEqual(after.attempts[-1].owner, "alice")
        self.assertEqual(after.attempts[-1].gen, 2)
        self.assertEqual(after.attempts[-1].n, 1)
        self.assertEqual(self.calls, [])

    def test_a_second_repair_starts_the_next_attempt(self):
        WS.append_claim_repair(self.team, W.load(self.team)["W-7"], "alice", generation=2)
        self.assertTrue(WS.append_claim_repair(
            self.team, W.load(self.team)["W-7"], "alice", generation=2))

        after = W.load(self.team)["W-7"]
        self.assertEqual([a.n for a in after.attempts], [1, 2])


class DisplayReadStrictnessTests(unittest.TestCase):
    """A display must never present the derived cache as the authority.

    2026-12-06 (SYNAPSE-STALL-20261206-06 residual A): ``load_for_display`` fell
    back to ``W.load(team)`` when the beads read failed, so ``work list``,
    ``who``, the session brief, the graph and mission lanes answered from a
    cache that could be days stale -- and looked current doing it. Beads-mode
    display reads now fail closed; a JSON-mode team's cache *is* its authority,
    so that path is deliberately unchanged.
    """

    def test_a_failed_beads_read_raises_instead_of_serving_the_cache(self):
        from unittest import mock

        store = WS.BeadsWorkStore(tier=4)
        with mock.patch.object(WS, "get_mode", return_value=WS.MODE_BEADS_TIER4), \
             mock.patch.object(WS, "get_store", return_value=store), \
             mock.patch.object(store, "available", return_value=True), \
             mock.patch.object(WS, "load_beads_for_nudges", return_value=None), \
             mock.patch.object(WS.JsonWorkStore, "load",
                               side_effect=AssertionError("served the cache")):
            with self.assertRaises(WS.DisplayReadUnavailable) as ctx:
                WS.load_for_display(team())
        self.assertIn("no items", ctx.exception.reason)

    def test_an_unavailable_store_raises_instead_of_serving_the_cache(self):
        from unittest import mock

        store = WS.BeadsWorkStore(tier=4)
        with mock.patch.object(WS, "get_mode", return_value=WS.MODE_BEADS_TIER4), \
             mock.patch.object(WS, "get_store", return_value=store), \
             mock.patch.object(store, "available", return_value=False), \
             mock.patch.object(WS.JsonWorkStore, "load",
                               side_effect=AssertionError("served the cache")):
            with self.assertRaises(WS.DisplayReadUnavailable) as ctx:
                WS.load_for_display(team())
        self.assertIn("unavailable", ctx.exception.reason)

    def test_a_raising_beads_read_is_wrapped_not_swallowed(self):
        from unittest import mock

        store = WS.BeadsWorkStore(tier=4)
        with mock.patch.object(WS, "get_mode", return_value=WS.MODE_BEADS_TIER4), \
             mock.patch.object(WS, "get_store", return_value=store), \
             mock.patch.object(store, "available", return_value=True), \
             mock.patch.object(WS, "load_beads_for_nudges",
                               side_effect=RuntimeError("bd timed out")), \
             mock.patch.object(WS.JsonWorkStore, "load",
                               side_effect=AssertionError("served the cache")):
            with self.assertRaises(WS.DisplayReadUnavailable) as ctx:
                WS.load_for_display(team())
        self.assertIn("bd timed out", ctx.exception.reason)

    def test_json_mode_still_reads_its_own_cache(self):
        from unittest import mock

        item = W.Item(id="W-1", title="cached", requester="human",
                      created_at="2026-12-05T00:00:00Z")
        with mock.patch.object(WS, "get_mode", return_value=WS.MODE_JSON), \
             mock.patch.object(WS.JsonWorkStore, "load",
                               return_value={"W-1": item}) as load:
            got = WS.load_for_display(team(mode=WS.MODE_JSON))
        self.assertEqual(list(got), ["W-1"])
        load.assert_called_once()


class ProposeBriefRoundTripTests(unittest.TestCase):
    """`work brief --propose` must write a lifecycle comment the reader can read back.

    Live defect (W-60, 2026-12-08): the native mirror wrote the UPDATE comment
    with the new brief fields but dropped `proposed_brief` and `rev`. A fresh
    process reading the bead saw rev=1 and no proposed_brief -- the staged
    proposal was invisible. The UPDATE comment now carries `proposed_brief`
    (JSON) and `rev` so the round trip works.
    """

    def test_propose_writes_update_comment_with_proposed_brief_and_rev(self):
        """The native write emits an UPDATE comment that includes proposed_brief and rev."""
        calls = []
        original_run_bd = WS._run_bd
        original_bead_id = WS._native_bead_id
        original_load = W.load
        original_native_bead = WS._native_bead

        def fake_bd(args, **kwargs):
            calls.append(list(args))
            return 0, "", ""

        WS._run_bd = fake_bd
        WS._native_bead_id = lambda _team, _wid: "bd-test"
        WS._native_bead = lambda _team, _bead: {
            "description": "synapse-work-id: W-1\nTarget: old target",
            "labels": ["synapse-work-id:W-1"],
            "status": "in_progress",
            "assignee": "alice",
        }
        W.load = lambda _team: {
            "W-1": W.Item(id="W-1", title="t", requester="r", created_at="c",
                          brief={"target": "old target"},
                          rev=1, owner="alice")
        }
        try:
            proposed = {"target": "new target", "acceptance": "all green"}
            WS.native_write(team(), {"op": W.OP_UPDATE, "id": "W-1",
                                     "proposed_brief": proposed, "rev": 2}, "alice")
        finally:
            WS._run_bd = original_run_bd
            WS._native_bead_id = original_bead_id
            WS._native_bead = original_native_bead
            W.load = original_load

        writes = [a for a in calls if a and a[0] == "comments" and "add" in a]
        self.assertEqual(len(writes), 1, "the update wrote no lifecycle comment")
        # bd comments add takes the comment text as the 4th positional argument (index 3)
        comment_text = writes[0][3]
        self.assertIn("UPDATE:", comment_text)
        self.assertIn("proposed_brief=", comment_text)
        self.assertIn("rev=2", comment_text)
        # Verify proposed_brief is valid JSON
        import re
        m = re.search(r'proposed_brief=(\{.*?\})', comment_text)
        self.assertIsNotNone(m, "proposed_brief JSON not found in comment")
        import json
        parsed_pb = json.loads(m.group(1))
        self.assertEqual(parsed_pb, proposed)

    def test_parse_native_comments_reads_proposed_brief_and_rev_from_update(self):
        """parse_native_comments extracts proposed_brief and rev from an UPDATE comment."""
        comment = {
            "created_at": "2026-12-08T10:00:00Z",
            "text": "UPDATE: fields=brief title=- by=alice at=2026-12-08T10:00:00Z proposed_brief={\"target\":\"new target\",\"acceptance\":\"all green\"} rev=2"
        }
        parsed = WS.parse_native_comments([comment])
        self.assertIsNotNone(parsed.get("proposed_brief"))
        self.assertEqual(parsed["proposed_brief"], {"target": "new target", "acceptance": "all green"})
        self.assertEqual(parsed.get("rev"), 2)

    def test_bead_to_item_reconstructs_proposed_brief_and_rev(self):
        """bead_to_item applies parsed proposed_brief and rev to the reconstructed item."""
        bead = {
            "id": "bd-1",
            "title": "Test Work",
            "description": "synapse-work-id: W-1\nTarget: old target",
            "status": "in_progress",
            "assignee": "alice",
            "created_at": "2026-12-08T09:00:00Z",
            "updated_at": "2026-12-08T10:00:00Z",
            "labels": ["team:synapse", "synapse-work-id:W-1"],
            "comments": [
                {"author": "alice", "created_at": "2026-12-08T10:00:00Z",
                 "text": "UPDATE: fields=brief title=- by=alice at=2026-12-08T10:00:00Z proposed_brief={\"target\":\"new target\",\"acceptance\":\"all green\"} rev=2"}
            ],
        }
        item = WS.bead_to_item(team(), bead, {"bd-1": "W-1"}, snapshot=True, wid_counts={"W-1": 1})
        self.assertIsNotNone(item)
        self.assertEqual(item.id, "W-1")
        self.assertEqual(item.rev, 2, "rev should be 2 from the UPDATE comment")
        self.assertIsNotNone(item.proposed_brief, "proposed_brief should be reconstructed from the UPDATE comment")
        self.assertEqual(item.proposed_brief.get("target"), "new target")
        self.assertEqual(item.proposed_brief.get("acceptance"), "all green")

    def test_propose_round_trip_fresh_process_shows_rev_plus_one(self):
        """End-to-end: propose then read back in a fresh process shows rev+1 and proposed_brief.

        This is the acceptance probe for W-60: work brief --propose on a native
        team then work show in a new process reports rev+1 and the proposed field,
        with the bead comment carrying it.
        """
        # Step 1: Write the proposed brief via native_write (simulates work brief --propose)
        calls = []
        original_run_bd = WS._run_bd
        original_bead_id = WS._native_bead_id
        original_load = W.load
        original_native_bead = WS._native_bead

        def fake_bd(args, **kwargs):
            calls.append(list(args))
            return 0, "", ""

        WS._run_bd = fake_bd
        WS._native_bead_id = lambda _team, _wid: "bd-1"
        WS._native_bead = lambda _team, _bead: {
            "description": "synapse-work-id: W-60\nTarget: original target",
            "labels": ["synapse-work-id:W-60"],
            "status": "in_progress",
            "assignee": "alice",
        }
        W.load = lambda _team: {
            "W-60": W.Item(id="W-60", title="Test", requester="r", created_at="c",
                          brief={"target": "original target"},
                          rev=1, owner="alice")
        }
        try:
            proposed = {"target": "proposed target", "deliverable": "proposed deliverable"}
            WS.native_write(team(), {"op": W.OP_UPDATE, "id": "W-60",
                                     "proposed_brief": proposed, "rev": 2}, "alice")
        finally:
            WS._run_bd = original_run_bd
            WS._native_bead_id = original_bead_id
            WS._native_bead = original_native_bead
            W.load = original_load

        # Step 2: Simulate a fresh process reading the bead (bead_to_item with snapshot)
        # First, get the comment that was written
        write_calls = [a for a in calls if a and a[0] == "comments" and "add" in a]
        self.assertEqual(len(write_calls), 1)
        # bd comments add takes the comment text as the 4th positional argument (index 3)
        comment_text = write_calls[0][3]

        # Now simulate the fresh process reading this bead
        bead = {
            "id": "bd-1",
            "title": "Test",
            "description": "synapse-work-id: W-60\nTarget: original target",
            "status": "in_progress",
            "assignee": "alice",
            "created_at": "2026-12-08T09:00:00Z",
            "updated_at": "2026-12-08T10:00:00Z",
            "labels": ["team:synapse", "synapse-work-id:W-60"],
            "comments": [
                {"author": "alice", "created_at": "2026-12-08T10:00:00Z",
                 "text": comment_text}
            ],
        }
        item = WS.bead_to_item(team(), bead, {"bd-1": "W-60"}, snapshot=True, wid_counts={"W-60": 1})
        self.assertIsNotNone(item)
        self.assertEqual(item.id, "W-60")
        self.assertEqual(item.rev, 2, "fresh process should see rev=2 (rev+1 from original rev=1)")
        self.assertIsNotNone(item.proposed_brief, "fresh process should reconstruct proposed_brief")
        self.assertEqual(item.proposed_brief.get("target"), "proposed target")
        self.assertEqual(item.proposed_brief.get("deliverable"), "proposed deliverable")


class BriefPanelRoundTripTests(unittest.TestCase):
    """`work add --brief-panel` must write lifecycle comments the reader can read back.

    Live defect (W-58 T6 / W-60, 2026-12-08): the native mirror did not serialize
    `brief_panel_members` or `brief_panel_dispositions` in UPDATE comments.
    A fresh process reading the bead saw empty brief_panel_members and no
    dispositions -- the brief panel state was invisible. The UPDATE comment now
    carries both fields (as compact JSON) so the round trip works.
    """

    def test_update_comment_carries_brief_panel_members_and_dispositions(self):
        """The native write emits an UPDATE comment with brief_panel_members and brief_panel_dispositions."""
        calls = []
        original_run_bd = WS._run_bd
        original_bead_id = WS._native_bead_id
        original_load = W.load
        original_native_bead = WS._native_bead

        def fake_bd(args, **kwargs):
            calls.append(list(args))
            return 0, "", ""

        WS._run_bd = fake_bd
        WS._native_bead_id = lambda _team, _wid: "bd-test"
        WS._native_bead = lambda _team, _bead: {
            "description": "synapse-work-id: W-1\nTarget: test target",
            "labels": ["synapse-work-id:W-1"],
            "status": "in_progress",
            "assignee": "alice",
        }
        W.load = lambda _team: {
            "W-1": W.Item(id="W-1", title="t", requester="r", created_at="c",
                          brief={"target": "test target"},
                          rev=1, owner="alice",
                          brief_panel_members=["alice", "bob"],
                          brief_panel_dispositions={})
        }
        try:
            WS.native_write(team(), {"op": W.OP_UPDATE, "id": "W-1",
                                     "brief_panel_members": ["alice", "bob"],
                                     "brief_panel_dispositions": {"alice": "approved", "bob": "changes"}}, "alice")
        finally:
            WS._run_bd = original_run_bd
            WS._native_bead_id = original_bead_id
            WS._native_bead = original_native_bead
            W.load = original_load

        writes = [a for a in calls if a and a[0] == "comments" and "add" in a]
        self.assertEqual(len(writes), 1, "the update wrote no lifecycle comment")
        comment_text = writes[0][3]
        self.assertIn("UPDATE:", comment_text)
        self.assertIn("brief_panel_members=", comment_text)
        self.assertIn("brief_panel_dispositions=", comment_text)
        # Verify brief_panel_members is valid JSON array
        import re, json
        m = re.search(r'brief_panel_members=(\[.*?\])', comment_text)
        self.assertIsNotNone(m, "brief_panel_members JSON not found in comment")
        parsed_bpm = json.loads(m.group(1))
        self.assertEqual(parsed_bpm, ["alice", "bob"])
        # Verify brief_panel_dispositions is valid JSON object
        m = re.search(r'brief_panel_dispositions=(\{.*?\})', comment_text)
        self.assertIsNotNone(m, "brief_panel_dispositions JSON not found in comment")
        parsed_bpd = json.loads(m.group(1))
        self.assertEqual(parsed_bpd, {"alice": "approved", "bob": "changes"})

    def test_parse_native_comments_reads_brief_panel_from_update(self):
        """parse_native_comments extracts brief_panel_members and brief_panel_dispositions from an UPDATE comment."""
        comment = {
            "created_at": "2026-12-08T10:00:00Z",
            "text": "UPDATE: fields=brief_panel_members title=- by=alice at=2026-12-08T10:00:00Z brief_panel_members=[\"alice\",\"bob\"] brief_panel_dispositions={\"alice\":\"approved\",\"bob\":\"changes\"}"
        }
        parsed = WS.parse_native_comments([comment])
        self.assertIsNotNone(parsed.get("brief_panel_members"))
        self.assertEqual(parsed["brief_panel_members"], ["alice", "bob"])
        self.assertIsNotNone(parsed.get("brief_panel_dispositions"))
        self.assertEqual(parsed["brief_panel_dispositions"], {"alice": "approved", "bob": "changes"})

    def test_bead_to_item_reconstructs_brief_panel(self):
        """bead_to_item applies parsed brief_panel_members and brief_panel_dispositions to the reconstructed item."""
        bead = {
            "id": "bd-1",
            "title": "Test Work",
            "description": "synapse-work-id: W-1\nTarget: test target",
            "status": "in_progress",
            "assignee": "alice",
            "created_at": "2026-12-08T09:00:00Z",
            "updated_at": "2026-12-08T10:00:00Z",
            "labels": ["team:synapse", "synapse-work-id:W-1"],
            "comments": [
                {"author": "alice", "created_at": "2026-12-08T10:00:00Z",
                 "text": "UPDATE: fields=brief_panel_members title=- by=alice at=2026-12-08T10:00:00Z brief_panel_members=[\"alice\",\"bob\"] brief_panel_dispositions={\"alice\":\"approved\",\"bob\":\"changes\"}"}
            ],
        }
        item = WS.bead_to_item(team(), bead, {"bd-1": "W-1"}, snapshot=True, wid_counts={"W-1": 1})
        self.assertIsNotNone(item)
        self.assertEqual(item.id, "W-1")
        self.assertIsNotNone(item.brief_panel_members, "brief_panel_members should be reconstructed from the UPDATE comment")
        self.assertEqual(item.brief_panel_members, ["alice", "bob"])
        self.assertIsNotNone(item.brief_panel_dispositions, "brief_panel_dispositions should be reconstructed from the UPDATE comment")
        self.assertEqual(item.brief_panel_dispositions, {"alice": "approved", "bob": "changes"})

    def test_brief_panel_round_trip_fresh_process(self):
        """End-to-end: brief panel then read back in a fresh process reconstructs panel state.

        This is the acceptance probe for W-58 T6: work add --brief-panel on a native
        team then work show in a new process reports the panel members and dispositions,
        with the bead comment carrying it.
        """
        # Step 1: Write the brief panel via native_write (simulates work add --brief-panel)
        calls = []
        original_run_bd = WS._run_bd
        original_bead_id = WS._native_bead_id
        original_load = W.load
        original_native_bead = WS._native_bead

        def fake_bd(args, **kwargs):
            calls.append(list(args))
            return 0, "", ""

        WS._run_bd = fake_bd
        WS._native_bead_id = lambda _team, _wid: "bd-1"
        WS._native_bead = lambda _team, _bead: {
            "description": "synapse-work-id: W-58\nTarget: original target",
            "labels": ["synapse-work-id:W-58"],
            "status": "in_progress",
            "assignee": "alice",
        }
        W.load = lambda _team: {
            "W-58": W.Item(id="W-58", title="Test", requester="r", created_at="c",
                          brief={"target": "original target"},
                          rev=1, owner="alice",
                          brief_panel_members=["alice", "bob"],
                          brief_panel_dispositions={})
        }
        try:
            WS.native_write(team(), {"op": W.OP_UPDATE, "id": "W-58",
                                     "brief_panel_members": ["alice", "bob"],
                                     "brief_panel_dispositions": {"alice": "approved", "bob": "changes"}}, "alice")
        finally:
            WS._run_bd = original_run_bd
            WS._native_bead_id = original_bead_id
            WS._native_bead = original_native_bead
            W.load = original_load

        # Step 2: Simulate a fresh process reading the bead (bead_to_item with snapshot)
        write_calls = [a for a in calls if a and a[0] == "comments" and "add" in a]
        self.assertEqual(len(write_calls), 1)
        comment_text = write_calls[0][3]

        # Now simulate the fresh process reading this bead
        bead = {
            "id": "bd-1",
            "title": "Test",
            "description": "synapse-work-id: W-58\nTarget: original target",
            "status": "in_progress",
            "assignee": "alice",
            "created_at": "2026-12-08T09:00:00Z",
            "updated_at": "2026-12-08T10:00:00Z",
            "labels": ["team:synapse", "synapse-work-id:W-58"],
            "comments": [
                {"author": "alice", "created_at": "2026-12-08T10:00:00Z",
                 "text": comment_text}
            ],
        }
        item = WS.bead_to_item(team(), bead, {"bd-1": "W-58"}, snapshot=True, wid_counts={"W-58": 1})
        self.assertIsNotNone(item)
        self.assertEqual(item.id, "W-58")
        self.assertIsNotNone(item.brief_panel_members, "fresh process should reconstruct brief_panel_members")
        self.assertEqual(item.brief_panel_members, ["alice", "bob"])
        self.assertIsNotNone(item.brief_panel_dispositions, "fresh process should reconstruct brief_panel_dispositions")
        self.assertEqual(item.brief_panel_dispositions, {"alice": "approved", "bob": "changes"})

    def test_brief_panel_negative_control_no_panel_fields_on_non_panel_item(self):
        """Negative control: an item without brief panel fields must not get them injected.

        If the UPDATE comment carries brief_panel_members but the item was never
        created with --brief-panel, the reader must not hallucinate a panel.
        This test fails if the parser injects fields that weren't in the comment.
        """
        # Comment WITHOUT brief_panel fields
        comment = {
            "created_at": "2026-12-08T10:00:00Z",
            "text": "UPDATE: fields=brief title=- by=alice at=2026-12-08T10:00:00Z proposed_brief={\"target\":\"new target\"} rev=2"
        }
        parsed = WS.parse_native_comments([comment])
        self.assertNotIn("brief_panel_members", parsed, "parser must not inject brief_panel_members when absent")
        self.assertNotIn("brief_panel_dispositions", parsed, "parser must not inject brief_panel_dispositions when absent")

        # Bead with comments that lack brief_panel fields
        bead = {
            "id": "bd-1",
            "title": "Test Work",
            "description": "synapse-work-id: W-1\nTarget: test target",
            "status": "in_progress",
            "assignee": "alice",
            "created_at": "2026-12-08T09:00:00Z",
            "updated_at": "2026-12-08T10:00:00Z",
            "labels": ["team:synapse", "synapse-work-id:W-1"],
            "comments": [
                {"author": "alice", "created_at": "2026-12-08T10:00:00Z",
                 "text": "UPDATE: fields=brief title=- by=alice at=2026-12-08T10:00:00Z proposed_brief={\"target\":\"new target\"} rev=2"}
            ],
        }
        item = WS.bead_to_item(team(), bead, {"bd-1": "W-1"}, snapshot=True, wid_counts={"W-1": 1})
        self.assertIsNotNone(item)
        self.assertFalse(hasattr(item, "brief_panel_members") and item.brief_panel_members,
                         "item must not have brief_panel_members when comment lacks them")
        self.assertFalse(hasattr(item, "brief_panel_dispositions") and item.brief_panel_dispositions,
                         "item must not have brief_panel_dispositions when comment lacks them")

    def test_brief_panel_cache_miss_reconstructs_from_bead_comments(self):
        """Negative control: cache-miss path MUST parse brief_panel from bead comments.

        This test exercises the OP_BRIEF_PANEL handler's cache-miss branch:
        when the item isn't in the cache, it reads the bead and calls
        `bd comments bead_id --json` to reconstruct panel state.

        If the parsing/reconstruction code is stripped, this test FAILS because
        the disposition update won't include the existing panel members/dispositions.
        """
        # Simulate a bead with existing brief panel state in its comments
        existing_comments = [
            {"author": "alice", "created_at": "2026-12-08T09:00:00Z",
             "text": "UPDATE: fields=brief_panel_members title=- by=alice at=2026-12-08T09:00:00Z brief_panel_members=[\"alice\",\"bob\"] brief_panel_dispositions={\"alice\":\"approved\",\"bob\":\"changes\"}"},
            {"author": "bob", "created_at": "2026-12-08T09:30:00Z",
             "text": "UPDATE: fields=brief_panel_dispositions title=- by=bob at=2026-12-08T09:30:00Z brief_panel_dispositions={\"alice\":\"approved\",\"bob\":\"approved\"}"},
        ]
        bead = {
            "id": "bd-1",
            "title": "Test Work",
            "description": "synapse-work-id: W-99\nTarget: test target",
            "status": "in_progress",
            "assignee": "alice",
            "created_at": "2026-12-08T08:00:00Z",
            "updated_at": "2026-12-08T09:30:00Z",
            "labels": ["team:synapse", "synapse-work-id:W-99"],
            "comments": existing_comments,
        }

        # Mock _run_bd to intercept the 'bd list' (bead_id lookup), 'bd comments' call and the UPDATE comment write
        calls = []
        original_run_bd = WS._run_bd
        original_native_bead = WS._native_bead
        original_load = W.load

        def fake_bd(args, **kwargs):
            calls.append(list(args))
            if args[0] == "list" and "--label" in args and "synapse-work-id:W-99" in " ".join(args):
                # _native_bead_id calls this to find the bead
                import json
                return 0, json.dumps([{"id": "bd-1"}]), ""
            elif args[0] == "comments" and args[1] == "bd-1" and args[2] == "--json":
                # Cache-miss path calls this to get comments
                import json
                return 0, json.dumps(existing_comments), ""
            elif args[0] == "comments" and "add" in args:
                # UPDATE comment write - verify it carries the full dispositions
                return 0, "", ""
            return 0, "", ""

        WS._run_bd = fake_bd
        WS._native_bead = lambda _team, _bid: bead
        W.load = lambda _team: {}  # Empty cache = cache miss

        try:
            # Call native_write with OP_BRIEF_PANEL for a new disposition from "charlie"
            result = WS.native_write(
                team(),
                {"op": W.OP_BRIEF_PANEL, "id": "W-99", "panel_member": "charlie", "disposition": "approved"},
                "charlie"
            )
        finally:
            WS._run_bd = original_run_bd
            WS._native_bead = original_native_bead
            W.load = original_load

        # Verify the cache-miss path was exercised
        list_calls = [c for c in calls if c and c[0] == "list" and "--label" in c and "synapse-work-id:W-99" in " ".join(c)]
        self.assertEqual(len(list_calls), 1, "must call 'bd list' to find bead_id")
        comments_calls = [c for c in calls if c and c[0] == "comments" and c[1] == "bd-1" and c[2] == "--json"]
        self.assertEqual(len(comments_calls), 1, "cache-miss must call 'bd comments bead_id --json'")

        # Verify an UPDATE comment was written with the merged dispositions
        update_calls = [c for c in calls if c and c[0] == "comments" and "add" in c]
        self.assertEqual(len(update_calls), 1, "must write UPDATE comment with merged dispositions")
        update_comment_text = update_calls[0][3]
        self.assertIn("brief_panel_members=", update_comment_text, "UPDATE must carry brief_panel_members")
        self.assertIn("brief_panel_dispositions=", update_comment_text, "UPDATE must carry brief_panel_dispositions")
        self.assertIn('"charlie":"approved"', update_comment_text, "UPDATE must include new disposition")

        # Verify the result is a valid bead_id
        self.assertIsNotNone(result)
        self.assertEqual(result, "bd-1")


class ResolveSyncConflictTests(unittest.TestCase):
    """W-82: work sync --resolve must use authoritative native state for both decision and validation.

    The resolve path previously read the cache (W.load) to decide the op, then
    re-read the bead via load_item_native for the attempt generation, and
    finally validated the planned op against the *cache* state via _native_append.
    When cache and bead disagreed on status, the op chosen for the bead's status
    was refused by the cache's validation.

    This test reproduces the W-74 live repro: cache shows assigned/in_progress,
    native shows in_review. The dry run must NOT plan a claim op; it must report
    the divergence with both statuses named.
    """

    def setUp(self):
        import tempfile
        import io
        from unittest import mock
        self._tmp = tempfile.TemporaryDirectory()
        self.root = WS.Path(self._tmp.name)
        self.team = _TeamPaths(self.root)
        path = self.root / "work.jsonl"
        path.write_text(_event("create", "W-99", title="Test", owner="alice") + "\n", encoding="utf-8")
        self._orig_run_bd = WS._run_bd
        self._orig_available = WS.BeadsWorkStore.available
        self._orig_load_item_native = WS.BeadsWorkStore.load_item_native
        self._orig_load = W.load
        self._orig_get_store = WS.get_store
        WS.BeadsWorkStore.available = lambda _self, _team=None: True
        self.captured_output = io.StringIO()

    def tearDown(self):
        WS._run_bd = self._orig_run_bd
        WS.BeadsWorkStore.available = self._orig_available
        WS.BeadsWorkStore.load_item_native = self._orig_load_item_native
        W.load = self._orig_load
        WS.get_store = self._orig_get_store
        self._tmp.cleanup()

    def _make_store_mock(self, cache_status, native_status):
        """Create a mock store with _resolve_bead_id returning our bead_id."""
        from unittest import mock
        # Need a real BeadsWorkStore instance for isinstance check, but with mocked methods
        store = WS.BeadsWorkStore()
        store._resolve_bead_id = lambda _team, _item: "bd-99"
        return store

    def _make_divergent_state(self, cache_status, native_status):
        """Set up cache and native with different statuses."""
        # Cache item (what W.load returns)
        cache_item = W.Item(
            id="W-99", title="Test", requester="human", created_at="t",
            status=cache_status, owner="alice" if cache_status in (W.STATUS_ASSIGNED, W.STATUS_IN_PROGRESS) else None,
            bead_id="bd-99"
        )
        if cache_status == W.STATUS_IN_PROGRESS:
            cache_item.attempts = [W.Attempt(n=1, owner="alice", gen=1, claimed_at="t")]

        # Native item (what load_item_native returns) - includes synapse_review dimension
        native_item = W.Item(
            id="W-99", title="Test", requester="human", created_at="t",
            status=native_status, owner="alice",
            bead_id="bd-99", review_by=["git-plan"]
        )
        if native_status == W.STATUS_IN_REVIEW:
            native_item.attempts = [W.Attempt(n=1, owner="alice", gen=1, claimed_at="t", settled_at="t", outcome="succeeded")]

        # Mock W.load to return cache state
        W.load = lambda _team: {"W-99": cache_item}

        # Mock load_item_native INSTANCE method to return native state
        # The function does: WS.BeadsWorkStore().load_item_native(team, wid)
        # So we need to mock the instance method
        def fake_load_item_native(_self, _team, _wid):
            return native_item
        WS.BeadsWorkStore.load_item_native = fake_load_item_native

        # Mock bd show to return raw bead status (no synapse_review dimension)
        def fake_bd(args, **kwargs):
            if args[0] == "show":
                import json
                # Map cache status to bead status: in_progress -> in_progress, done/cancelled -> closed, others -> open
                if cache_status == W.STATUS_IN_PROGRESS:
                    bead_status = "in_progress"
                elif cache_status in (W.STATUS_DONE, W.STATUS_CANCELLED):
                    bead_status = "closed"
                else:
                    bead_status = "open"
                return 0, json.dumps([{"id": "bd-99", "status": bead_status}]), ""
            return 1, "", "unexpected"
        WS._run_bd = fake_bd

    def _call_resolve(self, cache_status, native_status, dry_run=True, json_mode=False):
        """Call _resolve_sync_conflict and capture the emitted output."""
        from herdr_team import cmd_work as C
        import json
        from unittest import mock

        self._make_divergent_state(cache_status, native_status)

        author = SimpleNamespace(name="alice")
        doc = {"config": {"work": {"acceptance": "single"}}}
        layout = SimpleNamespace()

        args = SimpleNamespace(dry_run=dry_run, json=json_mode, stdout=self.captured_output)

        # Mock get_store to return our mock store
        store_mock = self._make_store_mock(cache_status, native_status)
        WS.get_store = lambda _team: store_mock

        C._resolve_sync_conflict(args, layout, self.team, "synapse", author, doc, store_mock, "W-99")

        # Parse the emitted output
        output = self.captured_output.getvalue().strip()
        self.captured_output.seek(0)
        self.captured_output.truncate(0)
        if json_mode and output:
            return json.loads(output)
        return output

    def test_resolve_dry_run_refuses_when_native_is_in_review(self):
        """Dry run must report divergence, not plan a claim op.

        Pre-fix code used raw bead_status (in_progress) for the decision,
        so it would plan OP_CLAIM. The fix uses native.status (in_review)
        and refuses upfront with both statuses named.
        """
        # Check JSON payload fields
        result_json = self._call_resolve(W.STATUS_IN_PROGRESS, W.STATUS_IN_REVIEW, json_mode=True)
        self.assertIsNotNone(result_json)
        self.assertFalse(result_json.get("success"))
        self.assertEqual(result_json.get("resolved"), "W-99")
        self.assertEqual(result_json.get("bead_status"), "in_progress")
        self.assertEqual(result_json.get("auth_status"), "in_review")

        # Check human message
        result_human = self._call_resolve(W.STATUS_IN_PROGRESS, W.STATUS_IN_REVIEW, json_mode=False)
        self.assertIn("in_review", result_human)
        self.assertIn("in_progress", result_human)
        self.assertIn("resolve path cannot act on in_review", result_human)

    def test_resolve_dry_run_refuses_when_native_is_changes_requested(self):
        """Dry run must report genuine divergence for changes_requested, not auto-resolve."""
        result_json = self._call_resolve(W.STATUS_IN_PROGRESS, W.STATUS_CHANGES, json_mode=True)
        self.assertIsNotNone(result_json)
        self.assertFalse(result_json.get("success"))
        self.assertEqual(result_json.get("resolved"), "W-99")
        self.assertEqual(result_json.get("bead_status"), "in_progress")
        self.assertEqual(result_json.get("auth_status"), "changes_requested")

        result_human = self._call_resolve(W.STATUS_IN_PROGRESS, W.STATUS_CHANGES, json_mode=False)
        self.assertIn("changes_requested", result_human)
        self.assertIn("in_progress", result_human)
        self.assertIn("genuine divergence", result_human)

    def test_resolve_already_aligned_when_native_done_bead_closed(self):
        """When native says DONE and bead is closed, already aligned."""
        result_json = self._call_resolve(W.STATUS_DONE, W.STATUS_DONE, json_mode=True)
        self.assertIsNotNone(result_json)
        self.assertTrue(result_json.get("success"))
        self.assertTrue(result_json.get("already_aligned"))
        self.assertEqual(result_json.get("resolved"), "W-99")

        result_human = self._call_resolve(W.STATUS_DONE, W.STATUS_DONE, json_mode=False)
        self.assertIn("already aligned", result_human)
        self.assertIn("herdr done", result_human)

    def test_resolve_already_aligned_when_native_cancelled_bead_closed(self):
        """When native says CANCELLED and bead is closed, already aligned."""
        result_json = self._call_resolve(W.STATUS_CANCELLED, W.STATUS_CANCELLED, json_mode=True)
        self.assertIsNotNone(result_json)
        self.assertTrue(result_json.get("success"))
        self.assertTrue(result_json.get("already_aligned"))
        self.assertEqual(result_json.get("resolved"), "W-99")

        result_human = self._call_resolve(W.STATUS_CANCELLED, W.STATUS_CANCELLED, json_mode=False)
        self.assertIn("already aligned", result_human)
        self.assertIn("herdr cancelled", result_human)

    def test_resolve_real_run_same_as_dry_run_for_in_review(self):
        """Real run (dry_run=False) must also refuse for in_review - no state change."""
        # This test verifies the fix: dry run and real run must agree
        result_dry = self._call_resolve(W.STATUS_IN_PROGRESS, W.STATUS_IN_REVIEW, dry_run=True, json_mode=True)
        result_real = self._call_resolve(W.STATUS_IN_PROGRESS, W.STATUS_IN_REVIEW, dry_run=False, json_mode=True)

        # Both must refuse identically
        self.assertEqual(result_dry.get("success"), False)
        self.assertEqual(result_real.get("success"), False)
        self.assertEqual(result_dry.get("bead_status"), result_real.get("bead_status"))
        self.assertEqual(result_dry.get("auth_status"), result_real.get("auth_status"))

        # Human messages must also match
        result_dry_h = self._call_resolve(W.STATUS_IN_PROGRESS, W.STATUS_IN_REVIEW, dry_run=True, json_mode=False)
        result_real_h = self._call_resolve(W.STATUS_IN_PROGRESS, W.STATUS_IN_REVIEW, dry_run=False, json_mode=False)
        self.assertEqual(result_dry_h, result_real_h)


if __name__ == "__main__":
    unittest.main()
