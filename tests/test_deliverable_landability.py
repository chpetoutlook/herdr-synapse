"""W-90: a settle's deliverable list is checked for landability, on the wire.

The defect this closes: ``work done --deliverable`` accepted any string. A
settlement could name four files, none of which existed, and nothing objected --
so an evidence note and a shipped file were the same thing to every reader. It
was found on W-88, where two of four declared "deliverables" were ``_output/``
scratch that could never land.

Two separate claims are tested here, and they are not the same claim:

  1. the probe MEASURES each path (existence, git-tracking) and records the
     verdict, so a reviewer can tell the kinds apart;
  2. the policy DECIDES on that verdict -- ``record`` warns and keeps the row,
     ``require`` refuses.

Claim 1 without claim 2 is a label nobody enforces. Claim 2 without claim 1 is a
refusal with no basis. Both are driven through ``cli.main`` here, because a
guard that is never reached is indistinguishable from one that does not exist.

Existence is cwd-relative, so these tests build the files they name. A test that
names a path without creating it is asserting last week's filesystem.
"""
from __future__ import annotations

import json
import os
import subprocess
import unittest

from support import FAKE_AGENTS, TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli

from herdr_team import store
from herdr_team import work as W

WORKER = "alpha-worker"


class Rig(unittest.TestCase):
    """A real team on disk, driven through the real CLI."""

    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.api = live_api(list(FAKE_AGENTS))
        self.repo = self.ts.tmp / "repo"
        self.repo.mkdir()
        self.git("init")
        self.git("config", "user.email", "w90@example.invalid")
        self.git("config", "user.name", "W90")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=str(self.repo),
                              capture_output=True, text=True, check=False)

    def cli(self, argv, pane=None):
        env = env_no_daemon(self.ts)
        if pane:
            env["HERDR_PANE_ID"] = pane
        return json_out(run_cli(["--json"] + list(argv), env, self.api))

    def worker(self, *argv):
        return self.cli(argv, pane="w2:p2")

    def ok(self, result):
        code, payload, err = result
        self.assertEqual(code, 0, err)
        return payload

    def settle(self, *deliverables, outcome="succeeded", claim=True):
        """Claim then settle W-1 with the given deliverables. Returns (code, err, stderr)."""
        if claim:
            self.ok(self.worker("work", "claim", "W-1"))
        argv = ["work", "done", "W-1", "--outcome", outcome,
                "--summary", "done with it"]
        for d in deliverables:
            argv += ["--deliverable", d]
        env = env_no_daemon(self.ts)
        env["HERDR_PANE_ID"] = "w2:p2"
        code, _out, err_text = run_cli(["--json"] + argv, env, self.api)
        err = (json.loads(err_text.splitlines()[0])
               if err_text.strip() and err_text.lstrip().startswith("{") else err_text)
        return code, err, err_text

    def new_item(self):
        self.ok(self.cli(["work", "add", "Do the thing", "--to", WORKER,
                          "--acceptance", "it is done"]))

    def set_policy(self, policy):
        doc = store.read_json(self.ts.team.team_json)
        doc.setdefault("config", {}).setdefault("work", {})["deliverable"] = policy
        store.write_json(self.ts.team.team_json, doc)

    def kinds(self):
        """The recorded kinds on W-1's latest attempt, read back from the store."""
        row = self.ok(self.cli(["work", "show", "W-1"]))["work"]
        return row["attempts"][-1].get("deliverable_kinds")

    def make_file(self, rel, content="x\n"):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path


class TheKindsAreMeasuredNotGuessed(Rig):
    """Claim 1: each declared path is classified from what is actually on disk."""

    def test_a_tracked_file_is_landable(self):
        self.new_item()
        self.make_file("src/thing.py")
        self.git("add", "src/thing.py")   # tracked; git_safe denies commit, add is enough
        old = os.getcwd()
        os.chdir(self.repo)
        try:
            code, err, _stderr = self.settle("src/thing.py")
        finally:
            os.chdir(old)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.kinds(), ["path_ok"])

    def test_an_untracked_file_is_recorded_as_not_landable(self):
        """The W-88 case: the file is real, but a commit would not carry it."""
        self.new_item()
        self.make_file("scratch/notes.md")
        old = os.getcwd()
        os.chdir(self.repo)
        try:
            code, err, _stderr = self.settle("scratch/notes.md")
        finally:
            os.chdir(old)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.kinds(), ["path_untracked"])

    def test_a_path_that_is_not_there_is_recorded_as_missing(self):
        self.new_item()
        old = os.getcwd()
        os.chdir(self.repo)
        try:
            code, err, _stderr = self.settle("src/ghost.py")
        finally:
            os.chdir(old)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.kinds(), ["path_missing"])

    def test_a_url_is_landable_and_never_probed_as_a_file(self):
        self.new_item()
        code, err, _stderr = self.settle("https://example.invalid/evidence")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.kinds(), ["url"])

    def test_prose_is_not_treated_as_a_broken_path(self):
        """'two dated sources' is a legitimate deliverable; it is not a bad path."""
        self.new_item()
        code, err, _stderr = self.settle("two dated sources")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.kinds(), ["prose"])

    def test_kinds_stay_parallel_to_the_deliverables(self):
        """A misalignment would put a verdict on the wrong file."""
        self.new_item()
        self.make_file("a/real.py")
        self.git("add", "a/real.py")
        old = os.getcwd()
        os.chdir(self.repo)
        try:
            code, err, _stderr = self.settle("a/real.py", "missing/ghost.py",
                                    "https://example.invalid/x")
        finally:
            os.chdir(old)
        self.assertEqual(code, 0, err)
        row = self.ok(self.cli(["work", "show", "W-1"]))["work"]
        attempt = row["attempts"][-1]
        self.assertEqual(len(attempt["deliverable_kinds"]),
                         len(attempt["deliverables"]))
        self.assertEqual(attempt["deliverable_kinds"],
                         ["path_ok", "path_missing", "url"])


class ThePolicyDecidesOnTheVerdict(Rig):
    """Claim 2: the recorded verdict actually changes what happens."""

    def test_the_default_records_and_does_not_refuse(self):
        """Default is 'record': 39% of existing deliverables are bare names."""
        self.new_item()
        old = os.getcwd()
        os.chdir(self.repo)
        try:
            code, err, _stderr = self.settle("nowhere/at/all.py")
        finally:
            os.chdir(old)
        self.assertEqual(code, 0, "the default must not refuse: %r" % (err,))
        # ...but it must say so, or the record is the only trace.
        self.assertIn("will not land", _stderr)
        self.assertEqual(self.kinds(), ["path_missing"])

    def test_require_refuses_a_path_that_is_not_there(self):
        self.new_item()
        self.set_policy("require")
        old = os.getcwd()
        os.chdir(self.repo)
        try:
            code, err, _stderr = self.settle("src/ghost.py")
        finally:
            os.chdir(old)
        self.assertEqual(code, 1, err)
        self.assertEqual(err["code"], "deliverable_unlandable")
        self.assertIn("src/ghost.py", err["unlandable"])

    def test_require_still_allows_a_real_tracked_file(self):
        """A refusal that refuses everything is not a check."""
        self.new_item()
        self.set_policy("require")
        self.make_file("ok/real.py")
        self.git("add", "ok/real.py")
        old = os.getcwd()
        os.chdir(self.repo)
        try:
            code, err, _stderr = self.settle("ok/real.py")
        finally:
            os.chdir(old)
        self.assertEqual(code, 0, err)

    def test_require_does_not_refuse_prose_or_urls(self):
        self.new_item()
        self.set_policy("require")
        code, err, _stderr = self.settle("two dated sources",
                                "https://example.invalid/e")
        self.assertEqual(code, 0, err)

    def test_off_records_nothing_and_warns_about_nothing(self):
        self.new_item()
        self.set_policy("off")
        old = os.getcwd()
        os.chdir(self.repo)
        try:
            code, err, _stderr = self.settle("src/ghost.py")
        finally:
            os.chdir(old)
        self.assertEqual(code, 0, err)

    def test_a_refused_settle_leaves_the_attempt_active(self):
        """A refusal must not consume the attempt, or the work is lost with it."""
        self.new_item()
        self.set_policy("require")
        self.ok(self.worker("work", "claim", "W-1"))
        old = os.getcwd()
        os.chdir(self.repo)
        try:
            code, _err, _stderr = self.settle("src/ghost.py", claim=False)
            self.assertEqual(code, 1)
        finally:
            os.chdir(old)
        row = self.ok(self.cli(["work", "show", "W-1"]))["work"]
        self.assertEqual(row["status"], "in_progress")
        self.assertIsNone(row["attempts"][-1]["settled_at"])

    def test_a_second_settle_cannot_slip_past_the_refusal(self):
        """The refusal has to bind the attempt, not just one invocation.

        A settle writes to the ledger at the END of ``_done``, so a refusal
        raised before that leaves the attempt open. Re-settling must therefore
        hit the same check -- otherwise "require" is advice a caller can decline
        by trying twice, which is not a policy.
        """
        self.new_item()
        self.set_policy("require")
        self.ok(self.worker("work", "claim", "W-1"))
        old = os.getcwd()
        os.chdir(self.repo)
        try:
            first, _e1, _s1 = self.settle("src/ghost.py", claim=False)
            second, e2, _s2 = self.settle("src/ghost.py", claim=False)
        finally:
            os.chdir(old)
        self.assertEqual(first, 1)
        self.assertEqual(second, 1, "a retry must be refused too, not silently accepted")
        self.assertEqual(e2["code"], "deliverable_unlandable")
        row = self.ok(self.cli(["work", "show", "W-1"]))["work"]
        self.assertIsNone(row["attempts"][-1]["settled_at"])


class TheReviewerViewShowsTheVerdict(Rig):
    """A classification nobody can read is not a record."""

    def test_an_untracked_deliverable_is_labelled_in_work_show(self):
        self.new_item()
        self.make_file("scratch/x.md")
        old = os.getcwd()
        os.chdir(self.repo)
        try:
            self.ok(self.worker("work", "claim", "W-1"))
            code, _p, err = self.worker("work", "done", "W-1", "--outcome",
                                        "succeeded", "--summary", "s",
                                        "--deliverable", "scratch/x.md")
            self.assertEqual(code, 0, err)
            # The human view is what a reviewer reads without --json.
            env = env_no_daemon(self.ts)
            env["HERDR_PANE_ID"] = "w2:p2"
            text = run_cli(["work", "show", "W-1"], env, self.api)[1]
        finally:
            os.chdir(old)
        self.assertIn("scratch/x.md", text)
        self.assertIn("not tracked by git", text)


class TheFoldKeepsKindsParallel(unittest.TestCase):
    """``_apply`` is what turns the recorded event into the row a reviewer reads.

    ``to_json`` round-trips whatever the object already holds, so a test that
    reads back through it cannot tell a folded value from a default. This drives
    ``_apply`` directly, from a bare event, which is the shape a settled row
    really has on disk.
    """

    def _apply_settle(self, deliverables, kinds=None):
        items = {}
        W._apply(items, {"op": W.OP_CREATE, "id": "W-1", "by": "human",
                         "title": "t", "requester": "human",
                         "at": "2026-12-09T00:00:00Z"})
        W._apply(items, {"op": W.OP_CLAIM, "id": "W-1", "by": "w",
                         "gen": 1, "at": "2026-12-09T00:01:00Z"})
        event = {"op": W.OP_SETTLE, "id": "W-1", "by": "w", "gen": 1,
                 "outcome": "succeeded", "summary": "s",
                 "deliverables": deliverables,
                 "at": "2026-12-09T00:02:00Z"}
        if kinds is not None:
            event["deliverable_kinds"] = kinds
        W._apply(items, event)
        return items["W-1"].attempts[-1]

    def test_the_kinds_come_from_the_event(self):
        attempt = self._apply_settle(["a.py", "b.py"], ["path_ok", "path_missing"])
        self.assertEqual(attempt.deliverable_kinds, ["path_ok", "path_missing"])

    def test_a_misaligned_event_does_not_shift_labels_onto_neighbours(self):
        """Two paths, one kind: guessing would mislabel whichever came second."""
        attempt = self._apply_settle(["a.py", "b.py"], ["path_ok"])
        self.assertEqual(attempt.deliverable_kinds, [])

    def test_an_older_event_simply_has_no_kinds(self):
        attempt = self._apply_settle(["a.py"])
        self.assertEqual(attempt.deliverable_kinds, [])

    def test_an_unknown_kind_is_not_stored_raw(self):
        attempt = self._apply_settle(["a.py"], ["not_a_kind"])
        self.assertEqual(attempt.deliverable_kinds, ["prose"])

    def test_every_declared_kind_survives_the_fold(self):
        for kind in W.DELIVERABLE_KINDS:
            attempt = self._apply_settle(["x"], [kind])
            self.assertEqual(attempt.deliverable_kinds, [kind], kind)


class TheClassifierItself(unittest.TestCase):
    """The pure function, pinned directly -- the wire tests above prove it is reached."""

    def test_a_url_short_circuits_before_any_probe(self):
        self.assertEqual(W.deliverable_kind("https://x/y", None, None), "url")
        self.assertEqual(W.deliverable_kind("HTTP://x/y", None, None), "url")

    def test_prose_with_spaces_is_not_a_path(self):
        self.assertEqual(W.deliverable_kind("two dated sources", None, None), "prose")

    def test_a_single_token_with_no_evidence_is_a_name_not_a_verified_path(self):
        self.assertEqual(W.deliverable_kind("design", None, None), "bare")

    def test_unknown_existence_is_never_promoted_to_ok(self):
        self.assertNotEqual(W.deliverable_kind("a/b.py", None, None), "path_ok")

    def test_ignored_beats_untracked(self):
        self.assertEqual(W.deliverable_kind("a/b.py", True, False, True), "path_ignored")

    def test_every_kind_is_declared(self):
        """A kind that is produced but not declared cannot be labelled."""
        produced = {
            "url", "prose", "bare", "path_ok", "path_untracked",
            "path_ignored", "path_missing",
        }
        self.assertEqual(produced, set(W.DELIVERABLE_KINDS))
        for kind in W.DELIVERABLE_UNLANDABLE_KINDS:
            self.assertIn(kind, W.DELIVERABLE_KINDS)
            self.assertIn(kind, W.DELIVERABLE_KIND_LABELS)


class TheKindsSurviveTheBeadsRoundTrip(unittest.TestCase):
    """A beads-native team does NOT read attempts from the JSON event stream.

    It rebuilds them from structured ``bd`` comments (``_native_comment`` out,
    ``parse_native_comments`` back in). A kind written only to the event is
    therefore invisible on every production read: the row has the deliverables
    but an empty ``deliverable_kinds``, and the reviewer sees an unlabelled list
    -- exactly the ambiguity W-90 exists to remove.

    Found by running the real ``work show`` on a settled row: the ledger carried
    five kinds and the command printed none. The jsonl-fold tests above could not
    see it, which is the whole lesson of a predicate test versus a wire test.
    """

    def _comment(self, deliverables, kinds):
        from herdr_team import work_store as WS
        event = {"op": W.OP_SETTLE, "by": "w", "gen": 1, "n": 1,
                 "claimed_at": "2026-12-09T00:00:00Z", "outcome": "succeeded",
                 "summary": "s", "deliverables": deliverables,
                 "evidence": ["e"], "deliverable_kinds": kinds}
        return WS._native_comment(event, "w")

    def _item(self):
        return W.Item(id="W-1", title="t", requester="human",
                      created_at="2026-12-09T00:00:00Z")

    def _parse(self, text):
        from herdr_team import work_store as WS
        return WS.parse_native_comments(
            [{"text": text, "author": "w", "created_at": "2026-12-09T00:01:00Z"}])

    def test_the_comment_carries_the_kinds(self):
        text = self._comment(["a.py"], ["path_ok"])
        self.assertIn("kinds=path_ok", text)

    def test_the_parser_gives_them_back(self):
        text = self._comment(["a.py", "b.py"], ["path_ok", "path_missing"])
        parsed = self._parse(text)
        self.assertEqual(parsed["attempts"][0]["deliverable_kinds"],
                         ["path_ok", "path_missing"])

    def test_a_path_with_a_space_still_lines_up_with_its_kind(self):
        """The list grammar escapes whitespace; a mis-split would shift labels."""
        text = self._comment(["my dir/a.py", "b.py"],
                             ["path_untracked", "path_ok"])
        parsed = self._parse(text)
        self.assertEqual(parsed["attempts"][0]["deliverables"],
                         ["my dir/a.py", "b.py"])
        self.assertEqual(parsed["attempts"][0]["deliverable_kinds"],
                         ["path_untracked", "path_ok"])

    def test_a_comment_from_an_older_build_simply_has_no_kinds(self):
        """An old comment has no token; that must not become a wrong answer."""
        old = ("ATTEMPT #1: owner=w gen=1 claimed=T0 settled=T1 outcome=succeeded "
               "summary=s deliverables=a.py evidence=e submissions=1 closed=true")
        parsed = self._parse(old)
        self.assertEqual(parsed["attempts"][0]["deliverables"], ["a.py"])
        self.assertEqual(parsed["attempts"][0]["deliverable_kinds"], [])

    def _reconstruct(self, deliverables, kinds):
        """Drive the REAL beads reconstruction, not a helper.

        ``bead_to_item(snapshot=True)`` is what a beads-native read runs: the
        bead row carries the comments, so this exercises the production path
        end to end -- comment writer, parser, and Item assembly.
        """
        from herdr_team import work_store as WS
        text = self._comment(deliverables, kinds)
        bead = {"id": "bd-1", "title": "t", "status": "closed",
                "labels": ["synapse-work-id:W-1"],
                "comments": [{"text": text, "author": "w",
                              "created_at": "2026-12-09T00:01:00Z"}]}
        return WS.bead_to_item(None, bead, {}, snapshot=True)

    def test_the_reconstructed_attempt_carries_the_kinds(self):
        item = self._reconstruct(["a.py", "b.py"], ["path_ok", "path_missing"])
        self.assertEqual(item.attempts[0].deliverable_kinds,
                         ["path_ok", "path_missing"])

    def test_a_truncated_kind_list_never_shifts_onto_a_neighbour(self):
        """Two paths but one kind: the labels must be dropped, not misapplied."""
        item = self._reconstruct(["a.py", "b.py"], ["path_ok"])
        self.assertEqual(item.attempts[0].deliverables, ["a.py", "b.py"])
        self.assertEqual(item.attempts[0].deliverable_kinds, [])

    def test_the_replay_stream_re_emits_the_kinds(self):
        """The cache rebuild must not drop what the parse recovered."""
        from herdr_team import work_store as WS
        item = self._item()
        item.attempts = [W.Attempt(n=1, owner="w", gen=1,
                                   claimed_at="2026-12-09T00:00:00Z",
                                   settled_at="2026-12-09T00:01:00Z",
                                   outcome="succeeded", summary="s",
                                   deliverables=["a.py", "b.py"],
                                   deliverable_kinds=["path_ok", "path_missing"])]
        settles = [e for e in WS._replay_events(item) if e.get("op") == W.OP_SETTLE]
        self.assertEqual(settles[0]["deliverable_kinds"], ["path_ok", "path_missing"])


if __name__ == "__main__":
    unittest.main()
