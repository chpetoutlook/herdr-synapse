"""Co-managers (0.25): a team may name several members to coordinate it.

The roster has stored a boolean per member since 0.10; what changes here is that
the code stops assuming at most one of them is true. A team is coordinated
jointly: ``manager()`` still names a single seat for the surfaces that have room
for one (the first designated, in roster order), while every authority test asks
whether the author is *a* manager rather than *the* manager.
"""
from __future__ import annotations

import unittest

from support import FAKE_AGENTS, FAKE_MEMBERS, TempState, fake_agent
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli

from herdr_team import cmd_work, identity, links, roster, staffing, store
from herdr_team.errors import HerdrTeamError

REVIEWER = "alpha-reviewer"  # codex, w2:p1 -- the primary manager
WORKER = "alpha-worker"      # claude, w2:p2
COLEAD = "alpha-colead"      # codex, w3:p1 -- the co-manager

COLEAD_MEMBER = {
    "name": COLEAD, "role": "worker", "kind": "codex", "terminal_id": "term_c1",
    "pane_id": "w3:p1", "workspace_id": "w3", "tab_id": "w3:t1", "label": "team:alpha/colead",
    "cwd": "/tmp/work", "managed": False, "session": None, "status": "active", "generation": 1,
    "delivery": "nudge", "joined_at": "2026-09-04T10:00:00Z", "last_seen_at": None,
    "briefed_at": None, "briefing_seq": None, "charter_seq_acked": None, "brief": None,
}


def team_of(*flags):
    """A team whose members carry the given manager flags, in roster order."""
    members = [roster.Member(name="m{}".format(i), role="r", kind="claude",
                             terminal_id="t{}".format(i), manager=flag)
               for i, flag in enumerate(flags)]
    return roster.Team(team="alpha", socket="/s", state_dir="/d", created_at=None, members=members)


def author(name, terminal_id, generation=1, team="alpha"):
    return identity.Author(name, "codex", "cli", True, terminal_id=terminal_id,
                           team=team, generation=generation)


# --------------------------------------------------------------------------
# the model


class ModelTests(unittest.TestCase):
    def test_every_designated_member_is_a_manager_and_the_first_is_primary(self):
        team = team_of(True, False, True)
        self.assertEqual([m.name for m in team.managers()], ["m0", "m2"])
        self.assertEqual(team.manager().name, "m0", "the primary is the first designated one")
        self.assertTrue(team.is_manager("m2"))
        self.assertFalse(team.is_manager("m1"))

    def test_the_human_and_a_departed_member_are_never_managers(self):
        human = roster.Member(name="human", role="operator", kind="human", terminal_id=None, manager=True)
        gone = roster.Member(name="gone", role="r", kind="claude", terminal_id="t", manager=True, status="left")
        team = roster.Team(team="alpha", socket="/s", state_dir="/d", created_at=None,
                           members=[human, gone, roster.Member(name="m", role="r", kind="claude",
                                                               terminal_id="t1", manager=True)])
        self.assertEqual([m.name for m in team.managers()], ["m"])
        self.assertEqual(team.manager().name, "m")
        self.assertFalse(team.is_manager("human"))


# --------------------------------------------------------------------------
# the command


class Rig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState(members=[dict(m) for m in FAKE_MEMBERS] + [dict(COLEAD_MEMBER)])
        self.addCleanup(self.ts.cleanup)
        self.api = live_api(list(FAKE_AGENTS) + [fake_agent("w3:p1", "term_c1", "codex", COLEAD)])

    def cli(self, argv, pane=None):
        overrides = {"HERDR_PANE_ID": pane} if pane else {}
        return json_out(run_cli(["--json", "--team", "alpha"] + list(argv),
                                env_no_daemon(self.ts, **overrides), self.api))

    def human(self, *argv):
        return self.cli(argv)

    def reviewer(self, *argv):
        return self.cli(argv, pane="w2:p1")

    def worker(self, *argv):
        return self.cli(argv, pane="w2:p2")

    def colead(self, *argv):
        return self.cli(argv, pane="w3:p1")

    def ok(self, result):
        code, payload, err = result
        self.assertEqual(code, 0, err)
        return payload

    def members(self):
        return {m["name"]: m for m in store.read_json(self.ts.team.team_json)["members"]}

    def managers(self):
        return self.ok(self.human("manager"))["managers"]

    def records(self):
        return [r for r in store.BoardStore(self.ts.team).read() if r.get("event") == "manager_changed"]

    def posts(self):
        return store.BoardStore(self.ts.team).read()

    def two_managers(self):
        self.ok(self.human("manager", REVIEWER))
        self.ok(self.human("manager", "add", COLEAD))


class ManagerSet(Rig):
    def test_add_keeps_the_primary_and_appends_a_co_manager(self):
        self.ok(self.human("manager", REVIEWER))
        payload = self.ok(self.human("manager", "add", COLEAD))
        self.assertEqual((payload["added"], payload["managers"]), ([COLEAD], [REVIEWER, COLEAD]))
        self.assertTrue(self.members()[COLEAD]["manager"])
        shown = self.ok(self.human("manager"))
        self.assertEqual(shown["member"], REVIEWER, "the primary is still the first one")
        self.assertEqual(shown["managers"], [REVIEWER, COLEAD])
        self.assertEqual(self.managers(), [REVIEWER, COLEAD])

    def test_set_replaces_the_whole_set_and_still_means_exactly_one(self):
        self.two_managers()
        payload = self.ok(self.human("manager", "set", WORKER))
        self.assertEqual(payload["managers"], [WORKER])
        members = self.members()
        self.assertFalse(members[REVIEWER].get("manager"))
        self.assertFalse(members[COLEAD].get("manager"))

    def test_remove_drops_one_and_keeps_the_rest_then_clears(self):
        self.two_managers()
        payload = self.ok(self.human("manager", "remove", REVIEWER))
        self.assertEqual((payload["removed"], payload["managers"]), ([REVIEWER], [COLEAD]))
        self.assertEqual(self.managers(), [COLEAD], "the co-manager is the primary once the other is gone")
        payload = self.ok(self.human("manager", "remove", COLEAD))
        self.assertEqual((payload["removed"], payload["managers"]), ([COLEAD], []))
        self.assertEqual(self.managers(), [])
        self.assertFalse(any(m.get("manager") for m in self.members().values()))

    def test_clear_removes_every_manager_at_once(self):
        self.two_managers()
        payload = self.ok(self.human("manager", "--clear"))
        self.assertTrue(payload["changed"])
        self.assertEqual(payload["managers"], [])
        self.assertFalse(any(m.get("manager") for m in self.members().values()))

    def test_adding_a_manager_that_is_already_one_changes_nothing(self):
        self.ok(self.human("manager", REVIEWER))
        payload = self.ok(self.human("manager", "add", REVIEWER))
        self.assertFalse(payload["changed"])
        self.assertEqual(payload["already"], [REVIEWER])
        self.assertEqual(len(self.records()), 1, "an unchanged set is not announced again")

    def test_removing_a_member_who_is_not_a_manager_changes_nothing(self):
        self.ok(self.human("manager", REVIEWER))
        payload = self.ok(self.human("manager", "remove", WORKER))
        self.assertFalse(payload["changed"])
        self.assertEqual(payload["absent"], [WORKER])
        self.assertEqual(self.managers(), [REVIEWER])

    def test_the_record_names_every_manager(self):
        self.two_managers()
        record = self.records()[-1]
        self.assertEqual(record["managers"], [REVIEWER, COLEAD])
        self.assertEqual(sorted(record["to"]), sorted([REVIEWER, WORKER, COLEAD, "human", "all"]))
        self.assertIn("any manager may assign work", record["text"])
        self.assertIn("not the operator", record["text"])

    def test_an_unknown_name_is_refused_before_any_write(self):
        code, _payload, err = self.human("manager", "add", "nobody")
        self.assertEqual((code, err["code"]), (1, "member_not_found"))
        self.assertEqual(self.managers(), [])


# --------------------------------------------------------------------------
# what a manager may do


class WorkAuthority(Rig):
    def setUp(self):
        super().setUp()
        self.two_managers()

    def test_a_co_manager_assigns_work(self):
        self.ok(self.human("work", "add", "Collect sources", "--to", WORKER, "--quick"))
        item = self.ok(self.colead("work", "assign", "W-1", REVIEWER))["work"]
        self.assertEqual(item["owner"], REVIEWER)

    def test_a_co_manager_rules_on_an_item_nobody_has_started(self):
        self.ok(self.human("work", "add", "GAP ruling", "--to", WORKER, "--quick"))
        item = self.ok(self.colead("work", "rule", "W-1", "--outcome", "ruled_hold",
                                   "--status", "blocked",
                                   "--summary", "Waiting on the origin main recovery."))["work"]
        self.assertEqual(item["status"], "blocked")
        self.assertEqual([(r["by"], r["outcome"]) for r in item["rulings"]], [(COLEAD, "ruled_hold")])

    def test_a_plain_member_still_cannot_assign(self):
        self.ok(self.human("work", "add", "Collect sources", "--to", WORKER, "--quick"))
        code, _payload, err = self.worker("work", "assign", "W-1", REVIEWER)
        self.assertEqual((code, err["code"]), (1, "author_mismatch"))

    def test_the_verdict_goes_to_a_manager_who_does_not_own_the_item(self):
        doc = store.read_json(self.ts.team.team_json)
        self.assertEqual(cmd_work._verdict_holder(doc, REVIEWER), COLEAD)
        self.assertEqual(cmd_work._verdict_holder(doc, WORKER), REVIEWER)

    def test_an_item_the_primary_owns_is_reviewed_by_the_co_manager(self):
        self.ok(self.human("work", "add", "Needs a verdict", "--to", REVIEWER,
                           "--review-by", "human", "--quick"))
        self.ok(self.reviewer("work", "claim", "W-1"))
        self.ok(self.reviewer("work", "done", "W-1", "--outcome", "succeeded", "--summary", "Done."))
        request = [p for p in self.posts() if p.get("work", {}).get("op") == "review_requested"][-1]
        self.assertEqual(set(request["to"]), {COLEAD}, "the co-manager, never the owner and never the operator")
        self.assertNotIn(REVIEWER, request["to"])
        self.assertEqual(self.ok(self.colead("work", "review", "W-1", "--approve"))["work"]["status"], "done")

    def test_the_hint_names_the_primary_manager_as_the_decider(self):
        self.ok(self.human("work", "add", "Needs doing", "--quick"))
        row = self.ok(self.human("work", "list"))["work"][0]
        [hint] = row["hints"]
        self.assertEqual((hint["attention"], hint["for"], hint["name"]), ("unassigned", "manager", REVIEWER))

    def test_a_hint_name_is_one_seat_even_when_the_team_is_co_managed(self):
        """The set is authority; the hint names one seat.

        ``hints`` takes the whole manager set on a co-managed team. It used to
        pass that set straight through as the hint's ``name``, so the human
        renderer -- which concatenates the name into a line -- died with
        ``TypeError: can only concatenate str (not "list") to str``. That made
        ``work show`` crash for every item carrying a manager hint, and those
        are exactly the items somebody is waiting on.
        """
        self.ok(self.human("work", "add", "Needs doing", "--quick"))
        for hint in self.ok(self.human("work", "list"))["work"][0]["hints"]:
            self.assertIsInstance(hint["name"], str, "a hint names one seat, never the set")

    def test_the_human_work_show_renders_on_a_co_managed_team(self):
        """The render path, not just the payload: this is what crashed."""
        self.ok(self.human("work", "add", "Needs doing", "--quick"))
        code, out, err = run_cli(["work", "show", "W-1"], env_no_daemon(self.ts), self.api)
        self.assertEqual(code, 0, err)
        self.assertIn("W-1", out)
        self.assertIn(REVIEWER, out, "the line names the primary manager as the decider")


# --------------------------------------------------------------------------
# the other authorities read the set, not one name


class StaffingAuthority(unittest.TestCase):
    def setUp(self):
        self.ts = TempState(members=[dict(m) for m in FAKE_MEMBERS] + [dict(COLEAD_MEMBER, manager=True)])
        self.addCleanup(self.ts.cleanup)
        doc = store.read_json(self.ts.team.team_json)
        for member in doc["members"]:
            member["manager"] = member["name"] in (REVIEWER, COLEAD)
        store.write_json(self.ts.team.team_json, doc)
        self.team = roster.load_team(self.ts.team)

    def test_any_current_manager_passes_and_a_plain_member_does_not(self):
        staffing.require_manager(self.team, author(REVIEWER, "term_r1"))
        staffing.require_manager(self.team, author(COLEAD, "term_c1"))
        with self.assertRaises(HerdrTeamError) as caught:
            staffing.require_manager(self.team, author(WORKER, "term_w1"))
        self.assertEqual(caught.exception.code, "staffing_authority")

    def test_a_manager_seat_that_was_replaced_is_not_that_seat(self):
        with self.assertRaises(HerdrTeamError) as caught:
            staffing.require_manager(self.team, author(COLEAD, "term_old", generation=2))
        self.assertEqual(caught.exception.code, "staffing_authority")


class LinkEndpoints(unittest.TestCase):
    def setUp(self):
        self.ts = TempState(members=[dict(m) for m in FAKE_MEMBERS] + [dict(COLEAD_MEMBER)])
        self.addCleanup(self.ts.cleanup)
        doc = store.read_json(self.ts.team.team_json)
        for member in doc["members"]:
            member["manager"] = member["name"] in (REVIEWER, COLEAD)
        store.write_json(self.ts.team.team_json, doc)

    def test_the_link_names_every_manager_and_keeps_one_primary(self):
        self.assertEqual(links.managers_of(self.ts.session, "alpha"), [REVIEWER, COLEAD])
        self.assertEqual(links.manager_of(self.ts.session, "alpha"), REVIEWER)

    def test_a_team_with_no_manager_still_reads_as_no_primary(self):
        self.assertEqual(links.managers_of(self.ts.session, "missing"), [])
        self.assertIsNone(links.manager_of(self.ts.session, "missing"))


if __name__ == "__main__":
    unittest.main()
