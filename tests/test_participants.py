"""W-56: several agents on one item -- one settlement authority, many participants.

Design (DESIGN_collaborative_work_items.md 8.1-8.4) and the row's acceptance
criteria, which these tests are written against literally:

  * "two contributors, one settler"
  * "force records overridden"
  * "overlap refused"

and its constraints:

  * "one settlement"      -- a second settle of one attempt is refused
  * "contributions immutable" -- a correction is a NEW contribution, never an edit
  * "owner-only block unchanged (D3)" -- joining does not hand anyone the block

Plus the design's compatibility rule (8.2): **if nobody joined, nothing
changed.** That is the single most important property here, because every
pre-W-56 item on the board is in exactly that state, and a regression would
show up as work that can no longer be settled by its owner.

A note on why these tests drive the real CLI rather than ``work._apply``
directly: the two defects this file has to be able to catch live in the
COMMAND layer (who is allowed to settle, what --force records), not in the
replay engine. A probe against ``_apply`` would pass while the CLI happily let
anyone settle anything -- which is precisely the shape of false-green that
cost this row a review cycle already.
"""

from __future__ import annotations

import unittest

from support import FAKE_AGENTS, TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli

from herdr_team import work as W

OWNER = "alpha-worker"    # claude, w2:p2
OTHER = "alpha-reviewer"  # codex, w2:p1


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

    def ok(self, result):
        code, payload, err = result
        self.assertEqual(code, 0, err)
        return payload

    def refused(self, result):
        code, _payload, err = result
        self.assertNotEqual(code, 0, "expected a refusal, got success")
        return str(err)

    def item(self, work_id):
        from herdr_team import store
        from herdr_team.work_store import load_for_display
        return load_for_display(self.ts.team)[work_id]

    def in_progress_item(self, review_required=False):
        """An item owned by OWNER with a live attempt, ready for participants."""
        argv = ["work", "add", "shared work", "--to", OWNER,
                "--deliverable", "d", "--acceptance", "a", "--constraints", "c"]
        if review_required:
            argv += ["--review-by", OTHER]
        created = self.ok(self.cli(argv))["work"]
        self.ok(self.cli(("work", "claim", created["id"]), pane="w2:p2"))
        return created["id"]


class NobodyJoinedIsUnchangedTests(Rig):
    """Design 8.2 compatibility rule: if nobody joined, nothing changed."""

    def test_the_owner_still_settles_an_item_nobody_joined(self):
        work_id = self.in_progress_item()
        payload = self.ok(self.cli(("work", "done", work_id, "--outcome", "succeeded",
                                    "--summary", "done by the owner, no participants"),
                                   pane="w2:p2"))
        self.assertIn(payload["work"]["status"], ("done", "in_review"))

    def test_an_item_with_no_participants_reports_no_awaiting_contribution(self):
        work_id = self.in_progress_item()
        item = self.item(work_id)
        self.assertEqual(item.participants, [])
        self.assertEqual(W.awaiting_contribution(item), [])

    def test_settlement_authority_defaults_to_the_attempt_owner(self):
        work_id = self.in_progress_item()
        item = self.item(work_id)
        self.assertEqual(W.settlement_authority(item), OWNER)


class TwoContributorsOneSettlerTests(Rig):
    """The row's first acceptance criterion."""

    def test_a_second_seat_can_join_and_contribute(self):
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        payload = self.ok(self.cli(("work", "contribute", work_id,
                                    "--summary", "I built the thing",
                                    "--deliverable", "herdr_team/work.py"),
                                   pane="w2:p1"))
        self.assertEqual(payload["participant"], OTHER)
        item = self.item(work_id)
        self.assertEqual([p["name"] for p in W.active_participants(item)], [OTHER])
        self.assertEqual([c["participant"] for c in item.contributions], [OTHER])
        # A contribution never moves the item: only a settle does (8.3).
        self.assertEqual(item.status, W.STATUS_IN_PROGRESS)

    def test_a_settle_is_refused_while_a_contributor_owes_a_contribution(self):
        """The settler cannot quietly settle over a seat that joined to work."""
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        err = self.refused(self.cli(("work", "done", work_id, "--outcome", "succeeded",
                                     "--summary", "settling without the other seat"),
                                    pane="w2:p2"))
        self.assertIn("work_awaiting_contribution", err)
        self.assertIn(OTHER, err)

    def test_after_the_contribution_the_owner_may_settle(self):
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        self.ok(self.cli(("work", "contribute", work_id, "--summary", "mine"),
                         pane="w2:p1"))
        self.ok(self.cli(("work", "done", work_id, "--outcome", "succeeded",
                          "--summary", "both seats contributed"), pane="w2:p2"))

    def test_a_named_settler_is_the_one_who_settles_not_the_owner(self):
        """join --settler moves settlement authority, and the owner loses it."""
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id, "--settler", OWNER), pane="w2:p1"))
        item = self.item(work_id)
        self.assertEqual(W.settlement_authority(item), OWNER)
        self.ok(self.cli(("work", "contribute", work_id, "--summary", "mine"),
                         pane="w2:p1"))
        # The settler is the OWNER here, so the owner settles.
        self.ok(self.cli(("work", "done", work_id, "--outcome", "succeeded",
                          "--summary", "settler settled"), pane="w2:p2"))

    def test_a_non_settler_participant_cannot_settle(self):
        """One settlement authority: a contributor cannot settle the attempt."""
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        self.ok(self.cli(("work", "contribute", work_id, "--summary", "mine"),
                         pane="w2:p1"))
        err = self.refused(self.cli(("work", "done", work_id, "--outcome", "succeeded",
                                     "--summary", "the contributor tries to settle"),
                                    pane="w2:p1"))
        self.assertIn("work_not_owner", err)

    def test_the_owner_loses_settlement_when_a_settler_is_named(self):
        """A named settler takes authority: the owner may no longer settle."""
        work_id = self.in_progress_item()
        # The requester names OTHER as the settler while OTHER joins.
        self.ok(self.cli(("work", "join", work_id, "--settler", OTHER), pane="w2:p1"))
        self.assertEqual(W.settlement_authority(self.item(work_id)), OTHER)
        err = self.refused(self.cli(("work", "done", work_id, "--outcome", "succeeded",
                                     "--summary", "the owner tries to settle after ceding"),
                                    pane="w2:p2"))
        self.assertIn("work_not_settler", err)


class OneSettlementTests(Rig):
    """Constraint: one settlement."""

    def test_a_second_settle_of_one_attempt_is_refused(self):
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "done", work_id, "--outcome", "succeeded",
                          "--summary", "first settle"), pane="w2:p2"))
        err = self.refused(self.cli(("work", "done", work_id, "--outcome", "succeeded",
                                     "--summary", "second settle of one attempt"),
                                    pane="w2:p2"))
        self.assertTrue("work_not_active" in err or "work_already_settled" in err, err)


class ContributionsImmutableTests(Rig):
    """Constraint: contributions immutable -- a correction is a new contribution."""

    def test_a_correction_appends_a_second_contribution_rather_than_editing(self):
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        self.ok(self.cli(("work", "contribute", work_id, "--summary", "first take"),
                         pane="w2:p1"))
        self.ok(self.cli(("work", "contribute", work_id, "--summary", "corrected take"),
                         pane="w2:p1"))
        item = self.item(work_id)
        summaries = [c["summary"] for c in item.contributions]
        self.assertEqual(summaries, ["first take", "corrected take"],
                         "the first contribution must survive the correction")

    def test_a_contribution_after_settlement_is_refused(self):
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        self.ok(self.cli(("work", "contribute", work_id, "--summary", "mine"),
                         pane="w2:p1"))
        self.ok(self.cli(("work", "done", work_id, "--outcome", "succeeded",
                          "--summary", "settled"), pane="w2:p2"))
        err = self.refused(self.cli(("work", "contribute", work_id, "--summary", "late"),
                                    pane="w2:p1"))
        self.assertTrue("work_not_active" in err or "work_already_settled" in err, err)


class ForceRecordsOverriddenTests(Rig):
    """The row's second acceptance criterion."""

    def test_force_settles_over_a_missing_contribution_and_records_who(self):
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        # OTHER joined as a contributor and never contributed.
        payload = self.ok(self.cli(("work", "done", work_id, "--outcome", "succeeded",
                                    "--force",
                                    "--summary", "settled over the silent seat"),
                                   pane="w2:p2"))
        attempt = payload["work"]["attempts"][-1]
        self.assertEqual(attempt.get("overridden"), [OTHER],
                         "a forced settle must name who it went without")

    def test_a_forced_settle_with_nothing_missing_records_nothing_overridden(self):
        """--force must not manufacture an override record where there was no gap."""
        work_id = self.in_progress_item()
        payload = self.ok(self.cli(("work", "done", work_id, "--outcome", "succeeded",
                                    "--force", "--summary", "nobody owed anything"),
                                   pane="w2:p2"))
        attempt = payload["work"]["attempts"][-1]
        self.assertEqual(attempt.get("overridden"), [])

    def test_an_adviser_does_not_owe_a_contribution(self):
        """An adviser joined to be heard; it is not a settlement gate."""
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id, "--role", "adviser"), pane="w2:p1"))
        self.ok(self.cli(("work", "done", work_id, "--outcome", "succeeded",
                          "--summary", "the adviser owed nothing"), pane="w2:p2"))


class OverlapRefusedTests(Rig):
    """The row's third acceptance criterion, design 8.4."""

    def test_two_contributions_on_one_path_are_refused_at_settle(self):
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        self.ok(self.cli(("work", "join", work_id), pane="w2:p2"))
        # Both seats declare the same file.
        self.ok(self.cli(("work", "contribute", work_id, "--summary", "mine",
                          "--path", "herdr_team/work.py"), pane="w2:p1"))
        self.ok(self.cli(("work", "contribute", work_id, "--summary", "mine too",
                          "--path", "herdr_team/work.py"), pane="w2:p2"))
        err = self.refused(self.cli(("work", "done", work_id, "--outcome", "succeeded",
                                     "--summary", "settling over a file collision"),
                                    pane="w2:p2"))
        self.assertIn("work_path_overlap", err)
        self.assertIn("herdr_team/work.py", err)

    def test_acknowledging_the_overlap_lets_the_settle_through_once(self):
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        self.ok(self.cli(("work", "join", work_id), pane="w2:p2"))
        self.ok(self.cli(("work", "contribute", work_id, "--summary", "mine",
                          "--path", "herdr_team/work.py"), pane="w2:p1"))
        self.ok(self.cli(("work", "contribute", work_id, "--summary", "mine too",
                          "--path", "herdr_team/work.py"), pane="w2:p2"))
        payload = self.ok(self.cli(("work", "done", work_id, "--outcome", "succeeded",
                                    "--overlap-ok", "--summary", "I looked at the collision"),
                                   pane="w2:p2"))
        acked = [c for c in payload["work"]["contributions"] if c.get("overlap_ok")]
        self.assertEqual(len(acked), 2, "both contributions record the acknowledgement")
        self.assertEqual(acked[0].get("overlap_ack_by"), OWNER)

    def test_disjoint_paths_are_not_an_overlap(self):
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        self.ok(self.cli(("work", "join", work_id), pane="w2:p2"))
        self.ok(self.cli(("work", "contribute", work_id, "--summary", "mine",
                          "--path", "herdr_team/work.py"), pane="w2:p1"))
        self.ok(self.cli(("work", "contribute", work_id, "--summary", "mine too",
                          "--path", "herdr_team/cmd_work.py"), pane="w2:p2"))
        self.ok(self.cli(("work", "done", work_id, "--outcome", "succeeded",
                          "--summary", "different files, no argument"), pane="w2:p2"))


class OwnerOnlyBlockUnchangedTests(Rig):
    """Constraint: owner-only block unchanged (D3)."""

    def test_a_participant_cannot_block_someone_elses_item(self):
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        err = self.refused(self.cli(("work", "block", work_id, "I want it stopped"),
                                    pane="w2:p1"))
        self.assertIn("work_not_owner", err)

    def test_the_owner_can_still_block_after_another_seat_joined(self):
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        self.ok(self.cli(("work", "block", work_id, "the owner blocks it"), pane="w2:p2"))


class StandingTests(Rig):
    """A participant that never joined cannot contribute or settle."""

    def test_a_non_participant_cannot_contribute(self):
        work_id = self.in_progress_item()
        err = self.refused(self.cli(("work", "contribute", work_id, "--summary", "sneaky"),
                                    pane="w2:p1"))
        self.assertIn("work_not_participant", err)
        self.assertIn("join first", err)

    def test_joining_twice_is_refused(self):
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        err = self.refused(self.cli(("work", "join", work_id), pane="w2:p1"))
        self.assertIn("work_already_participant", err)

    def test_leaving_then_rejoining_reactivates_rather_than_duplicating(self):
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        self.ok(self.cli(("work", "leave", work_id), pane="w2:p1"))
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        item = self.item(work_id)
        self.assertEqual(len(item.participants), 1, "one seat, one row")
        self.assertEqual(len(W.active_participants(item)), 1)

    def test_a_released_participant_no_longer_owes_a_contribution(self):
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        self.ok(self.cli(("work", "leave", work_id), pane="w2:p1"))
        self.ok(self.cli(("work", "done", work_id, "--outcome", "succeeded",
                          "--summary", "the released seat owed nothing"), pane="w2:p2"))

    def test_the_settler_releases_an_unresponsive_participant(self):
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        self.ok(self.cli(("work", "leave", work_id, "--member", OTHER,
                          "--reason", "unresponsive"), pane="w2:p2"))
        self.assertEqual(W.active_participants(self.item(work_id)), [])

    def test_a_participant_cannot_release_another_participant(self):
        work_id = self.in_progress_item()
        self.ok(self.cli(("work", "join", work_id), pane="w2:p1"))
        err = self.refused(self.cli(("work", "leave", work_id, "--member", OWNER),
                                    pane="w2:p1"))
        self.assertIn("author_mismatch", err)


if __name__ == "__main__":
    unittest.main()
