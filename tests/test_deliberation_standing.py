"""W-55 D5: only the challenger or the chair may dispose of / concede a challenge.

The defect
----------
The disposition and concede arms matched a challenge purely by id and status.
Nothing checked WHO the author was, so any panel member -- a bystander who
neither raised the challenge nor chairs the panel -- could clear a blocking
challenge by moving `disposition --disposition overruled` or by conceding
somebody else's challenge on their behalf.

That is the same consensus theatre W-55 D3 removed one layer down. D3 stopped
the CHALLENGED PARTY from clearing its own challenge with an evidence move.
D5 is the mirror: it stops an UNINVOLVED THIRD PARTY from clearing it. Either
gap makes the challenge gate decorative, because a blocking challenge is only a
gate while clearing it requires the standing that raised or chairs it.

The engine's ``concede`` arm has always carried the comment "Only the
challenger who raised it may concede it". No such check existed anywhere.
These tests are that check, and they are written so that removing it fails
them -- a green count from a test that cannot fail is what this row has
already been burned by.

Note on where the guard lives: ``work.validate`` documents that "Actor
authority is the caller's job", so the standing check belongs in
``cmd_work._deliberate`` beside the panel/chair resolution it depends on. The
tests therefore drive the real CLI, not ``work._apply``.
"""

from __future__ import annotations

import unittest

from support import FAKE_AGENTS, TempState, fake_agent
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli

from herdr_team import store
from herdr_team import work as W

WORKER = "alpha-worker"
REVIEWER = "alpha-reviewer"


def _agent(pane_id, terminal, kind, name):
    return fake_agent(pane_id, terminal, kind, name)


def _member(name, role, kind, terminal, pane):
    return {
        "name": name, "role": role, "kind": kind, "terminal_id": terminal,
        "pane_id": pane, "workspace_id": "w2", "tab_id": "w2:t1",
        "label": "team:alpha/" + role, "cwd": "/tmp/work", "managed": False,
        "session": None, "status": "active", "generation": 1,
        "delivery": "nudge", "joined_at": "2026-09-04T10:00:00Z",
        "last_seen_at": None, "briefed_at": None, "briefing_seq": None,
        "charter_seq_acked": None, "brief": None,
    }


class Rig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        # The panel seats must exist as live agents, not merely as roster rows:
        # identity is verified against the API's agent list, so a roster entry
        # with no agent behind it is an unverified pane and every move from it
        # is refused before it can even be judged for standing.
        self.extra_agents = [
            _agent("w2:p3", "term_sec", "codex", "alpha-security"),
            _agent("w2:p4", "term_perf", "claude", "alpha-bystander"),
        ]
        self.api = live_api(list(FAKE_AGENTS) + self.extra_agents)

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
        from herdr_team.work_store import load_for_display
        return load_for_display(self.ts.team)[work_id]

    def chair_and_bystander(self):
        """Seat a panel where REVIEWER chairs and BOTH others are members.

        The bystander must be a genuine panel member -- someone entitled to
        deliberate -- so that the only thing that can stop it clearing the
        challenge is the STANDING rule. If it were excluded from the panel, the
        refusal would come from the panel gate instead and these tests would
        pass without the D5 check existing at all.
        """
        doc = store.read_json(self.ts.team.team_json)
        doc["members"].extend([
            _member("alpha-security", "security", "codex", "term_sec", "w2:p3"),
            _member("alpha-bystander", "performance", "claude", "term_perf", "w2:p4"),
        ])
        for m in doc["members"]:
            if m["name"] == REVIEWER:
                m["role"] = "lead"
                m["manager"] = True
        store.write_json(self.ts.team.team_json, doc)

    def adversarial_item_in_review(self):
        """An in_review item whose panel has a challenge already raised."""
        self.chair_and_bystander()
        # An explicit role panel seats exactly the two non-chair members, so
        # alpha-security raises and alpha-bystander is a peer with standing to
        # deliberate but no standing to dispose.
        created = self.ok(self.cli(("work", "add", "adversarial subject", "--to", WORKER,
                                    "--review-by", "adversarial:security,performance",
                                    "--quick")))
        work_id = created["work"]["id"]
        self.ok(self.cli(("work", "claim", work_id), pane="w2:p2"))
        self.ok(self.cli(("work", "done", work_id, "--outcome", "succeeded",
                          "--summary", "ready for the panel"), pane="w2:p2"))
        # REVIEWER starts the adversarial session (moves the item to in_review).
        self.ok(self.cli(("work", "review", work_id, "--start"), pane="w2:p1"))
        # alpha-security raises the challenge.
        self.ok(self.cli(("work", "deliberate", work_id, "--move", "challenge",
                          "--text", "this does not hold up"), pane="w2:p3"))
        return work_id


class BystanderCannotDisposeTests(Rig):
    """D5: a third party may not clear a challenge it neither raised nor chairs."""

    def test_a_bystander_cannot_disposition_someone_elses_challenge(self):
        work_id = self.adversarial_item_in_review()
        err = self.refused(self.cli(("work", "deliberate", work_id, "--move", "disposition",
                                     "--text", "clearing it for them",
                                     "--in-response-to", "1", "--disposition", "overruled"),
                                    pane="w2:p4"))
        self.assertIn("work_no_standing", err)
        # The challenge must still block: the refusal is not cosmetic.
        challenge = self.item(work_id).challenges[0]
        self.assertIn(challenge["status"], W.BLOCKING_CHALLENGE_STATUSES)

    def test_a_bystander_cannot_concede_someone_elses_challenge(self):
        work_id = self.adversarial_item_in_review()
        err = self.refused(self.cli(("work", "deliberate", work_id, "--move", "concede",
                                     "--text", "I concede on their behalf",
                                     "--in-response-to", "1"),
                                    pane="w2:p4"))
        self.assertIn("work_no_standing", err)
        challenge = self.item(work_id).challenges[0]
        self.assertIn(challenge["status"], W.BLOCKING_CHALLENGE_STATUSES)

    def test_the_challenged_party_cannot_disposition_its_own_challenge(self):
        """The owner being challenged is not the challenger and not the chair."""
        work_id = self.adversarial_item_in_review()
        err = self.refused(self.cli(("work", "deliberate", work_id, "--move", "disposition",
                                     "--text", "overruling the case against me",
                                     "--in-response-to", "1", "--disposition", "overruled"),
                                    pane="w2:p2"))
        # The owner is not on the panel at all, so it is refused before standing.
        self.assertTrue("work_no_standing" in err or "author_mismatch" in err, err)


class StandingHoldersCanDisposeTests(Rig):
    """The two principals who DO hold standing."""

    def test_the_challenger_can_withdraw_its_own_challenge(self):
        work_id = self.adversarial_item_in_review()
        self.ok(self.cli(("work", "deliberate", work_id, "--move", "concede",
                          "--text", "on reflection I was wrong", "--in-response-to", "1"),
                         pane="w2:p3"))
        challenge = self.item(work_id).challenges[0]
        self.assertNotIn(challenge["status"], W.BLOCKING_CHALLENGE_STATUSES)

    def test_the_chair_can_disposition_a_challenge(self):
        work_id = self.adversarial_item_in_review()
        self.ok(self.cli(("work", "deliberate", work_id, "--move", "disposition",
                          "--text", "the challenge is sound",
                          "--in-response-to", "1", "--disposition", "sustained"),
                         pane="w2:p1"))
        challenge = self.item(work_id).challenges[0]
        self.assertEqual(challenge["status"], "sustained")
        self.assertIn(challenge["status"], W.BLOCKING_CHALLENGE_STATUSES,
                      "the chair sustaining a challenge must keep it blocking")

    def test_the_chair_can_overrule_a_challenge(self):
        work_id = self.adversarial_item_in_review()
        self.ok(self.cli(("work", "deliberate", work_id, "--move", "disposition",
                          "--text", "the challenge does not hold",
                          "--in-response-to", "1", "--disposition", "overruled"),
                         pane="w2:p1"))
        challenge = self.item(work_id).challenges[0]
        self.assertNotIn(challenge["status"], W.BLOCKING_CHALLENGE_STATUSES)


class StandingIsCheckedBeforeTheRecordTests(Rig):
    """A refused move must leave no trace in the deliberation log."""

    def test_a_refused_disposition_is_not_recorded(self):
        work_id = self.adversarial_item_in_review()
        before = len(self.item(work_id).deliberations)
        self.refused(self.cli(("work", "deliberate", work_id, "--move", "disposition",
                               "--text", "no standing here",
                               "--in-response-to", "1", "--disposition", "overruled"),
                              pane="w2:p4"))
        self.assertEqual(len(self.item(work_id).deliberations), before,
                         "a move refused for standing must not be appended")

    def test_an_unknown_challenge_id_is_refused_explicitly(self):
        work_id = self.adversarial_item_in_review()
        err = self.refused(self.cli(("work", "deliberate", work_id, "--move", "disposition",
                                     "--text", "pointing nowhere",
                                     "--in-response-to", "99", "--disposition", "overruled"),
                                    pane="w2:p1"))
        self.assertIn("work_no_such_challenge", err)


class AnOpenChallengeBlocksApprovalTests(Rig):
    """W-55 acceptance clause 1: an open blocking challenge blocks approval.

    ``test_challenge_disposition.py`` tests the PREDICATE
    (``has_open_blocking_challenges``). Nothing tested whether ``work review
    --approve`` actually REFUSES on it: neutralising the guard at
    ``cmd_work.py:1271`` left the whole challenge suite green, so the wire
    between the predicate and the CLI was unpinned. These are that wire.

    Both directions, because a guard that refuses everything would pass the
    first test alone.
    """

    def test_approving_over_an_open_challenge_is_refused(self):
        work_id = self.adversarial_item_in_review()
        err = self.refused(self.cli(("work", "review", work_id, "--approve",
                                     "--note", "looks fine to me"), pane="w2:p1"))
        self.assertIn("work_challenges_open", err)
        # Not cosmetic: the item must still be in review, not approved.
        self.assertEqual(self.item(work_id).status, W.STATUS_IN_REVIEW)

    def test_the_operator_may_overrule_and_the_overrule_is_recorded(self):
        """Acceptance clause 2: --overrule proceeds AND leaves a record."""
        work_id = self.adversarial_item_in_review()
        self.ok(self.cli(("work", "review", work_id, "--approve", "--overrule",
                          "--note", "merging anyway, tracked separately"), pane="w2:p1"))
        item = self.item(work_id)
        self.assertEqual(item.status, W.STATUS_DONE, "an overruled approval must still approve")
        # The overrule must be READABLE from the record, not just inferred from
        # a status change: a silent override is the thing --overrule must not be.
        reviews = getattr(item, "reviews", []) or []
        self.assertTrue(reviews, "the approval left no review record")
        self.assertIn("merging anyway", str(reviews[-1].get("note") or ""),
                      "the overrule reason must survive onto the review record")
        self.assertEqual(reviews[-1].get("verdict"), "approved")

    def test_a_plain_panel_member_may_not_overrule(self):
        """Overrule is an authority, not a flag: a panel peer cannot reach it."""
        work_id = self.adversarial_item_in_review()
        err = self.refused(self.cli(("work", "review", work_id, "--approve", "--overrule",
                                     "--note", "I'll just merge it"), pane="w2:p4"))
        self.assertTrue("author_mismatch" in err or "work_challenges_open" in err, err)


if __name__ == "__main__":
    unittest.main()
