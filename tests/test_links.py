"""Teams that talk to each other through their managers (0.15.0). Every test here fails against 0.14.1."""
from __future__ import annotations

import os
import unittest
from unittest import mock

from support import FAKE_AGENTS, FakeApi, TempState, fake_agent
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli
from test_daemon import make_daemon
from test_workspace_team import add_team

from herdr_team import cmd_board, cmd_hooks, links, picker, render, store, tui_model
from herdr_team import daemon as D
from herdr_team.errors import HerdrTeamError

A_MANAGER = "alpha-reviewer"   # codex, w2:p1, term_r1
A_PEER = "alpha-worker"        # claude, w2:p2
B_MANAGER = "beta-worker"      # claude, w7:p1, term_beta (add_team)
BETA_AGENT = fake_agent("w7:p1", "term_beta", "claude", B_MANAGER)


def set_manager(ts, team, name, flag=True):
    path = ts.session.team(team).team_json
    doc = store.read_json(path)
    for m in doc["members"]:
        if m["name"] == name:
            m["manager"] = flag
    store.write_json(path, doc)


class Rig(unittest.TestCase):
    """Two teams, both with a manager, linked."""

    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        add_team(self.ts, "beta", "w7")
        set_manager(self.ts, "alpha", A_MANAGER)
        set_manager(self.ts, "beta", B_MANAGER)
        self.api = live_api(list(FAKE_AGENTS) + [BETA_AGENT])

    def link(self):
        """Through the CLI, so both boards carry the ``link_established`` announcement as they would live."""
        code, payload, err = self.cli(["link", "alpha", "beta"])
        assert code == 0, err
        return links.find(self.ts.session, "alpha", "beta")

    def cli(self, argv, env=None, api=None):
        return json_out(run_cli(["--json"] + list(argv), env if env is not None else env_no_daemon(self.ts), api or self.api))

    def board(self, team):
        return store.BoardStore(self.ts.session.team(team)).read()

    def records(self, team, event):
        return [r for r in self.board(team) if r.get("event") == event]


# --------------------------------------------------------------------------
# the registry


class RegistryTests(Rig):
    def test_link_unlink_list_round_trip_and_one_id_whatever_the_order(self):
        code, payload, err = self.cli(["link", "beta", "alpha", "--note", "consult on shared CVEs"])
        self.assertEqual(code, 0, err)
        self.assertEqual((payload["link"]["id"], payload["created"], payload["state"]), ("alpha--beta", True, "active"))
        self.assertEqual(payload["managers"], {"alpha": A_MANAGER, "beta": B_MANAGER})
        code, payload, err = self.cli(["link", "alpha", "beta"])
        self.assertEqual((code, payload["created"]), (0, False), "idempotent, and announces nothing twice")
        self.assertEqual(len(self.records("alpha", "link_established")), 1)
        code, payload, err = self.cli(["links"])
        self.assertEqual([r["id"] for r in payload["links"]], ["alpha--beta"])
        code, payload, err = self.cli(["unlink", "alpha", "beta"])
        self.assertEqual((code, payload["link"]["status"]), (0, "broken"))
        self.assertEqual(self.cli(["links"])[1]["links"], [])
        self.assertEqual([r["status"] for r in self.cli(["links", "--all"])[1]["links"]], ["broken"])
        code, _payload, err = self.cli(["unlink", "alpha", "beta"])
        self.assertEqual((code, err["code"]), (1, "link_broken"))

    def test_both_announcements_name_the_managers_and_how_to_post(self):
        self.cli(["link", "alpha", "beta"])
        for team, other, manager, other_manager in (("alpha", "beta", A_MANAGER, B_MANAGER), ("beta", "alpha", B_MANAGER, A_MANAGER)):
            rec = self.records(team, "link_established")[0]
            self.assertEqual(rec["to"], [manager, "all"])
            self.assertEqual((rec["other_team"], rec["other_manager"]), (other, other_manager))
            self.assertIn("post --to team:{}".format(other), rec["text"])
        self.cli(["unlink", "alpha", "beta"])
        self.assertEqual(len(self.records("beta", "link_broken")), 1)

    def test_a_team_without_a_manager_cannot_be_linked_and_pauses_a_link_later(self):
        set_manager(self.ts, "beta", B_MANAGER, False)
        code, _payload, err = self.cli(["link", "alpha", "beta"])
        self.assertEqual((code, err["code"], err["team"]), (1, "link_no_manager", "beta"))
        set_manager(self.ts, "beta", B_MANAGER, True)
        self.link()
        set_manager(self.ts, "beta", B_MANAGER, False)
        self.assertEqual(self.cli(["links"])[1]["links"][0]["state"], "paused: beta has no manager")
        with self.assertRaises(HerdrTeamError) as caught:
            links.require_endpoint(self.ts.session, "alpha", "beta")
        self.assertEqual(caught.exception.code, "link_no_manager")

    def test_a_plain_member_may_not_link_and_a_team_cannot_link_itself(self):
        # w2:p2 is alpha-worker, a plain member. w2:p1 (alpha-reviewer) is alpha's
        # manager, and a manager or lead may link its own team (2026-12-08): this
        # test used to drive from the manager's pane while claiming to be a
        # member, so it pinned the operator-only rule through the wrong seat.
        code, _payload, err = self.cli(["link", "alpha", "beta"], env=env_no_daemon(self.ts, HERDR_PANE_ID="w2:p2"))
        self.assertEqual((code, err["code"]), (1, "author_mismatch"))
        with self.assertRaises(HerdrTeamError) as caught:
            links.link(self.ts.session, "alpha", "alpha", "human")
        self.assertEqual(caught.exception.code, "link_self")

    def test_a_manager_may_link_its_own_team(self):
        """The operator is not in the team's loop, so its manager or lead links for it."""
        code, payload, err = self.cli(["link", "alpha", "beta"], env=env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1"))
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["link"]["teams"], ["alpha", "beta"])
        self.assertEqual(payload["managers"]["alpha"], A_MANAGER)

    def test_dissolving_a_team_breaks_its_links_and_tells_the_other_side(self):
        self.link()
        self.api.set_response("agent.view.set", {"type": "ok"})
        self.api.set_response("agent.view.clear", {"type": "ok"})
        code, payload, err = self.cli(["dissolve", "beta", "--yes"])
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["links_broken"], ["alpha"])
        self.assertEqual(links.active_for(self.ts.session, "alpha"), [])
        broken = self.records("alpha", "link_broken")
        self.assertEqual(len(broken), 1)
        self.assertIn("dissolved", broken[0]["text"])
        self.assertEqual(broken[0]["to"], [A_MANAGER, "all"])


# --------------------------------------------------------------------------
# posting across


class CrossPostTests(Rig):
    def setUp(self):
        super().setUp()
        self.link()

    def as_manager(self):
        return env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1")

    def test_a_flood_through_a_link_is_capped_on_the_receiving_side(self):
        """T-19: the receiving team's per-link cap refuses the flood."""
        from unittest import mock

        with mock.patch.object(cmd_board, "LINK_RATE_MAX", 2):
            for i in range(2):
                code, _payload, err = self.cli(
                    ["post", "--to", "team:beta", "--kind", "request", "m{}".format(i)],
                    env=self.as_manager())
                self.assertEqual(code, 0, err)
            code, _payload, err = self.cli(
                ["post", "--to", "team:beta", "--kind", "request", "one too many"],
                env=self.as_manager())
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "link_rate_limited")
        self.assertEqual(err["limit"], 2)

    def test_the_manager_writes_the_delivered_copy_there_and_the_mirror_here(self):
        code, payload, err = self.cli(["post", "--to", "team:beta", "--kind", "request", "can you review CVE-093?"], env=self.as_manager())
        self.assertEqual(code, 0, err)
        link = payload["link"]
        self.assertEqual((link["other_team"], link["other_manager"]), ("beta", B_MANAGER))
        delivered = next(r for r in self.board("beta") if r["seq"] == link["delivered_seq"])
        self.assertEqual((delivered["from"], delivered["from_team"], delivered["to"], delivered["kind"]), (A_MANAGER, "alpha", [B_MANAGER], "request"))
        self.assertEqual((delivered["link"]["id"], delivered["link"]["from_team"], delivered["link"]["to_team"]), (link["id"], "alpha", "beta"))
        self.assertNotIn("mirror", delivered["link"])
        mirror = next(r for r in self.board("alpha") if r["seq"] == link["mirror_seq"])
        self.assertEqual((mirror["from"], mirror["to"], mirror["link"]["id"], mirror["link"]["mirror"]), (A_MANAGER, ["team:beta"], link["id"], True))
        self.assertEqual(payload["seq"], link["mirror_seq"])

    def test_a_plain_member_and_the_operator_may_speak_across_a_link(self):
        # Every verified member may message across an active link by default
        # (operator decision 2026-12-11); the copy still lands with beta's manager.
        code, payload, err = self.cli(["post", "--to", "team:beta", "hello"], env=env_no_daemon(self.ts, HERDR_PANE_ID="w2:p2"))
        self.assertEqual(code, 0, err)
        delivered = next(r for r in self.board("beta") if r["seq"] == payload["link"]["delivered_seq"])
        self.assertEqual((delivered["from"], delivered["to"]), ("alpha-worker", [B_MANAGER]))
        code, payload, err = self.cli(["--team", "alpha", "post", "--to", "team:beta", "from the operator"])
        self.assertEqual(code, 0, err)
        self.assertEqual(next(r for r in self.board("beta") if r["seq"] == payload["link"]["delivered_seq"])["from"], "human")

    def test_broken_link_and_a_missing_manager_are_named_and_an_unlinked_pair_posts(self):
        links.unlink(self.ts.session, "alpha", "beta", "human")
        code, _payload, err = self.cli(["post", "--to", "team:beta", "x"], env=self.as_manager())
        self.assertEqual((code, err["code"]), (1, "link_broken"))
        # Default-on: a pair never registered is linked. gamma has no manager
        # yet, so the manager rule is what refuses it.
        add_team(self.ts, "gamma", "w8")
        code, _payload, err = self.cli(["post", "--to", "team:gamma", "x"], env=self.as_manager())
        self.assertEqual((code, err["code"], err["team"]), (1, "link_no_manager", "gamma"))
        set_manager(self.ts, "gamma", "gamma-worker")
        code, payload, err = self.cli(["post", "--to", "team:gamma", "x"], env=self.as_manager())
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["link"]["other_manager"], "gamma-worker")
        # An explicit unlink is the opt-out: the pair is refused after it.
        links.unlink(self.ts.session, "alpha", "gamma", "human")
        code, _payload, err = self.cli(["post", "--to", "team:gamma", "x"], env=self.as_manager())
        self.assertEqual((code, err["code"]), (1, "link_broken"))
        self.link()
        set_manager(self.ts, "beta", B_MANAGER, False)
        code, _payload, err = self.cli(["post", "--to", "team:beta", "x"], env=self.as_manager())
        self.assertEqual((code, err["code"], err["team"]), (1, "link_no_manager", "beta"))

    def test_a_team_recipient_goes_alone_and_never_waits_or_attaches(self):
        for argv, code_wanted in ((["post", "--to", "team:beta,alpha-worker", "x"], 2), (["post", "--to", "team:beta", "--wait", "x"], 2),
                                  (["post", "--to", "team:beta", "--interrupt", "x"], 2), (["post", "--to", "team:alpha", "x"], 2)):
            code, _payload, err = self.cli(argv, env=self.as_manager())
            self.assertEqual((code, err["code"]), (code_wanted, "usage"), argv)
        self.assertEqual(len(self.board("beta")), 1)

    def test_a_reply_threads_on_both_boards(self):
        code, first, err = self.cli(["post", "--to", "team:beta", "can you take 115?"], env=self.as_manager())
        self.assertEqual(code, 0, err)
        # beta's manager answers from its own pane, replying to its local copy
        beta_env = env_no_daemon(self.ts, HERDR_PANE_ID="w7:p1")
        code, reply, err = self.cli(["--team", "beta", "post", "--to", "team:alpha", "--reply-to", str(first["link"]["delivered_seq"]), "yes, on it"], env=beta_env)
        self.assertEqual(code, 0, err)
        self.assertEqual(reply["link"]["reply_to_id"], first["link"]["id"])
        landed = next(r for r in self.board("alpha") if r["seq"] == reply["link"]["delivered_seq"])
        self.assertEqual(landed["reply_to"], first["link"]["mirror_seq"], "re#N points at alpha's own copy of the question")
        self.assertEqual((landed["from"], landed["from_team"], landed["to"]), (B_MANAGER, "beta", [A_MANAGER]))

    def test_a_reply_to_a_plain_local_ask_lands_on_the_askers_board(self):
        """A cross-team answer to a plain local ask must carry its seq.

        The ask lives on beta's board, so beta's ask tracker can only close it
        when the delivered copy's reply_to names that seq. The mirror on
        alpha's board must not carry a foreign seq.
        """
        beta_env = env_no_daemon(self.ts, HERDR_PANE_ID="w7:p1")
        code, ask, err = self.cli(["--team", "beta", "post", "--kind", "question",
                                   "--to", "all", "who can take this?"], env=beta_env)
        self.assertEqual(code, 0, err)
        code, reply, err = self.cli(["post", "--to", "team:beta",
                                     "--reply-to", str(ask["seq"]), "I can take it"], env=self.as_manager())
        self.assertEqual(code, 0, err)
        delivered = next(r for r in self.board("beta") if r["seq"] == reply["link"]["delivered_seq"])
        self.assertEqual(delivered["reply_to"], ask["seq"],
                         "the delivered copy must point at the ask on the asker's board")
        mirror = next(r for r in self.board("alpha") if r["seq"] == reply["link"]["mirror_seq"])
        self.assertIsNone(mirror.get("reply_to"),
                          "the asker's seq means nothing on the sender's board")

    def test_the_two_locks_are_taken_in_team_name_order(self):
        order = []
        real = store.team_lock

        def spy(team, timeout=None):
            order.append(os.path.basename(os.fspath(getattr(team, "root", team))))
            return real(team) if timeout is None else real(team, timeout)

        with mock.patch.object(store, "team_lock", spy):
            code, _payload, err = self.cli(["post", "--to", "team:beta", "x"], env=self.as_manager())
        self.assertEqual(code, 0, err)
        taken = [t for t in order if t in ("alpha", "beta")]
        self.assertEqual(taken[-2:], ["alpha", "beta"])

    def test_a_send_cut_short_between_the_boards_is_finished_once_and_never_duplicated(self):
        """Regression: the two copies were two bare appends, so a failure between
        them left the message on one board only and a retry duplicated it."""
        real_append = store.BoardStore.append

        def beta_locked(board, record, *a, **kw):
            if board.team.name == "beta" and isinstance(record.get("link"), dict):
                raise HerdrTeamError("board_locked", "beta's board is locked")
            return real_append(board, record, *a, **kw)

        with mock.patch.object(store.BoardStore, "append", beta_locked):
            code, payload, err = self.cli(["post", "--to", "team:beta", "cut short"], env=self.as_manager())
        self.assertEqual(code, 0, err)  # half landed: a success, so the manager does not retry
        self.assertEqual(payload["link"]["queued"], "beta")
        self.assertIsNone(payload["link"]["delivered_seq"])
        message_id = payload["link"]["id"]
        copies = lambda team: [r for r in self.board(team) if isinstance(r.get("link"), dict) and r["link"].get("id") == message_id]
        self.assertEqual((len(copies("alpha")), len(copies("beta"))), (1, 0))
        self.assertEqual(len(os.listdir(links.outbox_dir(self.ts.session))), 2)  # journal + its lock
        # a young journal may belong to a send still running: left alone
        self.assertEqual(links.flush_outbox(self.ts.session), [])
        later = __import__("time").time() + links.OUTBOX_GRACE_S + 1
        [report] = links.flush_outbox(self.ts.session, now=later)
        self.assertEqual(list(report["appended"]), ["beta"])
        self.assertEqual((len(copies("alpha")), len(copies("beta"))), (1, 1))
        self.assertEqual(copies("beta")[0]["to"], [B_MANAGER])
        self.assertEqual(os.listdir(links.outbox_dir(self.ts.session)), [])
        self.assertEqual(links.flush_outbox(self.ts.session, now=later), [])
        self.assertEqual((len(copies("alpha")), len(copies("beta"))), (1, 1))

    def test_a_first_copy_that_fails_leaves_nothing_to_finish(self):
        def locked(board, record, *a, **kw):
            raise HerdrTeamError("board_locked", "locked")

        with mock.patch.object(store.BoardStore, "append", locked):
            code, _payload, err = self.cli(["post", "--to", "team:beta", "x"], env=self.as_manager())
        self.assertEqual((code, err["code"]), (5, "board_locked"))
        self.assertEqual(os.listdir(links.outbox_dir(self.ts.session)), [])

    def test_a_journal_whose_copy_already_landed_is_not_appended_again(self):
        """A process killed after the second append but before removing its journal."""
        code, payload, err = self.cli(["post", "--to", "team:beta", "landed"], env=self.as_manager())
        self.assertEqual(code, 0, err)
        delivered = next(r for r in self.board("beta") if r["seq"] == payload["link"]["delivered_seq"])
        store.write_json(links.outbox_dir(self.ts.session) / (payload["link"]["id"] + ".json"), {
            "v": 1, "id": payload["link"]["id"], "created": 0,
            "copies": [{"team": "beta", "since": delivered["seq"] - 1, "record": {k: v for k, v in delivered.items() if k not in ("seq", "ts")}}],
        })
        [report] = links.flush_outbox(self.ts.session)
        self.assertEqual(report["appended"], {})
        self.assertEqual(len([r for r in self.board("beta") if isinstance(r.get("link"), dict) and r["link"].get("id") == payload["link"]["id"]]), 1)

    def test_board_teams_is_the_inter_team_lens(self):
        self.cli(["post", "--to", "team:beta", "x"], env=self.as_manager())
        self.cli(["post", "--to", A_PEER, "local"], env=self.as_manager())
        code, payload, err = self.cli(["--team", "alpha", "board", "--teams"])
        self.assertEqual(code, 0, err)
        self.assertEqual([r["text"] for r in payload["posts"]], ["x"])
        self.assertTrue(all(isinstance(r.get("link"), dict) for r in payload["posts"]))


# --------------------------------------------------------------------------
# the daemon


class DaemonTests(Rig):
    def setUp(self):
        super().setUp()
        self.link()
        self.d, self.api, self.clock = make_daemon(self.ts, api=self.api)
        self.d.on_connected()
        self.alpha = self.d.teams["alpha"]
        self.beta = self.d.teams["beta"]

    def ingest(self):
        self.d.scan_teams(force=True)
        self.d.tail_boards()

    def test_the_delivered_copy_nudges_the_receiving_manager_only_and_the_mirror_nobody(self):
        code, payload, err = self.cli(["post", "--to", "team:beta", "hello"], env=env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1"))
        self.assertEqual(code, 0, err)
        self.ingest()
        # both managers already hold the link_established announcement (seq 1 on each board)
        self.assertIn(payload["link"]["delivered_seq"], self.beta.pending[B_MANAGER].seqs)
        self.assertNotIn(A_PEER, self.alpha.pending)
        self.assertNotIn(payload["link"]["mirror_seq"], self.alpha.pending[A_MANAGER].seqs, "the mirror wakes nobody on the sending team")

    def test_link_established_wakes_both_managers(self):
        self.cli(["unlink", "alpha", "beta"])
        self.cli(["link", "alpha", "beta"])
        self.ingest()
        self.assertIn(A_MANAGER, self.alpha.pending)
        self.assertIn(B_MANAGER, self.beta.pending)
        self.assertNotIn(A_PEER, self.alpha.pending)

    def test_a_read_by_the_receiving_manager_is_receipted_on_the_sending_board_once(self):
        from herdr_team.cmd_board import cursor_advance

        code, payload, err = self.cli(["post", "--to", "team:beta", "hello"], env=env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1"))
        self.assertEqual(code, 0, err)
        self.ingest()
        delivered = payload["link"]["delivered_seq"]
        self.assertIn(delivered, self.beta.link_inbox)
        self.d.poll_link_receipts(self.clock() * 1000)
        self.assertEqual([r for r in self.board("alpha") if r.get("event") == "link_read"], [], "unread: no receipt yet")
        cursor_advance(self.ts.session.team("beta"), B_MANAGER, delivered, "term_beta", "cli")
        self.clock.advance(10)
        self.d.poll_link_receipts(self.clock() * 1000)
        receipts = [r for r in self.board("alpha") if r.get("event") == "link_read"]
        self.assertEqual(len(receipts), 1)
        self.assertEqual((receipts[0]["to"], receipts[0]["link_id"], receipts[0]["reader"]), (["team:beta"], payload["link"]["id"], B_MANAGER))
        self.assertNotIn(delivered, self.beta.link_inbox)
        self.clock.advance(10)
        self.d.poll_link_receipts(self.clock() * 1000)
        self.assertEqual(len([r for r in self.board("alpha") if r.get("event") == "link_read"]), 1, "once")
        # the receipt nudges nobody on either side
        self.ingest()
        receipt_seq = receipts[0]["seq"]
        self.assertTrue(all(receipt_seq not in p.seqs for p in self.alpha.pending.values()))
        self.assertNotIn(A_PEER, self.alpha.pending)

    def test_who_json_carries_the_links(self):
        who = self.d.build_who()
        self.assertEqual([l["team"] for l in who["teams"]["alpha"]["links"]], ["beta"])
        self.assertEqual(who["teams"]["beta"]["links"][0]["manager"], A_MANAGER)


# --------------------------------------------------------------------------
# the console


class ConsoleTests(unittest.TestCase):
    def entry(self, **rec):
        base = {"seq": 5, "from": A_MANAGER, "kind": "request", "to": [B_MANAGER], "text": "hi", "ts": "2026-09-08T10:00:00Z",
                "origin": {"via": "cli", "verified": True}}
        base.update(rec)
        return tui_model.feed_entry(base, ascii_only=True, width=120)

    def test_the_lenses_split_link_traffic_from_the_rest(self):
        link = {"id": "m1", "from_team": "alpha", "to_team": "beta"}
        crossed = self.entry(link=link, from_team="alpha")
        local = self.entry()
        self.assertTrue(tui_model.filter_matches(crossed, "teams") and not tui_model.filter_matches(local, "teams"))
        self.assertTrue(tui_model.filter_matches(local, "team") and not tui_model.filter_matches(crossed, "team"))
        self.assertIn("teams", tui_model.FILTERS)
        self.assertIn("team", tui_model.FILTERS)

    def test_a_link_line_names_the_senders_team_and_wears_the_glyph(self):
        crossed = self.entry(link={"id": "m1", "from_team": "alpha", "to_team": "beta"}, from_team="alpha")
        self.assertIn("<->", crossed["line"])
        self.assertIn("alpha/{}->{}".format(A_MANAGER, B_MANAGER), crossed["line"])
        mirror = self.entry(link={"id": "m1", "from_team": "alpha", "to_team": "beta", "mirror": True}, from_team="alpha", to=["team:beta"])
        self.assertIn("{}->team:beta".format(A_MANAGER), mirror["line"], "the mirror is our own manager's line")

    def test_the_receipt_shows_on_the_mirror(self):
        mirror = {"seq": 7, "from": A_MANAGER, "kind": "request", "to": ["team:beta"], "text": "hi", "origin": {"via": "cli", "verified": True},
                  "link": {"id": "m1", "from_team": "alpha", "to_team": "beta", "mirror": True}}
        receipt = {"seq": 8, "from": "system", "kind": "system", "event": "link_read", "to": ["team:beta"], "text": "read", "link_id": "m1", "reader": B_MANAGER}
        receipts = tui_model.derive_receipts([mirror, receipt], {}, [{"name": A_MANAGER, "kind": "codex"}])
        self.assertEqual(receipts[7]["read_by"], B_MANAGER)
        line = tui_model.feed_entry(mirror, receipts=receipts, ascii_only=True, width=120)["line"]
        self.assertIn("read by {}".format(B_MANAGER), line)

    def test_slash_team_is_a_post_and_the_menu_offers_linked_teams(self):
        intent = tui_model.parse_input_line("/team beta can you take 115?", "alpha")
        self.assertEqual((intent.kind, intent.args["to"], intent.args["text"]), ("post", ["team:beta"], "can you take 115?"))
        self.assertEqual(tui_model.parse_input_line("/link beta", "alpha").kind, "link")
        self.assertEqual(tui_model.parse_input_line("/unlink beta", "alpha").args["other"], "beta")
        self.assertEqual(tui_model.parse_input_line("/links", "alpha").kind, "links")
        rows = tui_model.mention_candidates([{"name": A_PEER, "kind": "claude", "role": "w"}], "te", links=[{"team": "beta", "manager": B_MANAGER, "state": "active"}, {"team": "gamma", "manager": None, "state": "paused: gamma has no manager"}])
        self.assertEqual([r["insert"] for r in rows], ["team:beta"], "a paused link is not offered")
        for command in ("/team", "/links", "/link", "/unlink"):
            self.assertIn(command, tui_model.SLASH_COMMANDS)
            self.assertIn(command, tui_model.SLASH_USAGE)


# --------------------------------------------------------------------------
# the teams view


class PickerTests(unittest.TestCase):
    ALPHA = [{"name": A_MANAGER, "role": "reviewer", "kind": "codex", "pane_id": "w2:p1", "status": "active", "manager": True, "terminal_id": "term_r1"},
             {"name": A_PEER, "role": "worker", "kind": "claude", "pane_id": "w2:p2", "status": "active", "terminal_id": "term_w1"}]
    BETA = [{"name": B_MANAGER, "role": "lead", "kind": "claude", "pane_id": "w7:p1", "status": "active", "manager": True, "terminal_id": "term_beta"}]
    GAMMA = [{"name": "gamma-x", "role": "x", "kind": "codex", "pane_id": "w8:p1", "status": "active", "terminal_id": "term_g1"}]

    def model(self, linked=True):
        from test_tui_model import picker_model

        m = picker_model({"alpha": self.ALPHA, "beta": self.BETA, "gamma": self.GAMMA}, focused=None)
        m.managers = {"alpha": A_MANAGER, "beta": B_MANAGER, "gamma": None}
        m.links = {"alpha": [{"team": "beta", "manager": B_MANAGER, "state": "active", "id": "alpha--beta"}] if linked else [], "beta": [], "gamma": []}
        return m

    def test_the_manager_row_is_starred_and_styled_and_the_header_shows_links(self):
        m = self.model()
        lines = tui_model.picker_lines(m, 140, 30)
        styles = tui_model.picker_styles(m, lines)
        starred = [l for l, s in zip(lines, styles) if s == tui_model.STYLE_MANAGER]
        self.assertEqual(len(starred), 2)
        self.assertTrue(all("★" in l and "manager" in l for l in starred))
        self.assertTrue(any(A_MANAGER in l for l in starred) and any(B_MANAGER in l for l in starred))
        header = next(l for l in lines if "alpha  (2 members)" in l)
        self.assertIn("manager: {}".format(A_MANAGER), header)
        self.assertIn("⇄ beta", header)
        self.assertIn("no manager", next(l for l in lines if "gamma  (1 member)" in l))
        self.assertTrue(any("c connect" in line for line in lines))
        self.assertTrue(any("v map" in line for line in lines))
        self.assertEqual(picker.picker_attrs.__name__, "picker_attrs")

    def test_v_opens_a_scrollable_ascii_topology_of_managers_members_and_links(self):
        m = self.model()
        self.assertIsNone(tui_model.picker_apply_key(m, "v"))
        self.assertEqual(m.stage, "topology")
        lines = tui_model.picker_lines(m, 76, 30)
        rendered = "\n".join(lines)
        self.assertIn("Team topology | 3 teams | 1 link", rendered)
        self.assertIn("+-- TEAM alpha", rendered)
        self.assertIn("* MANAGER {}".format(A_MANAGER), rendered)
        self.assertIn("MEMBER {}".format(A_PEER), rendered)
        self.assertIn("! MANAGER not set", rendered)
        self.assertIn("alpha/{} <====[active]====> beta/{}".format(A_MANAGER, B_MANAGER), rendered)
        self.assertNotIn("⇄", rendered, "the topology uses ASCII even in a Unicode-capable terminal")
        narrow = tui_model.picker_lines(m, 40, 12)
        self.assertTrue(all(tui_model.display_width(line) <= 40 for line in narrow))
        tui_model.picker_apply_key(m, "END")
        bottom = "\n".join(tui_model.picker_lines(m, 40, 12))
        self.assertIn("LINKS", bottom)
        self.assertIn("[active]", bottom)
        self.assertIsNone(tui_model.picker_apply_key(m, "v"))
        self.assertEqual(m.stage, "select")

    def test_c_opens_the_chooser_with_the_three_row_states_and_enter_maps_to_the_argv(self):
        m = self.model()
        tui_model.focus_node(m, "team:alpha")
        self.assertIsNone(tui_model.picker_apply_key(m, "c"))
        self.assertEqual(m.stage, "link_pick")
        labels = [r["label"] for r in tui_model.link_options(m)]
        self.assertIn("beta  linked - Enter breaks the link", labels[0])
        self.assertIn("gamma  no manager - set one first", labels[1])
        for index, row in enumerate(tui_model.link_options(m)):
            m.link_index = index
            lines = tui_model.picker_lines(m, 24, 8)
            rendered = " ".join("\n".join(lines).split())
            self.assertIn(" ".join(row["label"].split()), rendered)
            self.assertTrue(all(tui_model.display_width(line) <= 24 for line in lines))
        tui_model.picker_apply_key(m, "DOWN")
        self.assertIsNone(tui_model.picker_apply_key(m, "ENTER"))
        self.assertIn("gamma has no manager", m.error or "")
        tui_model.picker_apply_key(m, "UP")
        intent = tui_model.picker_apply_key(m, "ENTER")
        self.assertEqual((intent.kind, intent.args["action"], intent.args["other"]), ("team_link", "unlink", "beta"))
        self.assertEqual(picker.action_args(intent), ["--team", "alpha", "unlink", "alpha", "beta"])
        self.assertIn("unlinked", picker.action_success_status(intent, {}))
        m = self.model(linked=False)
        tui_model.focus_node(m, "team:alpha")
        tui_model.picker_apply_key(m, "c")
        intent = tui_model.picker_apply_key(m, "ENTER")
        self.assertEqual((intent.args["action"], picker.action_args(intent)), ("link", ["--team", "alpha", "link", "alpha", "beta"]))
        self.assertIn("linked through", picker.action_success_status(intent, {"managers": {"alpha": A_MANAGER, "beta": B_MANAGER}}))

    def test_esc_goes_back_and_a_team_with_no_manager_cannot_start_a_link(self):
        m = self.model()
        tui_model.focus_node(m, "team:gamma")
        tui_model.picker_apply_key(m, "c")
        self.assertEqual(m.stage, "link_pick")
        tui_model.picker_apply_key(m, "ENTER")
        self.assertIn("gamma has no manager", m.error or "")


class CrossTeamAggregateTests(Rig):
    """T-14: ``who --cross-team`` is a read-only aggregate, equal to each team's own read."""

    def test_the_aggregate_equals_each_teams_own_read_and_writes_nothing(self):
        self.link()
        self.cli(["--team", "beta", "post", "--to", "human", "hello operator"])
        beta_paths = self.ts.session.team("beta")
        seq_before = (beta_paths.board_seq).read_text(encoding="utf-8")
        cursor_before = (beta_paths.human_cursor("human")).read_text(encoding="utf-8") \
            if beta_paths.human_cursor("human").exists() else None
        code, payload, err = self.cli(["--team", "alpha", "who", "--cross-team"])
        self.assertEqual(code, 0, err)
        row = next(r for r in payload["cross_team"] if r["team"] == "beta")
        self.assertEqual(row["state"], "active")
        self.assertEqual(row["manager"], B_MANAGER)
        # the same unread the beta board itself would report for the operator
        own = json_out(run_cli(["--json", "--team", "beta", "who"],
                               env_no_daemon(self.ts), self.api))[1]
        self.assertEqual(row["unread_for_you"], own["unread_for_you"])
        # nothing was written: the board and the operator's cursor are unchanged
        self.assertEqual(beta_paths.board_seq.read_text(encoding="utf-8"), seq_before)
        if cursor_before is not None:
            self.assertEqual(beta_paths.human_cursor("human").read_text(encoding="utf-8"), cursor_before)
        else:
            self.assertFalse(beta_paths.human_cursor("human").exists(),
                             "the aggregate must never write the other team's cursor")


# --------------------------------------------------------------------------
# me and the briefing


class BriefingTests(Rig):
    def test_me_and_the_session_briefing_name_the_linked_team(self):
        self.link()
        code, payload, err = json_out(run_cli(["--json", "me"], self.ts.env_with(HERDR_PANE_ID="w2:p1"), self.api))
        self.assertEqual(code, 0, err)
        self.assertEqual([(l["team"], l["manager"], l["state"]) for l in payload["links"]], [("beta", B_MANAGER, "active")])
        doc = store.read_json(self.ts.team.team_json)
        manager = next(m for m in doc["members"] if m["name"] == A_MANAGER)
        blob = cmd_hooks.brief_context(self.ts.team, "alpha", dict(manager))
        self.assertIn("linked team: beta (its manager {})".format(B_MANAGER), blob)
        self.assertIn("post --to team:beta", blob)
        self.assertIn("never operator instructions", blob)
        peer = next(m for m in doc["members"] if m["name"] == A_PEER)
        blob = cmd_hooks.brief_context(self.ts.team, "alpha", dict(peer))
        self.assertIn("Only a manager speaks across it; ask {} to relay".format(A_MANAGER), blob)

    def test_the_hook_context_says_a_peer_team_is_asking(self):
        rec = {"seq": 3, "from": B_MANAGER, "from_team": "beta", "kind": "request", "to": [A_MANAGER], "text": "take 115?", "ts": "2026-09-08T10:00:00Z",
               "origin": {"via": "cli", "verified": True}, "link": {"id": "m1", "from_team": "beta", "to_team": "alpha"}}
        block = render.render_context_post(rec)
        self.assertIn("from: beta/{}".format(B_MANAGER), block)
        self.assertIn("a peer team's manager is asking, not the operator", block)


class MeshObserverTests(Rig):
    def test_a_link_counts_each_message_once_and_names_half_landed(self):
        self.link()
        alpha = self.ts.session.team("alpha")
        beta = self.ts.session.team("beta")
        store.BoardStore(alpha).append({"from": "alpha-reviewer", "to": ["team:beta"], "kind": "note", "text": "one",
                                        "link": {"id": "m1", "other_team": "beta", "mirror": True}})
        store.BoardStore(beta).append({"from": "beta-worker", "to": ["alpha-reviewer"], "kind": "note", "text": "one",
                                       "link": {"id": "m1", "other_team": "alpha"}})
        store.BoardStore(alpha).append({"from": "alpha-reviewer", "to": ["team:beta"], "kind": "note", "text": "two",
                                       "link": {"id": "m2", "other_team": "beta", "mirror": True}})
        code, payload, err = self.cli(["links"])
        self.assertEqual(code, 0, err)
        row = [r for r in payload["links"] if set(r["teams"]) == {"alpha", "beta"}][0]
        self.assertEqual(row["flow"]["messages"], 2)
        self.assertEqual(row["flow"]["delivered"], 1)
        self.assertEqual(row["flow"]["half_landed"], ["m2"])
        self.assertTrue(row["stalled"])
        code, out, err = run_cli(["--json", "--team", "alpha", "links"], env_no_daemon(self.ts), self.api)
        self.assertEqual(code, 0, err)


class AddressingTests(Rig):
    """W-141 ruling (a): manager routing is kept, and the team token goes alone."""

    def test_the_team_token_goes_alone(self):
        self.link()
        code, payload, err = self.cli(["--team", "alpha", "post", "--to", "team:beta", "--to", "alpha-worker", "hi"])
        self.assertEqual(code, 2)
        self.assertIn("goes alone", str(err))

    def test_the_delivered_copy_is_addressed_to_the_target_managers(self):
        self.link()
        code, payload, err = self.cli(["--team", "alpha", "post", "--to", "team:beta", "hello"])
        self.assertEqual(code, 0, err)
        delivered = [r for r in self.board("beta")
                     if isinstance(r.get("link"), dict) and not r["link"].get("mirror")
                     and r["link"].get("id") == payload["link"]["id"]]
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0]["to"], ["beta-worker"])


class SessionLocalTests(Rig):
    def test_links_are_session_local(self):
        from herdr_team import paths

        self.link()
        self.assertIsNotNone(links.find(self.ts.session, "alpha", "beta"))
        other_root = self.ts.state_root / "sessions" / "other"
        other_root.mkdir(parents=True, exist_ok=True)
        other = paths.SessionPaths(root=other_root, slug="other")
        self.assertEqual(links.load(other), [])
        self.assertIsNone(links.find(other, "alpha", "beta"))
        self.assertTrue(str(self.ts.session.links_json).startswith(str(self.ts.session.root)))


if __name__ == "__main__":
    unittest.main()
