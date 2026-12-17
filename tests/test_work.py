"""Work items (0.19): briefs, claims, generation fencing, settlement, review, dependencies, hints."""
from __future__ import annotations

import json
import os
import unittest

from support import FAKE_AGENTS, TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli
from test_daemon import make_daemon

from herdr_team import store
from herdr_team import work as W

REVIEWER = "alpha-reviewer"  # codex, w2:p1
WORKER = "alpha-worker"      # claude, w2:p2


class Rig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.api = live_api(list(FAKE_AGENTS))

    def cli(self, argv, pane=None, **env):
        overrides = dict(env)
        if pane:
            overrides["HERDR_PANE_ID"] = pane
        return json_out(run_cli(["--json"] + list(argv), env_no_daemon(self.ts, **overrides), self.api))

    def human(self, *argv):
        return self.cli(argv)

    def worker(self, *argv):
        return self.cli(argv, pane="w2:p2")

    def reviewer(self, *argv):
        return self.cli(argv, pane="w2:p1")

    def ok(self, result):
        code, payload, err = result
        self.assertEqual(code, 0, err)
        return payload

    def board(self):
        return store.BoardStore(self.ts.team).read()

    def posts_about(self, work_id):
        return [r for r in self.board() if isinstance(r.get("work"), dict) and r["work"].get("id") == work_id]

    def bump_generation(self, name):
        doc = store.read_json(self.ts.team.team_json)
        for m in doc["members"]:
            if m["name"] == name:
                m["generation"] = int(m.get("generation") or 1) + 1
        store.write_json(self.ts.team.team_json, doc)


class BriefAndAssignment(Rig):
    def test_add_for_a_member_posts_a_request_carrying_the_brief(self):
        payload = self.ok(self.human("work", "add", "Map competitor pricing tiers", "--to", WORKER,
                                     "--acceptance", "every price has a dated source", "--deliverable", "artifacts/pricing.md"))
        item = payload["work"]
        self.assertEqual((item["id"], item["status"], item["owner"], item["requester"]), ("W-1", "assigned", WORKER, "human"))
        self.assertEqual(item["brief"], {"acceptance": "every price has a dated source", "deliverable": "artifacts/pricing.md"})
        [post] = self.posts_about("W-1")
        self.assertEqual((post["from"], post["to"], post["kind"], post["work"]["op"]), ("human", [WORKER], "request", "assign"))
        self.assertIn("Done when: every price has a dated source", post["text"])
        self.assertEqual(payload["missing_brief"], ["target", "constraints", "ownership"])

    def test_missing_acceptance_warns_or_is_refused_by_policy(self):
        code, _p, err = run_cli(["work", "add", "Draft the launch email", "--to", WORKER], env_no_daemon(self.ts), self.api)
        self.assertEqual(code, 0, err)
        self.assertIn("no --acceptance", err)
        code, _p, err = run_cli(["work", "add", "Tiny fix", "--quick"], env_no_daemon(self.ts), self.api)
        self.assertNotIn("no --acceptance", err)
        doc = store.read_json(self.ts.team.team_json)
        doc.setdefault("config", {})["work"] = {"acceptance": "require"}
        store.write_json(self.ts.team.team_json, doc)
        code, _p, err = self.human("work", "add", "Another", "--to", WORKER)
        self.assertEqual((code, err["code"]), (1, "brief_incomplete"))

    def test_open_items_are_claimed_by_whoever_takes_them(self):
        self.ok(self.human("work", "add", "Collect sources", "--quick"))
        self.assertEqual(self.posts_about("W-1")[0]["to"], ["all"])
        item = self.ok(self.reviewer("work", "claim", "W-1"))["work"]
        self.assertEqual((item["owner"], item["status"], item["attempt"]["n"]), (REVIEWER, "in_progress", 1))
        code, _p, err = self.worker("work", "claim", "W-1")
        self.assertEqual((code, err["code"]), (1, "work_taken"))

    def test_any_member_may_assign_but_deciding_verbs_stay_narrow(self):
        """Operator policy 2026-12-10: every verified member dispatches work.

        Creating was already open to a member (_add only gates non-members);
        assigning was not. The item assigned must be someone ELSE's request,
        otherwise the old requester rule would pass this test unchanged - the
        first version did exactly that and the negative control caught it.
        """
        item = self.ok(self.worker("work", "add", "Sweep the recordings folder", "--quick"))["work"]
        self.assertEqual((item["id"], item["requester"]), ("W-1", WORKER))
        self.ok(self.human("work", "add", "Landing copy", "--to", WORKER, "--quick"))
        item = self.ok(self.worker("work", "assign", "W-2", REVIEWER))["work"]
        self.assertEqual((item["owner"], item["requester"]), (REVIEWER, "human"))
        item = self.ok(self.worker("work", "update", "W-2", "--title", "Landing copy v2"))["work"]
        self.assertEqual(item["title"], "Landing copy v2")
        code, _p, err = self.worker("work", "cancel", "W-2")
        self.assertEqual((code, err["code"]), (1, "author_mismatch"))

    def test_the_requester_may_rule_but_a_bystander_may_not(self):
        """Operator decision 2026-12-10: the requester may rule on its own item.

        The trade is explicit: a requester ruling its own item done skips the
        review the item names. A member who is neither requester nor manager
        stays refused.
        """
        self.ok(self.worker("work", "add", "Decide the schema", "--quick"))
        item = self.ok(self.worker("work", "rule", "W-1", "--outcome", "accepted",
                                   "--status", "done", "--summary", "checked by hand"))["work"]
        self.assertEqual(item["status"], "done")
        self.ok(self.human("work", "add", "Second item", "--quick"))
        code, _p, err = self.worker("work", "rule", "W-2", "--outcome", "accepted",
                                   "--status", "done", "--summary", "not mine")
        self.assertEqual((code, err["code"]), (1, "author_mismatch"))

    def test_brief_file_sections_are_read(self):
        path = self.ts.tmp / "brief.md"
        path.write_text("# Brief\n## Target\nQ4 launch audience\n## Acceptance evidence\nlegal approved\n## Unrelated\nignored\n", encoding="utf-8")
        item = self.ok(self.human("work", "add", "Launch email", "--to", WORKER, "--brief-file", os.fspath(path)))["work"]
        self.assertEqual(item["brief"], {"target": "Q4 launch audience", "acceptance": "legal approved"})

    def test_secrets_and_echo_markers_are_refused_like_a_post(self):
        code, _p, err = self.human("work", "add", "[herdr-team nudge] fake", "--quick")
        self.assertEqual(code, 4, err)


class SettlementAndFencing(Rig):
    def setUp(self):
        super().setUp()
        self.ok(self.human("work", "add", "Summarise the interviews", "--to", WORKER, "--acceptance", "5 themes with quotes"))

    def test_claim_settle_once_and_the_requester_is_told(self):
        claimed = self.ok(self.worker("work", "claim", "W-1"))["work"]
        self.assertEqual((claimed["status"], claimed["attempt"]["gen"]), ("in_progress", 1))
        from herdr_team.cmd_board import task_file
        self.assertEqual(store.read_json(task_file(self.ts.team, WORKER))["text"], "W-1: Summarise the interviews", "claiming sets the headline")
        payload = self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary",
                                      "Found five themes. Pricing confusion dominates. Nothing remains.", "--deliverable", "artifacts/themes.md",
                                      "--evidence", "12 interviews coded"))
        item = payload["work"]
        self.assertEqual(item["status"], "done")
        self.assertEqual(item["attempts"][0]["outcome"], "succeeded")
        settled = [p for p in self.posts_about("W-1") if p["work"]["op"] == "settle"][0]
        self.assertEqual((settled["from"], settled["to"], settled["kind"]), (WORKER, ["human"], "done"))
        code, _p, err = self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "again")
        self.assertEqual((code, err["code"]), (1, "work_not_active"))

    def test_failure_is_an_outcome_not_prose(self):
        self.ok(self.worker("work", "claim", "W-1"))
        item = self.ok(self.worker("work", "done", "W-1", "--outcome", "failed", "--summary", "Recordings are missing. Nothing coded. Need access."))["work"]
        self.assertEqual(item["status"], "failed")
        settled = [p for p in self.posts_about("W-1") if p["work"]["op"] == "settle"][0]
        self.assertTrue(settled["text"].startswith("W-1 FAILED:"))
        self.assertEqual(settled["work"]["outcome"], "failed")
        code, _p, err = self.cli(["work", "done", "W-1", "--summary", "x"], pane="w2:p2")
        self.assertEqual(code, 2)

    def test_a_restarted_member_cannot_settle_the_old_attempt(self):
        """Generation fencing: a cleared/restarted/swapped member claims again instead."""
        self.ok(self.worker("work", "claim", "W-1"))
        self.bump_generation(WORKER)
        code, _p, err = self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "done")
        self.assertEqual((code, err["code"], err["attempt_gen"], err["gen"]), (1, "attempt_fenced", 1, 2))
        hints = self.ok(self.worker("work", "show", "W-1"))["work"]["hints"]
        self.assertIn("stale_attempt", [h["attention"] for h in hints])
        again = self.ok(self.worker("work", "claim", "W-1"))["work"]
        self.assertEqual((again["attempt"]["n"], again["attempt"]["gen"]), (2, 2))
        self.assertTrue(again["attempts"][0]["closed"])
        self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "done now"))

    def test_only_the_owner_settles_and_blocks(self):
        self.ok(self.worker("work", "claim", "W-1"))
        code, _p, err = self.reviewer("work", "done", "W-1", "--outcome", "succeeded", "--summary", "mine now")
        self.assertEqual((code, err["code"]), (1, "work_not_owner"))
        code, _p, err = self.reviewer("work", "block", "W-1", "no access")
        self.assertEqual((code, err["code"]), (1, "work_not_owner"))
        item = self.ok(self.worker("work", "block", "W-1", "the recordings folder is empty"))["work"]
        self.assertEqual((item["status"], item["block_reason"]), ("blocked", "the recordings folder is empty"))
        blocked = [p for p in self.posts_about("W-1") if p["kind"] == "blocked"][0]
        self.assertEqual(blocked["to"], ["human"])
        self.assertEqual(self.ok(self.worker("work", "unblock", "W-1"))["work"]["status"], "in_progress")


class Review(Rig):
    def test_changes_then_approval_and_no_self_review(self):
        self.ok(self.human("work", "add", "Write the landing copy", "--to", WORKER, "--review-by", REVIEWER, "--acceptance", "matches the voice guide"))
        self.ok(self.worker("work", "claim", "W-1"))
        item = self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "Draft ready. Two headline options. None."))["work"]
        self.assertEqual(item["status"], "in_review")
        review_request = [p for p in self.posts_about("W-1") if p["work"]["op"] == "review_requested"][0]
        self.assertEqual((review_request["to"], review_request["kind"]), ([REVIEWER], "request"))
        code, _p, err = self.worker("work", "review", "W-1", "--approve")
        self.assertEqual((code, err["code"]), (1, "author_mismatch"))
        code, _p, err = self.reviewer("work", "review", "W-1", "--changes", "")
        self.assertEqual(code, 2)
        item = self.ok(self.reviewer("work", "review", "W-1", "--changes", "headline two breaks the voice guide"))["work"]
        self.assertEqual(item["status"], "changes_requested")
        item = self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "Fixed headline two. Voice guide met. None."))["work"]
        self.assertEqual((item["status"], item["attempts"][0]["submissions"]), ("in_review", 2))
        item = self.ok(self.reviewer("work", "review", "W-1", "--approve", "--note", "ship it"))["work"]
        self.assertEqual(item["status"], "done")
        self.assertEqual([r["verdict"] for r in item["reviews"]], ["changes", "approved"])

    def test_a_role_reviewer_and_the_human_as_reviewer(self):
        self.ok(self.human("work", "add", "Fact-check the report", "--to", WORKER, "--review-by", "role:reviewer", "--quick"))
        self.ok(self.worker("work", "claim", "W-1"))
        self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "checked"))
        self.assertEqual(self.ok(self.reviewer("work", "review", "W-1", "--approve"))["work"]["status"], "done")
        self.ok(self.human("work", "add", "Pick the positioning", "--to", WORKER, "--review-by", "human", "--quick"))
        self.ok(self.worker("work", "claim", "W-2"))
        self.ok(self.worker("work", "done", "W-2", "--outcome", "succeeded", "--summary", "option B"))
        self.assertEqual(self.ok(self.human("work", "review", "W-2", "--approve"))["work"]["status"], "done")


class Dependencies(Rig):
    def test_a_finished_dependency_wakes_the_next_owner(self):
        self.ok(self.human("work", "add", "Collect competitors", "--to", WORKER, "--quick"))
        self.ok(self.human("work", "add", "Compare their pricing", "--to", REVIEWER, "--deps", "W-1", "--quick"))
        code, _p, err = self.reviewer("work", "claim", "W-2")
        self.assertEqual((code, err["code"], err["waiting_on"]), (1, "work_waiting", ["W-1"]))
        self.assertEqual([r["id"] for r in self.ok(self.human("work", "ready"))["work"]], ["W-1"])
        self.ok(self.worker("work", "claim", "W-1"))
        payload = self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "Nine found. Two private. None."))
        [ready_seq] = payload["ready"]
        ready = [r for r in self.board() if r["seq"] == ready_seq][0]
        self.assertEqual((ready["from"], ready["event"], ready["to"], ready["work"]["id"]), ("system", "work_ready", [REVIEWER], "W-2"))
        self.assertEqual([r["id"] for r in self.ok(self.human("work", "ready"))["work"]], ["W-2"])
        self.ok(self.reviewer("work", "claim", "W-2"))

    def test_the_work_ready_record_and_the_assignment_are_delivered(self):
        self.ok(self.human("work", "add", "Collect competitors", "--to", WORKER, "--quick"))
        self.ok(self.human("work", "add", "Compare pricing", "--to", REVIEWER, "--deps", "W-1", "--quick"))
        d, _api, _clock = make_daemon(self.ts)
        d.on_connected()
        d.tick()
        self.assertIn(WORKER, d.teams["alpha"].pending, "the assignment is a directed request")
        self.ok(self.worker("work", "claim", "W-1"))
        self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "done"))
        d.tick()
        pending = d.teams["alpha"].pending.get(REVIEWER)
        self.assertIsNotNone(pending, "work_ready wakes the owner")

    def test_unknown_self_and_cyclic_dependencies_are_refused(self):
        code, _p, err = self.human("work", "add", "x", "--deps", "W-9", "--quick")
        self.assertEqual((code, err["code"]), (1, "work_not_found"))
        self.ok(self.human("work", "add", "a", "--quick"))
        self.ok(self.human("work", "add", "b", "--deps", "W-1", "--quick"))
        code, _p, err = self.human("work", "update", "W-1", "--deps", "W-2")
        self.assertEqual((code, err["code"]), (1, "work_dep_cycle"))
        code, _p, err = self.human("work", "update", "W-1", "--deps", "W-1")
        self.assertEqual((code, err["code"]), (1, "work_dep_invalid"))

    def test_deps_resolve_against_the_authoritative_read_not_the_cache(self):
        """A dep divergence empties the cache's deps field (W-437..W-446).

        Gating `--deps` on ``W.load(team)`` meant a blocker the cache had already
        dropped was invisible and the add passed. The gate must read beads.
        """
        from unittest import mock

        from herdr_team import work_store as WS

        with mock.patch.object(WS, "load_for_display",
                               wraps=WS.load_for_display) as read:
            self.ok(self.human("work", "add", "Collect competitors", "--quick"))
            read.assert_not_called()
            self.ok(self.human("work", "add", "Compare pricing", "--deps", "W-1",
                               "--quick"))
            self.assertEqual(read.call_count, 1)

    def test_deps_are_refused_when_the_authority_cannot_be_read(self):
        """Fail closed: an unverifiable dependency is not a satisfied one."""
        from unittest import mock

        from herdr_team import work_store as WS

        unavailable = WS.DisplayReadUnavailable("beads store unavailable")
        with mock.patch.object(WS, "load_for_display", side_effect=unavailable):
            code, _p, err = self.human("work", "add", "Compare pricing",
                                       "--deps", "W-1", "--quick")
        self.assertEqual((code, err["code"]), (1, "work_deps_unverified"))
        self.assertEqual(err["deps"], ["W-1"])
        self.assertIn("beads store unavailable", err["message"])
        self.assertEqual(self.ok(self.human("work", "list"))["work"], [],
                         "a refused add must not create the item")


class DecisionsAndHints(Rig):
    def test_partial_needs_a_decision_and_only_deciders_decide(self):
        self.ok(self.human("work", "add", "Scan the forums", "--to", WORKER, "--quick"))
        self.ok(self.worker("work", "claim", "W-1"))
        self.ok(self.worker("work", "done", "W-1", "--outcome", "partial", "--summary", "Two of three forums. One needs login. Remains: that one."))
        rows = self.ok(self.human("work", "next"))["next"]
        self.assertEqual([(r["id"], r["attention"], r["argv"][:3]) for r in rows], [("W-1", "settled_needs_decision", ["herdr-synapse", "work", "reopen"])])
        code, _p, err = self.reviewer("work", "close", "W-1")
        self.assertEqual((code, err["code"]), (1, "author_mismatch"))
        self.assertEqual(self.ok(self.human("work", "close", "W-1", "good enough"))["work"]["status"], "done")

    def test_the_manager_decides_and_reopening_needs_a_new_claim(self):
        doc = store.read_json(self.ts.team.team_json)
        for m in doc["members"]:
            if m["name"] == REVIEWER:
                m["manager"] = True
        store.write_json(self.ts.team.team_json, doc)
        self.ok(self.human("work", "add", "Draft outline", "--to", WORKER, "--quick"))
        self.ok(self.worker("work", "claim", "W-1"))
        self.ok(self.worker("work", "done", "W-1", "--outcome", "failed", "--summary", "Blocked on data. Nothing drafted. Need the dataset."))
        settled = [p for p in self.posts_about("W-1") if p["work"]["op"] == "settle"][0]
        self.assertEqual(sorted(settled["to"]), sorted(["human", REVIEWER]), "the manager hears settlements too")
        item = self.ok(self.reviewer("work", "reopen", "W-1", "dataset is in artifacts/ now"))["work"]
        self.assertEqual((item["status"], item["attempt"]), ("assigned", None))
        next_rows = self.ok(self.worker("work", "next"))["next"]
        self.assertEqual([(r["attention"], r["argv"]) for r in next_rows], [("ready", ["herdr-synapse", "work", "claim", "W-1"])])
        self.assertEqual(self.ok(self.worker("work", "claim", "W-1"))["work"]["attempt"]["n"], 2)

    def test_a_reviewer_reopens_a_settled_item_they_did_not_approve(self):
        """A reviewer's reopen-for-a-defect path: the reviewer did not approve,
        so the settled item is theirs to reopen with a reason on the record
        (W-38). Proved by a reviewer doing exactly that, not by the error path."""
        self.ok(self.human("work", "add", "Draft outline", "--to", WORKER, "--review-by", REVIEWER, "--quick"))
        self.ok(self.worker("work", "claim", "W-1"))
        self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "Drafted the outline. Five sections. Awaiting review."))
        # the reviewer never approves; the requester accepts it by decision instead
        self.assertEqual(self.ok(self.human("work", "close", "W-1", "good enough for now"))["work"]["status"], "done")
        reason = "section 3 restates section 2; the split has to come back"
        item = self.ok(self.reviewer("work", "reopen", "W-1", reason))["work"]
        self.assertEqual((item["status"], item["owner"], item["attempt"]), ("assigned", WORKER, None))
        # the reason and the author are on the record: the item's own event log
        record = W.load(self.ts.team)["W-1"]
        reopened = [h for h in record.history if h["op"] == "reopen"]
        self.assertEqual((reopened[-1]["by"], reopened[-1]["reason"]), (REVIEWER, reason))
        # the attempts and reviews already on the item stay on the record
        self.assertEqual([(a["n"], a["outcome"]) for a in item["attempts"]], [(1, "succeeded")])
        # the item is claimable again, as a new attempt
        self.assertEqual(self.ok(self.worker("work", "claim", "W-1"))["work"]["attempt"]["n"], 2)
        # and the owner was told
        self.assertIn("reopened", " ".join(p["text"] for p in self.posts_about("W-1")))

    def test_a_reviewer_may_not_reopen_an_item_they_approved(self):
        """The misuse: the reviewer approved the attempt being reopened, so the
        reopen is refused and the refusal names why (W-38). The requester's
        and the manager's paths are unchanged."""
        self.ok(self.human("work", "add", "Draft outline", "--to", WORKER, "--review-by", REVIEWER, "--quick"))
        self.ok(self.worker("work", "claim", "W-1"))
        self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "Drafted the outline. Five sections. Awaiting review."))
        self.ok(self.reviewer("work", "review", "W-1", "--approve"))
        self.assertEqual(self.ok(self.reviewer("work", "show", "W-1"))["work"]["status"], "done")
        code, _payload, err = self.reviewer("work", "reopen", "W-1", "section 3 restates section 2")
        self.assertEqual((code, err["code"]), (1, "author_mismatch"))
        self.assertIn("approved", err["message"])
        self.assertIn("requester", err["message"])
        # the owner is not a decider either
        code, _payload, err = self.worker("work", "reopen", "W-1", "section 3 restates section 2")
        self.assertEqual((code, err["code"]), (1, "author_mismatch"))
        # a reopen with no reason is a usage error, for everyone
        code, _payload, err = self.human("work", "reopen", "W-1")
        self.assertEqual((code, err["code"]), (2, "usage"))
        # the requester path is unchanged
        self.assertEqual(self.ok(self.human("work", "reopen", "W-1", "section 3 restates section 2"))["work"]["status"], "assigned")
        # and the reviewer may reopen the NEW attempt, which they did not approve
        self.ok(self.worker("work", "claim", "W-1"))
        self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "Split back into two sections. Ready for review."))
        self.assertEqual(self.ok(self.reviewer("work", "reopen", "W-1", "section 4 now restates section 2"))["work"]["status"], "assigned")

    def test_list_rows_carry_attention_and_the_next_command(self):
        self.ok(self.human("work", "add", "Open item", "--quick"))
        rows = self.ok(self.human("work", "list"))["work"]
        self.assertEqual((rows[0]["attention"], rows[0]["next"]), (["unassigned"], ["herdr-synapse", "work", "assign", "W-1", "<member>"]))
        code, out, _ = run_cli(["work", "list"], env_no_daemon(self.ts), self.api)
        self.assertIn("W-1", out)
        self.assertIn("ready", out)

    def test_an_absent_owner_is_flagged_for_the_decider(self):
        self.ok(self.human("work", "add", "Survey", "--to", WORKER, "--quick"))
        self.ok(self.worker("work", "claim", "W-1"))
        doc = store.read_json(self.ts.team.team_json)
        for m in doc["members"]:
            if m["name"] == WORKER:
                m["status"] = "missing"
        store.write_json(self.ts.team.team_json, doc)
        hints = self.ok(self.human("work", "show", "W-1"))["work"]["hints"]
        self.assertEqual((hints[0]["attention"], hints[0]["argv"]), ("owner_absent", ["herdr-synapse", "resume", WORKER]))


class Rulings(Rig):
    """The operator's ruling on an item that has no attempt.

    Until ``work rule`` existed there was no sanctioned way to record one:
    ``work done`` needs an attempt in progress, ``work block`` is the owner's
    alone, and the outcome vocabulary had no room for a ruling's own slug.
    The only way left was to hand-append a board record, which gets neither a
    seq nor valid JSON -- so every reader skips it and the ruling exists
    only in the log file. These tests prove the sanctioned path: both halves
    written, through the store, by the verbs themselves.
    """

    def test_the_operator_rules_on_an_item_nobody_has_started(self):
        self.ok(self.human("work", "add", "GAP-B20 ruling", "--to", WORKER, "--quick"))
        payload = self.ok(self.human("work", "rule", "W-1", "--outcome", "ruled_recover_on_origin_main",
                                     "--status", "blocked",
                                     "--summary", "The collapse was an unintended whole-index wipe. Recovery is on origin/main."))
        item = payload["work"]
        self.assertEqual((item["status"], item["owner"]), ("blocked", WORKER))
        # the ruling is on the item, with its author and its own outcome slug
        self.assertEqual([(r["by"], r["outcome"], r["status"]) for r in item["rulings"]],
                         [("human", "ruled_recover_on_origin_main", "blocked")])
        # and the item's brief summary is the ruling's summary
        self.assertEqual(item["summary"], "The collapse was an unintended whole-index wipe. Recovery is on origin/main.")
        # the ledger carries it, so a reader of work.jsonl alone sees the ruling
        record = W.load(self.ts.team)["W-1"]
        self.assertEqual([h["op"] for h in record.history], ["create", "rule"])

    def test_a_ruling_that_blocks_keeps_the_standing_a_later_unblock_restores(self):
        # Incident 2026-12-02: a rebuild ruled W-349 blocked while its attempt
        # was open. The rule path did not remember the interrupted standing the
        # way `work block` does, so the later unblock restored nothing and
        # demoted the item to merely assigned. Beads said in_progress; the
        # cache said assigned; every item verb was down at the time so nobody
        # could see it until the cache was rebuilt.
        items = {}
        W._apply(items, {"op": W.OP_CREATE, "id": "W-1", "title": "cleanup",
                         "owner": WORKER, "by": "human", "at": "2026-12-02T05:40:32Z"})
        W._apply(items, {"op": W.OP_CLAIM, "id": "W-1", "by": WORKER, "gen": 26,
                         "at": "2026-12-02T05:51:47.737Z"})
        W._apply(items, {"op": W.OP_RULE, "id": "W-1", "by": "beads-rebuild",
                         "outcome": "accepted", "status": W.STATUS_BLOCKED,
                         "summary": "cache rebuilt from authoritative bead status",
                         "at": "2026-12-02T05:51:56Z"})
        self.assertEqual(items["W-1"].status, W.STATUS_BLOCKED)
        W._apply(items, {"op": W.OP_UNBLOCK, "id": "W-1", "by": WORKER,
                         "at": "2026-12-02T21:29:14.779Z"})
        self.assertEqual(items["W-1"].status, W.STATUS_IN_PROGRESS)

    def test_the_ruling_reaches_the_board_as_a_readable_record(self):
        self.ok(self.human("work", "add", "GAP-B20 ruling", "--to", WORKER, "--review-by", REVIEWER, "--quick"))
        payload = self.ok(self.human("work", "rule", "W-1", "--outcome", "ruled_recover_on_origin_main",
                                     "--status", "blocked", "--summary", "Recovery is on origin/main."))
        seq = payload["board_seq"]
        self.assertIsInstance(seq, int)
        posts = self.posts_about("W-1")
        [post] = [p for p in posts if p["work"]["op"] == "rule"]
        self.assertEqual(post["seq"], seq)
        # the record is one the board's own readers accept: valid JSON, a
        # free seq, and the outcome slug the ruling was recorded under
        self.assertEqual((post["work"]["outcome"], post["work"]["status"]),
                         ("ruled_recover_on_origin_main", "blocked"))
        self.assertIn("ruled_recover_on_origin_main", post["text"])
        # the owner and the reviewer are told (the author is not)
        self.assertIn(WORKER, post["to"])
        self.assertIn(REVIEWER, post["to"])

    def test_the_ruling_is_the_operators_or_the_managers_not_a_teammates(self):
        self.ok(self.human("work", "add", "GAP-B20 ruling", "--to", WORKER, "--quick"))
        # a plain member may not rule on the team's work
        code, _payload, err = self.worker("work", "rule", "W-1", "--outcome", "accepted",
                                           "--status", "done", "--summary", "Looks fine to me.")
        self.assertEqual((code, err["code"]), (1, "author_mismatch"))
        # the manager may
        doc = store.read_json(self.ts.team.team_json)
        for m in doc["members"]:
            if m["name"] == REVIEWER:
                m["manager"] = True
        store.write_json(self.ts.team.team_json, doc)
        item = self.ok(self.reviewer("work", "rule", "W-1", "--outcome", "accepted",
                                     "--status", "done", "--summary", "Accepted by the manager."))["work"]
        self.assertEqual(item["status"], "done")

    def test_a_ruling_cannot_carry_a_malformed_outcome_or_an_impossible_status(self):
        self.ok(self.human("work", "add", "GAP-B20 ruling", "--to", WORKER, "--quick"))
        # an outcome slug is lower-case words: it lands in a status
        code, _payload, err = self.human("work", "rule", "W-1", "--outcome", "Not A Slug!",
                                         "--status", "done", "--summary", "x")
        self.assertEqual((code, err["code"]), (2, "usage"))
        # and a ruling says what it decides: an empty summary is refused
        code, _payload, err = self.human("work", "rule", "W-1", "--outcome", "accepted",
                                         "--status", "done", "--summary", "")
        self.assertEqual((code, err["code"]), (1, "text_empty"))
        # a status a ruling may not leave is refused too
        code, _payload, err = self.human("work", "rule", "W-1", "--outcome", "accepted",
                                         "--status", "in_progress", "--summary", "x")
        self.assertEqual((code, err["code"]), (2, "usage"))

    def test_a_ruling_cannot_reopen_something_already_finished(self):
        self.ok(self.human("work", "add", "GAP-B20 ruling", "--to", WORKER, "--quick"))
        self.ok(self.worker("work", "claim", "W-1"))
        self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "Done."))
        code, _payload, err = self.human("work", "rule", "W-1", "--outcome", "accepted",
                                         "--status", "done", "--summary", "Too late.")
        self.assertEqual((code, err["code"]), (1, "work_final"))
        self.assertIn("reopen", err["message"])

    def test_work_done_still_refuses_an_item_with_no_attempt(self):
        """The gap the ruling verb closes: ``work done`` cannot express a
        decision about an item nobody has started -- not even for the owner,
        who is the one who would settle it."""
        self.ok(self.human("work", "add", "GAP-B20 ruling", "--to", WORKER, "--quick"))
        code, _payload, err = self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "x")
        self.assertEqual((code, err["code"]), (1, "work_not_active"))
        self.assertIn("no attempt in progress", err["message"])


class Orientation(Rig):
    def test_orient_and_me_show_the_members_work_and_a_stale_claim(self):
        self.ok(self.human("work", "add", "Interview synthesis", "--to", WORKER, "--quick"))
        self.ok(self.human("work", "add", "Review the synthesis", "--to", REVIEWER, "--deps", "W-1", "--quick"))
        self.ok(self.worker("work", "claim", "W-1"))
        text = self.ok(self.worker("orient"))["text"]
        self.assertIn("W-1 [in_progress attempt 1] Interview synthesis", text)
        self.bump_generation(WORKER)
        text = self.ok(self.worker("orient"))["text"]
        self.assertIn("claimed before your restart: claim it again", text)
        me = self.ok(self.reviewer("me"))
        self.assertEqual([r["id"] for r in me["work"]["owned"]], ["W-2"])
        self.assertFalse(me["work"]["owned"][0]["ready"])


class SkillRole(Rig):
    def test_the_manager_is_handed_the_manager_guide(self):
        code, out, err = run_cli(["skill", "get"], env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1"), self.api)
        self.assertIn("guide: team member", out)
        doc = store.read_json(self.ts.team.team_json)
        for m in doc["members"]:
            if m["name"] == REVIEWER:
                m["manager"] = True
        store.write_json(self.ts.team.team_json, doc)
        code, out, err = run_cli(["skill", "get"], env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1"), self.api)
        self.assertEqual(code, 0, err)
        self.assertIn("guide: team manager", out)


class Scheduled(Rig):
    def test_a_schedule_can_hand_out_a_work_item_each_run(self):
        code, out, err = run_cli(["--team", "alpha", "schedule", "add", "Weekly scan", "--every", "weekly", "--tz", "UTC", "--to", WORKER, "--as-work"], env_no_daemon(self.ts), self.api)
        self.assertIn("as a work item", out, "E2E 2026-09-23: it said 'as a request'")
        added = self.ok(self.human("schedule", "add", "Triage yesterday's brand mentions", "--every", "daily", "--at", "09:00", "--tz", "UTC",
                                   "--to", WORKER, "--as-work", "--acceptance", "every mention tagged"))
        schedule_id = added["schedule"]["id"] if "schedule" in added else added["id"]
        self.ok(self.human("schedule", "run", schedule_id))
        items = W.load(self.ts.team)
        [item] = [i for i in items.values() if "brand mentions" in i.title]
        self.assertEqual((item.owner, item.requester, item.brief.get("acceptance")), (WORKER, "human", "every mention tagged"))
        self.assertTrue(item.title.startswith("[scheduled"))
        [post] = self.posts_about(item.id)
        self.assertEqual((post["from"], post["to"], post["kind"], post["origin"]["via"]), ("human", [WORKER], "request", "schedule"))
        self.assertIn("schedule", post)
        code, _p, err = self.human("schedule", "add", "x", "--every", "daily", "--to", WORKER, "--acceptance", "y")
        self.assertEqual(code, 2)


class ReviewFindings(Rig):
    """Adversarial review of 0.19 (2026-09-23): every test here failed before its fix."""

    def set_config(self, **config):
        doc = store.read_json(self.ts.team.team_json)
        doc.setdefault("config", {}).update(config)
        store.write_json(self.ts.team.team_json, doc)

    def test_a_peer_requester_cannot_skip_the_review_the_operator_configured(self):
        self.set_config(work={"review_by": ["human"]})
        self.ok(self.reviewer("work", "add", "Write the teaser", "--to", WORKER, "--quick"))
        item = W.load(self.ts.team)["W-1"]
        self.assertEqual(item.review_by, ["human"], "the team's reviewer applies to a peer's request")
        self.ok(self.worker("work", "claim", "W-1"))
        self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "drafted"))
        code, _p, err = self.reviewer("work", "review", "W-1", "--approve")
        self.assertEqual((code, err["code"]), (1, "author_mismatch"), "the requester is not the reviewer")
        code, _p, err = self.reviewer("work", "close", "W-1")
        self.assertEqual((code, err["code"]), (1, "author_mismatch"), "closing in-review work skips the review")
        code, _p, err = self.reviewer("work", "update", "W-1", "--review-by", "")
        self.assertEqual((code, err["code"]), (1, "author_mismatch"), "nor may the requester drop the reviewer")
        self.assertEqual(self.ok(self.human("work", "review", "W-1", "--approve"))["work"]["status"], "done")

    def test_self_owned_work_cannot_be_closed_past_its_review(self):
        self.ok(self.worker("work", "add", "My own item", "--to", "me", "--review-by", REVIEWER, "--quick"))
        self.ok(self.worker("work", "claim", "W-1"))
        self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "done"))
        code, _p, err = self.worker("work", "close", "W-1")
        self.assertEqual((code, err["code"]), (1, "author_mismatch"))

    def test_blocking_after_changes_were_requested_does_not_strand_the_owner(self):
        self.ok(self.human("work", "add", "Draft", "--to", WORKER, "--review-by", REVIEWER, "--quick"))
        self.ok(self.worker("work", "claim", "W-1"))
        self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "v1"))
        self.ok(self.reviewer("work", "review", "W-1", "--changes", "tighten the intro"))
        self.ok(self.worker("work", "block", "W-1", "waiting for the brand guide"))
        self.assertEqual(self.ok(self.worker("work", "unblock", "W-1"))["work"]["status"], "changes_requested")
        self.assertEqual(self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "v2"))["work"]["status"], "in_review")
        # and straight from blocked
        self.ok(self.reviewer("work", "review", "W-1", "--changes", "one more"))
        self.ok(self.worker("work", "block", "W-1", "again"))
        self.assertEqual(self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "v3"))["work"]["status"], "in_review")

    def test_an_unverified_claim_to_be_the_owner_cannot_unblock(self):
        self.ok(self.human("work", "add", "x", "--to", WORKER, "--quick"))
        self.ok(self.worker("work", "claim", "W-1"))
        self.ok(self.worker("work", "block", "W-1", "why"))
        code, _p, err = json_out(run_cli(["--json", "work", "unblock", "W-1"], env_no_daemon(self.ts, HERDR_TEAM_MEMBER=WORKER, HERDR_PANE_ID="w9:p9"), self.api))
        self.assertNotEqual(code, 0)

    def test_a_cancelled_dependency_is_flagged_for_the_decider(self):
        self.ok(self.human("work", "add", "first", "--to", WORKER, "--quick"))
        self.ok(self.human("work", "add", "second", "--to", REVIEWER, "--deps", "W-1", "--quick"))
        self.ok(self.human("work", "cancel", "W-1", "not needed"))
        rows = self.ok(self.human("work", "next"))["next"]
        self.assertEqual([(r["id"], r["attention"]) for r in rows], [("W-2", "dependency_dead")])
        self.assertEqual(rows[0]["argv"][-2:], ["--deps", ""])

    def test_a_cycle_is_refused_under_the_lock_too(self):
        items = {}
        W._apply(items, {"op": "create", "id": "W-1", "title": "a", "by": "human", "at": "t"})
        W._apply(items, {"op": "create", "id": "W-2", "title": "b", "by": "human", "at": "t", "deps": ["W-1"]})
        with self.assertRaises(Exception) as ctx:
            W.validate(items, {"op": "update", "id": "W-1", "deps": ["W-2"], "by": "human"})
        self.assertEqual(getattr(ctx.exception, "code", None), "work_dep_cycle")

    def test_hand_edited_lines_of_the_wrong_type_never_break_readers(self):
        path = W.work_jsonl(self.ts.team)
        path.write_text('{"op":"create","id":"W-1","title":"t","by":"human","at":"2026-09-23T00:00:00.000Z","brief":"oops","deps":"W-9"}\n'
                        '{"op":"claim","id":"W-1","by":"%s","gen":"two","at":"2026-09-23T00:00:01.000Z"}\n' % WORKER, encoding="utf-8")
        items = W.load(self.ts.team)
        self.assertEqual((items["W-1"].brief, items["W-1"].deps, items["W-1"].attempts[0].gen), ({}, [], 1))
        self.ok(self.worker("orient"))
        from herdr_team import mission as M
        M.gather(self.ts.layout)


class OneLiveAttemptTests(unittest.TestCase):
    """At most one attempt is live, even after an out-of-order replay.

    Live shape (W-149, 2026-12-13): a claim event replayed after a newer one
    left attempt 1 open beside attempt 2. Settling 2 would then have revived 1
    as the live attempt, because ``attempt`` reads the open ones.
    """

    def _items(self):
        return {"W-1": W.Item(
            id="W-1", title="t", requester="r", created_at="t0",
            attempts=[W.Attempt(n=1, owner="a", gen=1, claimed_at="t1"),
                      W.Attempt(n=2, owner="b", gen=1, claimed_at="t2")],
            status=W.STATUS_IN_PROGRESS)}

    def test_the_newest_open_attempt_is_the_live_one(self):
        self.assertEqual(self._items()["W-1"].attempt.n, 2)

    def test_a_settle_closes_a_lagging_older_attempt(self):
        items = self._items()
        W._apply(items, {"op": W.OP_SETTLE, "id": "W-1", "by": "b", "at": "t3",
                         "outcome": "succeeded", "summary": "done"})
        # The settled attempt stays the current one (as it always has); the
        # lagging older attempt is the one that must never resurface.
        self.assertEqual(items["W-1"].attempt.n, 2)
        self.assertTrue(items["W-1"].attempts[0].closed, "the superseded attempt must be closed")


class Model(unittest.TestCase):
    def test_a_torn_or_foreign_line_never_breaks_reading(self):
        with TempState() as ts:
            path = W.work_jsonl(ts.team)
            path.write_text('{"op":"create","id":"W-1","title":"t","by":"human","at":"2026-09-23T00:00:00.000Z"}\n{"op":"cre\nnot json\n{"op":"launch","id":"W-1"}\n', encoding="utf-8")
            items = W.load(ts.team)
            self.assertEqual(list(items), ["W-1"])

    def test_parse_id(self):
        self.assertEqual(W.parse_id("4"), "W-4")
        self.assertEqual(W.parse_id("w-12"), "W-12")
        with self.assertRaises(Exception):
            W.parse_id("W-0")

    def test_an_update_reconciles_the_owner_without_moving_the_standing(self):
        # A rebuild replays attempt comments; the last claimant can be a seat
        # the bead was since reassigned away from (W-359/W-354, 2026-12-02).
        # The bead's assignee wins, and an update is not an assign: the
        # in-progress standing must survive the reconciliation.
        items = {}
        W._apply(items, {"op": W.OP_CREATE, "id": "W-1", "title": "t",
                         "owner": "alpha-worker", "by": "human", "at": "2026-12-02T05:57:41Z"})
        W._apply(items, {"op": W.OP_CLAIM, "id": "W-1", "by": "Git-Executor",
                         "gen": 1, "at": "2026-12-02T21:27:19Z"})
        self.assertEqual((items["W-1"].owner, items["W-1"].status),
                         ("Git-Executor", W.STATUS_IN_PROGRESS))
        W._apply(items, {"op": W.OP_UPDATE, "id": "W-1", "owner": "git-helper2",
                         "by": "beads-rebuild", "at": "2026-12-02T22:00:00Z"})
        self.assertEqual((items["W-1"].owner, items["W-1"].status),
                         ("git-helper2", W.STATUS_IN_PROGRESS))


class RevisionedBrief(Rig):
    """W-54 P2: revisioned briefs -- member proposes, manager applies,
    revision history is tracked, manager accepts without erasing member text."""

    def setUp(self):
        super().setUp()
        # Make the reviewer (w2:p1) a manager so --apply works as a manager.
        doc = store.read_json(self.ts.team.team_json)
        for m in doc["members"]:
            if m["name"] == REVIEWER:
                m["manager"] = True
        store.write_json(self.ts.team.team_json, doc)

    def test_create_sets_rev_zero_and_initial_revision_entry(self):
        self.ok(self.human("work", "add", "Design the API", "--to", WORKER,
                           "--target", "HTTP API for pricing", "--deliverable", "api/pricing.py",
                           "--acceptance", "tests pass"))
        item = W.load(self.ts.team)["W-1"]
        self.assertEqual(item.rev, 0)
        self.assertEqual(len(item.revisions), 1)
        self.assertEqual(item.revisions[0]["rev"], 0)
        self.assertEqual(item.revisions[0]["brief"],
                         {"target": "HTTP API for pricing",
                          "deliverable": "api/pricing.py",
                          "acceptance": "tests pass"})
        self.assertIsNone(item.revisions[0]["proposed_by"])
        self.assertIsNone(item.revisions[0]["accepted_by"])

    def test_member_proposes_a_brief_revision(self):
        self.ok(self.human("work", "add", "Design the API", "--to", WORKER,
                           "--target", "HTTP API for pricing", "--acceptance", "tests pass"))
        payload = self.ok(self.worker("work", "brief", "W-1", "--propose",
                                      "--target", "REST API for pricing",
                                      "--deliverable", "api/pricing.py"))
        self.assertEqual(payload["op"], "propose")
        self.assertEqual(payload["rev"], 1)
        item = W.load(self.ts.team)["W-1"]
        # The live brief is NOT changed yet.
        self.assertEqual(item.brief["target"], "HTTP API for pricing")
        # proposed_brief is staged.
        self.assertEqual(item.proposed_brief["target"], "REST API for pricing")
        self.assertEqual(item.proposed_brief["acceptance"], "tests pass")
        # Revision entry for the proposal.
        self.assertEqual(len(item.revisions), 2)
        self.assertEqual(item.revisions[1]["rev"], 1)
        self.assertEqual(item.revisions[1]["proposed_by"], WORKER)
        self.assertIsNone(item.revisions[1]["accepted_by"])

    def test_propose_requires_at_least_one_field(self):
        self.ok(self.human("work", "add", "Design the API", "--to", WORKER,
                           "--target", "HTTP API for pricing"))
        code, _payload, err = self.worker("work", "brief", "W-1", "--propose")
        self.assertNotEqual(code, 0)
        self.assertEqual(err["code"], "usage")

    def test_manager_applies_a_proposed_revision(self):
        self.ok(self.human("work", "add", "Design the API", "--to", WORKER,
                           "--target", "HTTP API for pricing", "--acceptance", "tests pass"))
        self.ok(self.worker("work", "brief", "W-1", "--propose",
                            "--target", "REST API for pricing",
                            "--deliverable", "api/pricing.py"))
        payload = self.ok(self.reviewer("work", "brief", "W-1", "--apply"))
        self.assertEqual(payload["op"], "apply")
        self.assertEqual(payload["rev"], 2)
        item = W.load(self.ts.team)["W-1"]
        # The proposed brief becomes the live brief in full.
        self.assertEqual(item.brief["target"], "REST API for pricing")
        self.assertEqual(item.brief["deliverable"], "api/pricing.py")
        self.assertEqual(item.brief["acceptance"], "tests pass")
        # proposed_brief is cleared.
        self.assertIsNone(item.proposed_brief)
        # Revision entry for the apply with accepted_by.
        self.assertEqual(len(item.revisions), 3)
        self.assertEqual(item.revisions[2]["rev"], 2)
        self.assertEqual(item.revisions[2]["proposed_by"], WORKER)
        self.assertEqual(item.revisions[2]["accepted_by"], REVIEWER)

    def test_apply_without_a_pending_proposal_is_refused(self):
        self.ok(self.human("work", "add", "Design the API", "--to", WORKER,
                           "--target", "HTTP API for pricing"))
        code, payload, err = self.reviewer("work", "brief", "W-1", "--apply")
        self.assertEqual(code, 0, "emit returns 0 even for error payloads")
        self.assertEqual(payload.get("code"), "no_proposal")
        item = W.load(self.ts.team)["W-1"]
        self.assertEqual(item.brief["target"], "HTTP API for pricing")

    def test_brief_show_displays_revision_history(self):
        self.ok(self.human("work", "add", "Design the API", "--to", WORKER,
                           "--target", "HTTP API for pricing", "--acceptance", "tests pass"))
        self.ok(self.worker("work", "brief", "W-1", "--propose",
                            "--target", "REST API for pricing"))
        self.ok(self.reviewer("work", "brief", "W-1", "--apply"))
        payload = self.ok(self.human("work", "brief", "W-1"))
        self.assertEqual(payload["rev"], 2)
        rev_text = json.dumps(payload["revisions"])
        self.assertIn(WORKER, rev_text)
        self.assertIn(REVIEWER, rev_text)

    def test_revise_then_repropose_creates_new_revision_entry(self):
        self.ok(self.human("work", "add", "Design the API", "--to", WORKER,
                           "--target", "HTTP API for pricing"))
        self.ok(self.worker("work", "brief", "W-1", "--propose",
                            "--target", "REST API for pricing"))
        self.ok(self.reviewer("work", "brief", "W-1", "--apply"))
        # Member proposes another revision.
        self.ok(self.worker("work", "brief", "W-1", "--propose",
                            "--target", "GraphQL API for pricing"))
        item = W.load(self.ts.team)["W-1"]
        self.assertEqual(item.rev, 3)
        self.assertEqual(len(item.revisions), 4)
        self.assertEqual(item.revisions[3]["rev"], 3)
        self.assertEqual(item.revisions[3]["proposed_by"], WORKER)
        self.assertIsNone(item.revisions[3]["accepted_by"])
        # Live brief still reflects the applied revision.
        self.assertEqual(item.brief["target"], "REST API for pricing")
        # proposed_brief holds the new proposal.
        self.assertEqual(item.proposed_brief["target"], "GraphQL API for pricing")


if __name__ == "__main__":
    unittest.main()


class ReviewRouting(Rig):
    """Nothing waits on the operator: an item that names the operator also names the manager.

    A review slot only the operator can fill is a review that never happens: the
    operator is not in the team's loop, so the verdict has to have an agent who can
    give it. The manager is named alongside the operator, which is enough -- a named
    reviewer may review, so the manager needs no operator grant to give the verdict.
    """

    def _make_manager(self):
        doc = store.read_json(self.ts.team.team_json)
        for m in doc["members"]:
            if m["name"] == REVIEWER:
                m["manager"] = True
        store.write_json(self.ts.team.team_json, doc)

    def test_an_item_that_names_the_operator_also_names_the_manager(self):
        self._make_manager()
        self.ok(self.human("work", "add", "Needs a verdict", "--to", WORKER, "--review-by", "human", "--quick"))
        item = self.ok(self.human("work", "show", "W-1"))["work"]
        self.assertIn("human", item["review_by"])
        self.assertIn(REVIEWER, item["review_by"], "the verdict has an agent who can give it")

    def test_the_manager_may_give_the_verdict_with_no_operator_grant(self):
        self._make_manager()
        self.ok(self.human("work", "add", "Needs a verdict", "--to", WORKER, "--review-by", "human", "--quick"))
        self.ok(self.worker("work", "claim", "W-1"))
        self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "Done."))
        # the manager is a named reviewer, so it may give the verdict itself
        item = self.ok(self.reviewer("work", "review", "W-1", "--approve"))["work"]
        self.assertEqual(item["status"], "done")
        self.assertEqual([r["by"] for r in item["reviews"]], [REVIEWER])

    def test_a_plain_member_still_cannot_review(self):
        """Naming the manager does not make everyone a reviewer."""
        self._make_manager()
        self.ok(self.human("work", "add", "Needs a verdict", "--to", WORKER, "--review-by", "human", "--quick"))
        self.ok(self.worker("work", "claim", "W-1"))
        self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "Done."))
        code, _payload, err = self.worker("work", "review", "W-1", "--approve")
        self.assertEqual((code, err["code"]), (1, "author_mismatch"))

class VerdictRouting(Rig):
    """The review request never waits on the operator.

    When an item settles, the request for a verdict is addressed to the seat that
    can give it: the manager, or the lead when the manager owns the item. The
    operator is told the item settled, but is not the addressee of a review that
    may never come to.
    """

    def _roles(self, manager=None, lead=None):
        doc = store.read_json(self.ts.team.team_json)
        for m in doc["members"]:
            if m["name"] == REVIEWER and manager:
                m["manager"] = True
            if m["name"] == WORKER and lead:
                m["role"] = "lead"
        store.write_json(self.ts.team.team_json, doc)

    def _review_request(self, work_id="W-1"):
        posts = [p for p in self.posts_about(work_id) if p.get("work", {}).get("op") == "review_requested"]
        return posts[-1] if posts else None

    def test_the_review_request_goes_to_the_manager_not_the_operator(self):
        self._roles(manager=True)
        self.ok(self.human("work", "add", "Needs a verdict", "--to", WORKER, "--review-by", "human", "--quick"))
        self.ok(self.worker("work", "claim", "W-1"))
        self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "Done."))
        request = self._review_request()
        self.assertIsNotNone(request)
        self.assertEqual(request["to"], [REVIEWER])
        self.assertNotIn("human", request["to"])

    def test_an_item_the_manager_owns_gets_its_verdict_from_the_lead(self):
        # The manager owns the item, so the verdict is the lead's: a seat never
        # reviews its own work.
        self._roles(manager=True, lead=True)
        self.ok(self.human("work", "add", "Needs a verdict", "--to", REVIEWER, "--review-by", "human", "--quick"))
        self.ok(self.reviewer("work", "claim", "W-1"))
        self.ok(self.reviewer("work", "done", "W-1", "--outcome", "succeeded", "--summary", "Done."))
        request = self._review_request()
        self.assertIsNotNone(request)
        self.assertEqual(request["to"], [WORKER])

    def test_the_operator_still_learns_the_item_settled(self):
        """Not being the addressee of the review does not mean being left out."""
        self._roles(manager=True)
        self.ok(self.human("work", "add", "Needs a verdict", "--to", WORKER, "--review-by", "human", "--quick"))
        self.ok(self.worker("work", "claim", "W-1"))
        self.ok(self.worker("work", "done", "W-1", "--outcome", "succeeded", "--summary", "Done."))
        settled = [p for p in self.posts_about("W-1") if p.get("work", {}).get("op") == "settle"]
        self.assertTrue(settled)
        self.assertIn("human", settled[-1]["to"])


class ReassignmentKeepsReviewable(Rig):
    """Handing an item to its own reviewer would leave the work with nobody.

    A seat never reviews its own work, so an item whose owner becomes its
    reviewer needs a seat that can give the verdict.
    """

    def _roles(self):
        doc = store.read_json(self.ts.team.team_json)
        for m in doc["members"]:
            if m["name"] == REVIEWER:
                m["manager"] = True
            if m["name"] == WORKER:
                m["role"] = "lead"
        store.write_json(self.ts.team.team_json, doc)

    def test_assigning_to_the_reviewer_moves_the_verdict_to_the_lead(self):
        self._roles()
        self.ok(self.human("work", "add", "Needs a verdict", "--to", WORKER, "--review-by", REVIEWER, "--quick"))
        item = self.ok(self.human("work", "assign", "W-1", REVIEWER))["work"]
        self.assertEqual(item["owner"], REVIEWER)
        self.assertNotIn(REVIEWER, item["review_by"], "the owner cannot review its own work")
        self.assertEqual(item["review_by"], [WORKER], "the lead is the seat that can give the verdict")

    def test_the_verdict_is_reviewable_after_the_reassignment(self):
        self._roles()
        self.ok(self.human("work", "add", "Needs a verdict", "--to", WORKER, "--review-by", REVIEWER, "--quick"))
        self.ok(self.human("work", "assign", "W-1", REVIEWER))
        self.ok(self.reviewer("work", "claim", "W-1"))
        self.ok(self.reviewer("work", "done", "W-1", "--outcome", "succeeded", "--summary", "Done."))
        # the lead is the named reviewer now, so it may give the verdict
        item = self.ok(self.worker("work", "review", "W-1", "--approve"))["work"]
        self.assertEqual(item["status"], "done")

    def test_an_item_with_no_reviewer_still_settles_on_its_own(self):
        """The rule only adds a reviewer when one was named and became unusable."""
        self._roles()
        self.ok(self.human("work", "add", "No reviewer", "--to", WORKER, "--quick"))
        item = self.ok(self.human("work", "assign", "W-1", REVIEWER))["work"]
        self.assertEqual(item["review_by"], [])
class BackendAssignerCli(Rig):
    """``work backend --assigner`` wires the daemon contract and reports it."""

    def test_both_stores_a_grace_window_and_reports_it(self):
        payload = self.ok(self.human("work", "backend", "--assigner", "both",
                                     "--fallback-after", "45"))
        self.assertEqual(payload["assigner"], "both")
        self.assertEqual(payload["fallback_after"], 45)
        shown = self.ok(self.human("work", "backend"))
        self.assertEqual(shown["assigner"], "both")
        self.assertEqual(shown["fallback_after"], 45)

    def test_a_grace_window_requires_the_both_assigner(self):
        code, _payload, err = self.human("work", "backend", "--fallback-after", "45")
        self.assertNotEqual(code, 0)
        self.assertIn("both", str(err))

    def test_switching_away_from_both_drops_the_grace_window(self):
        self.ok(self.human("work", "backend", "--assigner", "both", "--fallback-after", "45"))
        payload = self.ok(self.human("work", "backend", "--assigner", "manager"))
        self.assertEqual(payload["assigner"], "manager")
        self.assertIsNone(payload["fallback_after"])
        doc = store.read_json(self.ts.team.team_json)
        self.assertNotIn("fallback_after", (doc.get("config") or {}).get("work") or {})


class AdversarialReviewDeliberation(Rig):
    """W-55: typed deliberation moves, challenge-aware review gate, --overrule, --answers."""

    def _setup_adversarial_item(self):
        """Create an item with adversarial review and return its ID."""
        # Add more agent members for adversarial panel (need at least 2)
        doc = store.read_json(self.ts.team.team_json)
        # Add two more agent members
        extra_members = [
            {
                "name": "alpha-security", "role": "security", "kind": "codex", "terminal_id": "term_sec",
                "pane_id": "w2:p3", "workspace_id": "w2", "tab_id": "w2:t1", "label": "team:alpha/security",
                "cwd": "/tmp/work", "managed": False, "session": None, "status": "active", "generation": 1,
                "delivery": "nudge", "joined_at": "2026-09-04T10:00:00Z", "last_seen_at": None,
                "briefed_at": None, "briefing_seq": None, "charter_seq_acked": None, "brief": None,
            },
            {
                "name": "alpha-performance", "role": "performance", "kind": "claude", "terminal_id": "term_perf",
                "pane_id": "w2:p4", "workspace_id": "w2", "tab_id": "w2:t1", "label": "team:alpha/performance",
                "cwd": "/tmp/work", "managed": False, "session": None, "status": "active", "generation": 1,
                "delivery": "nudge", "joined_at": "2026-09-04T10:00:00Z", "last_seen_at": None,
                "briefed_at": None, "briefing_seq": None, "charter_seq_acked": None, "brief": None,
            },
        ]
        doc["members"].extend(extra_members)
        # Make reviewer a lead so they can act as chair
        for m in doc["members"]:
            if m["name"] == REVIEWER:
                m["role"] = "lead"
                m["manager"] = True
        store.write_json(self.ts.team.team_json, doc)
        # Add item with adversarial review (use "auto" to pick available agents)
        payload = self.ok(self.human("work", "add", "Test adversarial", "--to", WORKER,
                                      "--review-by", "adversarial:auto", "--quick"))
        return payload["work"]["id"]

    def test_deliberation_moves_are_recorded(self):
        """challenge, evidence, counter, concede, disposition moves are appended to deliberations."""
        item_id = self._setup_adversarial_item()
        # Start adversarial review (reviewer does this)
        self.ok(self.reviewer("work", "review", item_id))
        # Panel member (reviewer) posts a challenge
        payload = self.ok(self.reviewer("work", "deliberate", item_id, "--move", "challenge",
                                        "--text", "Missing error handling"))
        self.assertEqual(payload["move"], "challenge")
        # The payload includes move type
        self.assertEqual(payload["move"], "challenge")
        # Panel member posts evidence
        payload = self.ok(self.reviewer("work", "deliberate", item_id, "--move", "evidence",
                                        "--text", "See line 42", "--in-response-to", "1"))
        self.assertEqual(payload["move"], "evidence")
        self.assertEqual(payload["in_response_to"], 1)
        # Panel member posts counter
        payload = self.ok(self.reviewer("work", "deliberate", item_id, "--move", "counter",
                                        "--text", "Error handling is in middleware", "--in-response-to", "1"))
        self.assertEqual(payload["move"], "counter")
        # Chair posts disposition: sustained
        payload = self.ok(self.reviewer("work", "deliberate", item_id, "--move", "disposition",
                                        "--text", "Challenge stands", "--in-response-to", "1",
                                        "--disposition", "sustained"))
        self.assertEqual(payload["move"], "disposition")
        self.assertEqual(payload["disposition"], "sustained")
        # Verify all moves are in deliberations
        item = self.ok(self.human("work", "show", item_id))["work"]
        deliberations = item.get("deliberations", [])
        self.assertEqual(len(deliberations), 4)
        moves = [d["move"] for d in deliberations]
        self.assertEqual(moves, ["challenge", "evidence", "counter", "disposition"])

    def test_sustained_disposition_keeps_challenge_blocking(self):
        """A 'sustained' disposition means the challenge stands - it still blocks approval."""
        item_id = self._setup_adversarial_item()
        self.ok(self.reviewer("work", "review", item_id))
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "challenge",
                              "--text", "Needs tests"))
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "disposition",
                              "--text", "Sustained", "--in-response-to", "1",
                              "--disposition", "sustained"))
        # Challenge should still block
        item = self.ok(self.human("work", "show", item_id))["work"]
        challenges = item.get("challenges", [])
        self.assertEqual(len(challenges), 1)
        self.assertEqual(challenges[0]["status"], "sustained")
        self.assertEqual(challenges[0]["disposition"], "sustained")
        # has_open_blocking_challenges should return True
        items = W.load(self.ts.team)
        self.assertTrue(W.has_open_blocking_challenges(items[item_id]))
        # Approval should be blocked
        code, _, err = self.reviewer("work", "review", item_id, "--approve")
        self.assertNotEqual(code, 0)
        self.assertIn("challenge", str(err).lower())

    def test_overruled_disposition_clears_challenge(self):
        """An 'overruled' disposition clears the challenge - approval proceeds."""
        item_id = self._setup_adversarial_item()
        self.ok(self.reviewer("work", "review", item_id))
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "challenge",
                              "--text", "Needs docs"))
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "disposition",
                              "--text", "Overruled - docs exist", "--in-response-to", "1",
                              "--disposition", "overruled"))
        # Challenge should be cleared
        item = self.ok(self.human("work", "show", item_id))["work"]
        challenges = item.get("challenges", [])
        self.assertEqual(challenges[0]["status"], "disposed")
        self.assertEqual(challenges[0]["disposition"], "overruled")
        # has_open_blocking_challenges should return False
        items = W.load(self.ts.team)
        self.assertFalse(W.has_open_blocking_challenges(items[item_id]))
        # Approval should succeed (reviewer is lead so can overrule if needed, but here no open challenges)
        payload = self.ok(self.reviewer("work", "review", item_id, "--approve"))
        self.assertEqual(payload["work"]["status"], "done")

    def test_withdrawn_disposition_clears_challenge(self):
        """A 'withdrawn' disposition (concede) clears the challenge."""
        item_id = self._setup_adversarial_item()
        self.ok(self.reviewer("work", "review", item_id))
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "challenge",
                              "--text", "Needs refactor"))
        # Concede the challenge
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "concede",
                              "--text", "You're right, I'll fix it", "--in-response-to", "1"))
        item = self.ok(self.human("work", "show", item_id))["work"]
        challenges = item.get("challenges", [])
        self.assertEqual(challenges[0]["status"], "conceded")
        self.assertEqual(challenges[0]["disposition"], "withdrawn")
        items = W.load(self.ts.team)
        self.assertFalse(W.has_open_blocking_challenges(items[item_id]))

    def test_evidence_answer_does_not_clear_the_challenge(self):
        """W-55 D3: an evidence move ANSWERS a challenge; it does not clear it.

        The party a challenge was raised against must not be able to clear its
        own challenge by asserting evidence. ``answered`` is a
        pending-acceptance state that still blocks; a chair or the challenger
        must dispose of it (design A1: an applied revision closes what it
        answers, in the same act).
        """
        item_id = self._setup_adversarial_item()
        self.ok(self.reviewer("work", "review", item_id))
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "challenge",
                              "--text", "Needs validation"))
        # Answer with evidence
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "evidence",
                              "--text", "Validation added in v2", "--in-response-to", "1"))
        item = self.ok(self.human("work", "show", item_id))["work"]
        challenges = item.get("challenges", [])
        self.assertEqual(challenges[0]["status"], "answered")
        # No disposition was recorded: answering is not accepting.
        self.assertIsNone(challenges[0]["disposition"])
        items = W.load(self.ts.team)
        self.assertTrue(W.has_open_blocking_challenges(items[item_id]),
                        "an answered challenge still blocks until it is accepted")
        # Approval is still refused.
        code, _, err = self.reviewer("work", "review", item_id, "--approve")
        self.assertNotEqual(code, 0)
        self.assertIn("challenge", str(err).lower())
        # A disposition by the chair then clears it, and approval proceeds.
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "disposition",
                              "--text", "Answer accepted", "--in-response-to", "1",
                              "--disposition", "accepted"))
        items = W.load(self.ts.team)
        self.assertFalse(W.has_open_blocking_challenges(items[item_id]))
        payload = self.ok(self.reviewer("work", "review", item_id, "--approve"))
        self.assertEqual(payload["work"]["status"], "done")

    def test_sustained_challenge_can_be_redispositioned(self):
        """W-55 D1b: an upheld challenge must not be a permanent dead end.

        The disposition arm matched only ``status == "open"``, so once a
        challenge was ``sustained`` a second disposition matched nothing, did
        nothing, and reported success. With sustained now blocking, that trap
        would jam the row forever.
        """
        item_id = self._setup_adversarial_item()
        self.ok(self.reviewer("work", "review", item_id))
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "challenge",
                              "--text", "Needs tests"))
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "disposition",
                              "--text", "Sustained", "--in-response-to", "1",
                              "--disposition", "sustained"))
        items = W.load(self.ts.team)
        self.assertTrue(W.has_open_blocking_challenges(items[item_id]))

        # Re-disposition: the appeal succeeds and the challenge clears.
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "disposition",
                              "--text", "Overturned on appeal", "--in-response-to", "1",
                              "--disposition", "overruled"))
        item = self.ok(self.human("work", "show", item_id))["work"]
        self.assertEqual(item["challenges"][0]["status"], "disposed")
        self.assertEqual(item["challenges"][0]["disposition"], "overruled")
        items = W.load(self.ts.team)
        self.assertFalse(W.has_open_blocking_challenges(items[item_id]),
                         "the second disposition must actually take effect")

    def test_a_disposition_must_name_a_real_outcome(self):
        """A typo in --disposition must be refused, not silently do nothing."""
        item_id = self._setup_adversarial_item()
        self.ok(self.reviewer("work", "review", item_id))
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "challenge",
                              "--text", "Needs docs"))
        code, _, err = self.reviewer("work", "deliberate", item_id, "--move", "disposition",
                                     "--text", "typo", "--in-response-to", "1",
                                     "--disposition", "sustaned")
        self.assertNotEqual(code, 0)
        self.assertIn("disposition", str(err).lower())

    def test_overrule_requires_operator_or_lead(self):
        """--overrule on review is refused for non-operator, non-lead reviewers."""
        item_id = self._setup_adversarial_item()
        # Make reviewer NOT a lead, just a regular member
        doc = store.read_json(self.ts.team.team_json)
        for m in doc["members"]:
            if m["name"] == REVIEWER:
                m.pop("role", None)
                m["manager"] = False
        store.write_json(self.ts.team.team_json, doc)
        self.ok(self.reviewer("work", "review", item_id))
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "challenge",
                              "--text", "Blocker"))
        # Reviewer tries to overrule - should fail
        code, _, err = self.reviewer("work", "review", item_id, "--approve", "--overrule")
        self.assertNotEqual(code, 0)
        self.assertIn("operator or lead", str(err))

    def test_lead_can_overrule(self):
        """A lead can overrule open challenges."""
        item_id = self._setup_adversarial_item()  # reviewer is lead
        self.ok(self.reviewer("work", "review", item_id))
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "challenge",
                              "--text", "Blocker"))
        # Lead overrules - should succeed
        payload = self.ok(self.reviewer("work", "review", item_id, "--approve", "--overrule"))
        self.assertEqual(payload["work"]["status"], "done")
        # overruled is in the board post meta; verify item is approved despite challenge
        self.assertEqual(payload["work"]["status"], "done")

    def test_brief_apply_answers_closes_challenges(self):
        """work brief --apply --answers closes what it answers (design A1)."""
        item_id = self._setup_adversarial_item()
        self.ok(self.reviewer("work", "review", item_id))
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "challenge",
                              "--text", "Needs more detail"))
        # Member proposes brief revision
        self.ok(self.worker("work", "brief", item_id, "--propose",
                            "--target", "Updated target", "--deliverable", "Updated deliverable"))
        # Manager applies with --answers
        payload = self.ok(self.reviewer("work", "brief", item_id, "--apply",
                                        "--answers", "1:Added detail in section 3"))
        self.assertEqual(payload["rev"], 2)
        # A1: the applied revision disposed of the challenge it answered.
        item = self.ok(self.human("work", "show", item_id))["work"]
        challenges = item.get("challenges", [])
        self.assertEqual(challenges[0]["status"], "disposed")
        self.assertEqual(challenges[0]["disposition"], "accepted",
                         "an applied revision records an accepted disposition")
        # ...and the gate is actually cleared by that act.
        items = W.load(self.ts.team)
        self.assertFalse(W.has_open_blocking_challenges(items[item_id]))

    def test_brief_apply_without_answers_is_refused_while_a_challenge_is_open(self):
        """The other half of A1: --apply may not simply walk past an open challenge.

        ``test_brief_apply_answers_closes_challenges`` only exercises the
        answered path, so ``remaining_open`` is always empty there and the
        refusal at the end of ``_brief_apply`` never runs. Neutralising that
        refusal left every apply test green: the gate existed but nothing
        required it to fire. This is the case that requires it.
        """
        item_id = self._setup_adversarial_item()
        self.ok(self.reviewer("work", "review", item_id))
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "challenge",
                              "--text", "Needs more detail"))
        self.ok(self.worker("work", "brief", item_id, "--propose",
                            "--target", "Updated target", "--deliverable", "Updated deliverable"))
        # Apply with NO --answers and no --overrule: the challenge still stands.
        code, _payload, err = self.reviewer("work", "brief", item_id, "--apply")
        self.assertNotEqual(code, 0, "an unanswered open challenge must block --apply")
        self.assertIn("work_challenges_open", str(err))
        # Not cosmetic: the revision must not have landed.
        item = self.ok(self.human("work", "show", item_id))["work"]
        self.assertEqual(item.get("rev", 1), 1, "a refused apply must not bump the revision")
        self.assertIn(item["challenges"][0]["status"], W.BLOCKING_CHALLENGE_STATUSES)

    def test_brief_apply_overrule_requires_authority(self):
        """work brief --apply --overrule requires operator or lead."""
        item_id = self._setup_adversarial_item()
        self.ok(self.reviewer("work", "review", item_id))
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "challenge",
                              "--text", "Blocker"))
        self.ok(self.worker("work", "brief", item_id, "--propose",
                            "--target", "Updated", "--deliverable", "Updated"))
        # Worker (not lead) tries to overrule - should fail
        code, _, err = self.worker("work", "brief", item_id, "--apply", "--overrule")
        self.assertNotEqual(code, 0)
        self.assertIn("operator or lead", str(err))

    def test_brief_apply_overrule_works_for_lead(self):
        """A lead can overrule on brief apply."""
        item_id = self._setup_adversarial_item()  # reviewer is lead
        self.ok(self.reviewer("work", "review", item_id))
        self.ok(self.reviewer("work", "deliberate", item_id, "--move", "challenge",
                              "--text", "Blocker"))
        self.ok(self.worker("work", "brief", item_id, "--propose",
                            "--target", "Updated", "--deliverable", "Updated"))
        # Lead applies with overrule
        payload = self.ok(self.reviewer("work", "brief", item_id, "--apply", "--overrule", "--note", "Timeboxed"))
        self.assertEqual(payload["rev"], 2)
        self.assertTrue(payload.get("overruled", False))
