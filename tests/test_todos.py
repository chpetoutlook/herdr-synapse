"""The member scratchpad: private, pruned, and never a work ledger."""
import time
import unittest

from herdr_team import store, todos
from support import TempState


class TodoStoreTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)

    def test_add_list_and_status(self):
        team = self.ts.team
        first = todos.add(team, "alpha-worker", "read the gate")
        second = todos.add(team, "alpha-worker", "patch the tick", item="W-7")
        self.assertEqual([e["id"] for e in todos.load(team, "alpha-worker")], [1, 2])
        self.assertEqual(second["item"], "W-7")
        todos.set_status(team, "alpha-worker", first["id"], "doing")
        self.assertEqual(todos.summary(team, "alpha-worker"), {"todo": 1, "doing": 1, "open": 2})
        todos.set_status(team, "alpha-worker", second["id"], "done")
        self.assertEqual([e["id"] for e in todos.load(team, "alpha-worker")], [1])
        self.assertEqual(len(todos.load(team, "alpha-worker", include_closed=True)), 2)
        self.assertIsNone(todos.set_status(team, "alpha-worker", 99, "done"))

    def test_each_member_has_its_own_pad(self):
        todos.add(self.ts.team, "alpha-worker", "mine")
        self.assertEqual(todos.load(self.ts.team, "alpha-reviewer"), [])

    def test_old_closed_entries_are_pruned_on_write(self):
        team = self.ts.team
        todos.add(team, "alpha-worker", "old")
        doc = store.read_json(todos.path(team, "alpha-worker"))
        doc["entries"][0]["status"] = "done"
        doc["entries"][0]["updated_at"] = 0
        store.write_json(todos.path(team, "alpha-worker"), doc)
        todos.add(team, "alpha-worker", "new")
        kept = todos.load(team, "alpha-worker", include_closed=True)
        self.assertEqual([e["text"] for e in kept], ["new"])

    def test_clear_open_or_closed(self):
        team = self.ts.team
        a = todos.add(team, "alpha-worker", "a")
        b = todos.add(team, "alpha-worker", "b")
        todos.set_status(team, "alpha-worker", b["id"], "done")
        self.assertEqual(todos.clear(team, "alpha-worker", closed_only=True), 1)
        self.assertEqual([e["id"] for e in todos.load(team, "alpha-worker", include_closed=True)], [a["id"]])
        self.assertEqual(todos.clear(team, "alpha-worker"), 1)
        self.assertEqual(todos.load(team, "alpha-worker", include_closed=True), [])


class TodoLifecycleTests(unittest.TestCase):
    """Edit in place, reorder, delete, archive, prune -- the lifecycle the pad lacked."""

    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.team = self.ts.team
        self.member = "alpha-worker"
        for text in ("one", "two", "three", "four"):
            todos.add(self.team, self.member, text)
        self.start = [e["id"] for e in todos.load(self.team, self.member)]

    # -- helpers -------------------------------------------------------------

    def ids(self, **kw):
        return [e["id"] for e in todos.load(self.team, self.member, **kw)]

    def texts(self):
        return [e["text"] for e in todos.load(self.team, self.member)]

    def pad(self):
        return store.read_json(todos.path(self.team, self.member))

    def age_closed(self, entry_id, seconds):
        """Close an entry and backdate it, so the sweep can see it as old."""
        doc = self.pad()
        for entry in doc["entries"]:
            if entry["id"] == entry_id:
                entry["status"] = "done"
                entry["updated_at"] = time.time() - seconds
        store.write_json(todos.path(self.team, self.member), doc)

    # -- ordering ------------------------------------------------------------

    def test_pos_is_dense_and_appended(self):
        self.assertEqual([e["pos"] for e in todos.load(self.team, self.member)], [0, 1, 2, 3])
        fifth = todos.add(self.team, self.member, "five")
        self.assertEqual(fifth["pos"], 4)
        self.assertEqual([e["pos"] for e in todos.load(self.team, self.member)], [0, 1, 2, 3, 4])

    def test_entries_written_before_pos_keep_their_sequence(self):
        before = self.ids()
        doc = self.pad()
        for entry in doc["entries"]:
            entry.pop("pos", None)
        store.write_json(todos.path(self.team, self.member), doc)
        self.assertEqual(self.ids(), before)
        self.assertEqual(self.texts(), ["one", "two", "three", "four"])
        self.assertEqual([e["pos"] for e in todos.load(self.team, self.member)], [0, 1, 2, 3])

    # -- edit ----------------------------------------------------------------

    def test_edit_rewrites_text_in_place(self):
        first = self.start[0]
        entry = todos.edit(self.team, self.member, first, text="one revised")
        self.assertEqual((entry["id"], entry["text"]), (first, "one revised"))
        self.assertEqual(self.texts()[0], "one revised")
        self.assertEqual(self.texts()[1:], ["two", "three", "four"])
        self.assertIsNone(todos.edit(self.team, self.member, 999, text="nope"))

    def test_edit_retargets_item_without_touching_text(self):
        first = self.start[0]
        todos.edit(self.team, self.member, first, item="W-99")
        self.assertEqual(todos.load(self.team, self.member)[0]["item"], "W-99")
        todos.edit(self.team, self.member, first, text="one again")
        self.assertEqual(todos.load(self.team, self.member)[0]["item"], "W-99")
        self.assertEqual(todos.load(self.team, self.member)[0]["text"], "one again")

    def test_edit_with_nothing_to_do_writes_nothing(self):
        first = self.start[0]
        before = self.pad()
        entry = todos.edit(self.team, self.member, first)
        self.assertEqual(entry["id"], first)
        self.assertEqual(self.pad(), before)

    def test_edit_truncates_to_max_text(self):
        first = self.start[0]
        entry = todos.edit(self.team, self.member, first, text="x" * (todos.MAX_TEXT + 25))
        self.assertEqual(len(entry["text"]), todos.MAX_TEXT)

    def test_editing_a_stale_closed_entry_rescues_it_from_the_sweep(self):
        doomed = self.start[2]
        self.age_closed(doomed, 48 * 3600)
        entry = todos.edit(self.team, self.member, doomed, text="three revived")
        self.assertEqual(entry["text"], "three revived")
        self.assertIn(doomed, self.ids(include_closed=True))

    # -- move ----------------------------------------------------------------

    def test_move_to_an_explicit_position(self):
        fourth = self.start[3]
        entry = todos.move(self.team, self.member, fourth, to=2)
        self.assertEqual(entry["id"], fourth)
        self.assertEqual(self.texts(), ["one", "four", "two", "three"])
        self.assertEqual([e["pos"] for e in todos.load(self.team, self.member)], [0, 1, 2, 3])
        self.assertIsNone(todos.move(self.team, self.member, 999, to=1))

    def test_move_clamps_to_the_ends(self):
        first = self.start[0]
        todos.move(self.team, self.member, first, to=99)      # past the end -> last
        self.assertEqual(self.ids()[-1], first)
        todos.move(self.team, self.member, first, to=-5)      # before the start -> first
        self.assertEqual(self.ids()[0], first)
        self.assertEqual(self.texts(), ["one", "two", "three", "four"])

    def test_move_up_and_down_by_one(self):
        third = self.start[2]
        todos.move(self.team, self.member, third, up=True)
        self.assertEqual(self.texts(), ["one", "three", "two", "four"])
        todos.move(self.team, self.member, self.ids()[0], up=True)      # already first
        self.assertEqual(self.texts()[0], "one")
        todos.move(self.team, self.member, self.ids()[1], down=True)   # three swaps back
        self.assertEqual(self.texts(), ["one", "two", "three", "four"])
        last = self.ids()[-1]
        todos.move(self.team, self.member, last, down=True)            # already last
        self.assertEqual(self.ids()[-1], last)

    def test_move_that_lands_where_it_is_changes_nothing(self):
        first = self.start[0]
        before = self.pad()
        entry = todos.move(self.team, self.member, first, to=1)
        self.assertEqual(entry["id"], first)
        self.assertEqual(self.pad(), before)

    def test_a_move_survives_the_next_write(self):
        """Every write re-sorts by ``pos``, so a move must stamp the new order.

        Leaving the old numbers on a moved list sorts the move straight back on
        the next save -- the pad looks reordered until anything else is written.
        """
        todos.move(self.team, self.member, self.start[3], to=1)
        todos.add(self.team, self.member, "five")
        self.assertEqual(self.texts(), ["four", "one", "two", "three", "five"])
        self.assertEqual([e["pos"] for e in todos.load(self.team, self.member)],
                         [0, 1, 2, 3, 4])

    # -- remove --------------------------------------------------------------

    def test_remove_takes_several_ids_and_renumbers(self):
        ids = self.start
        removed = todos.remove(self.team, self.member, [ids[0], ids[2]])
        self.assertEqual([e["id"] for e in removed], [ids[0], ids[2]])
        self.assertEqual(self.ids(), [ids[1], ids[3]])
        self.assertEqual([e["pos"] for e in todos.load(self.team, self.member)], [0, 1])
        self.assertEqual(todos.remove(self.team, self.member, [999]), [])

    def test_remove_does_not_reissue_a_spent_id(self):
        doomed = self.start
        todos.remove(self.team, self.member, doomed)
        self.assertEqual(self.ids(), [])
        fresh = todos.add(self.team, self.member, "after the wipe")
        self.assertEqual(fresh["id"] > max(doomed), True)

    # -- archive -------------------------------------------------------------

    def test_archive_moves_closed_entries_out_and_keeps_them(self):
        doomed = self.start[1]
        todos.set_status(self.team, self.member, doomed, "done")
        moved = todos.archive(self.team, self.member)
        self.assertEqual([e["id"] for e in moved], [doomed])
        self.assertEqual(self.ids(), [self.start[0], self.start[2], self.start[3]])
        kept = todos.archive_entries(self.team, self.member)
        self.assertEqual([e["id"] for e in kept], [doomed])
        self.assertIn("archived_at", kept[0])

    def test_archive_rescues_what_the_sweep_would_destroy(self):
        doomed = self.start[1]
        self.age_closed(doomed, 48 * 3600)
        moved = todos.archive(self.team, self.member)
        self.assertEqual([e["id"] for e in moved], [doomed])
        self.assertEqual([e["id"] for e in todos.archive_entries(self.team, self.member)], [doomed])
        self.assertNotIn(doomed, self.ids(include_closed=True))

    def test_archive_everything_takes_open_entries_too(self):
        ids = self.start
        moved = todos.archive(self.team, self.member, everything=True)
        self.assertEqual([e["id"] for e in moved], ids)
        self.assertEqual(self.ids(), [])
        self.assertEqual([e["id"] for e in todos.archive_entries(self.team, self.member)], ids)

    def test_archive_by_ids_takes_exactly_those(self):
        ids = self.start
        moved = todos.archive(self.team, self.member, ids=[ids[0], ids[3]])
        self.assertEqual([e["id"] for e in moved], [ids[0], ids[3]])
        self.assertEqual(self.ids(), [ids[1], ids[2]])

    def test_archive_dry_run_changes_nothing(self):
        doomed = self.start[1]
        self.age_closed(doomed, 48 * 3600)
        before = self.pad()
        moved = todos.archive(self.team, self.member, dry_run=True)
        self.assertEqual([e["id"] for e in moved], [doomed])
        self.assertEqual(self.pad(), before)
        self.assertEqual(todos.archive_entries(self.team, self.member), [])

    def test_archive_of_an_empty_selection_creates_no_file(self):
        self.assertEqual(todos.archive(self.team, self.member), [])
        self.assertFalse(todos.archive_path(self.team, self.member).exists())

    def test_archive_reservoir_is_bounded(self):
        doc = {"v": 1, "member": self.member,
               "entries": [{"id": 1000 + i, "text": "old", "archived_at": float(i)}
                           for i in range(todos.MAX_ARCHIVED)]}
        store.write_json(todos.archive_path(self.team, self.member), doc)
        todos.archive(self.team, self.member, everything=True)
        kept = [e["id"] for e in todos.archive_entries(self.team, self.member)]
        self.assertEqual(len(kept), todos.MAX_ARCHIVED)
        self.assertNotIn(1000, kept)
        self.assertEqual(sorted(self.start), sorted(set(kept) & set(self.start)))

    # -- prune ---------------------------------------------------------------

    def test_prune_reports_what_a_silent_write_takes(self):
        doomed = self.start[1]
        self.age_closed(doomed, 48 * 3600)
        removed = todos.prune(self.team, self.member, older_than_s=3600)
        self.assertEqual([e["id"] for e in removed], [doomed])
        self.assertNotIn(doomed, self.ids(include_closed=True))

    def test_prune_dry_run_keeps_the_entry(self):
        doomed = self.start[1]
        self.age_closed(doomed, 48 * 3600)
        removed = todos.prune(self.team, self.member, older_than_s=3600, dry_run=True)
        self.assertEqual([e["id"] for e in removed], [doomed])
        self.assertIn(doomed, self.ids(include_closed=True))

    def test_prune_age_is_a_dial_not_a_constant(self):
        doomed = self.start[0]
        self.age_closed(doomed, 2 * 3600)
        self.assertEqual(todos.prune(self.team, self.member, older_than_s=24 * 3600), [])
        self.assertEqual([e["id"] for e in todos.prune(self.team, self.member, older_than_s=3600)],
                         [doomed])

    # -- id syntax -----------------------------------------------------------

    def test_parse_ids_reads_ranges(self):
        self.assertEqual(todos.parse_ids("1,3,5-8"), [1, 3, 5, 6, 7, 8])
        self.assertEqual(todos.parse_ids(" 4 "), [4])
        self.assertEqual(todos.parse_ids("2-2"), [2])
        self.assertEqual(todos.parse_ids("9-7"), [7, 8, 9])
        self.assertEqual(todos.parse_ids("1,1,2"), [1, 2])
        self.assertEqual(todos.parse_ids(""), [])
        self.assertEqual(todos.parse_ids(None), [])

    def test_parse_ids_refuses_garbage_rather_than_guessing(self):
        for bad in ("abc", "1-", "-3", "1-2-3", "1,,x"):
            with self.assertRaises(ValueError):
                todos.parse_ids(bad)


class TodoCliTests(unittest.TestCase):
    def test_todo_round_trip_and_me_summary(self):
        from test_cmd_board import json_out, pane_api, run_cli

        with TempState() as ts:
            env = ts.env_with(HERDR_PANE_ID="w2:p1")
            api = pane_api()
            code, payload, err = json_out(run_cli(["--json", "todo", "add", "first step"], env, api))
            self.assertEqual(code, 0, err)
            self.assertEqual(payload["todo"]["id"], 1)
            code, payload, err = json_out(run_cli(["--json", "todo", "add", "second", "--item", "W-3"], env, api))
            self.assertEqual(code, 0, err)
            code, payload, err = json_out(run_cli(["--json", "todo"], env, api))
            self.assertEqual(code, 0, err)
            self.assertEqual(len(payload["todos"]), 2)
            code, out, err = run_cli(["me"], env, api)
            self.assertEqual(code, 0, err)
            self.assertIn("todos: 2 open (0 doing)", out)
            code, payload, err = json_out(run_cli(["--json", "todo", "start", "1"], env, api))
            self.assertEqual(payload["todo"]["status"], "doing")
            code, payload, err = json_out(run_cli(["--json", "todo", "done", "1"], env, api))
            self.assertEqual(payload["todo"]["status"], "done")
            code, payload, err = json_out(run_cli(["--json", "todo", "list", "--all"], env, api))
            self.assertEqual([e["status"] for e in payload["todos"]], ["done", "todo"])
            code, payload, err = json_out(run_cli(["--json", "todo", "clear", "--closed"], env, api))
            self.assertEqual(payload["cleared"], 1)

    def test_todo_from_human_refused(self):
        from test_cmd_board import json_out, run_cli

        with TempState() as ts:
            code, _, err = json_out(run_cli(["--json", "--team", "alpha", "todo", "add", "x"], ts.env))
            self.assertEqual(code, 3)
            self.assertEqual(err["code"], "not_a_member")


    def test_todo_lifecycle_over_the_cli(self):
        from test_cmd_board import json_out, pane_api, run_cli

        with TempState() as ts:
            env = ts.env_with(HERDR_PANE_ID="w2:p1")
            api = pane_api()
            for step in ("one", "two", "three"):
                code, _, err = json_out(run_cli(["--json", "todo", "add", step], env, api))
                self.assertEqual(code, 0, err)

            code, payload, err = json_out(run_cli(["--json", "todo", "edit", "2", "two revised"],
                                                  env, api))
            self.assertEqual(code, 0, err)
            self.assertEqual(payload["todo"]["text"], "two revised")

            code, payload, err = json_out(run_cli(["--json", "todo", "move", "3", "--to", "1"],
                                                  env, api))
            self.assertEqual(code, 0, err)
            self.assertEqual(payload["todo"]["pos"], 0)

            code, payload, err = json_out(run_cli(["--json", "todo"], env, api))
            self.assertEqual([e["text"] for e in payload["todos"]],
                             ["three", "one", "two revised"])

            code, _, err = json_out(run_cli(["--json", "todo", "done", "3"], env, api))
            self.assertEqual(code, 0, err)

            code, payload, err = json_out(run_cli(["--json", "todo", "archive"], env, api))
            self.assertEqual(code, 0, err)
            self.assertEqual([e["id"] for e in payload["archived"]], [3])

            code, payload, err = json_out(run_cli(["--json", "todo", "list", "--archived"],
                                                  env, api))
            self.assertEqual([e["id"] for e in payload["archived"]], [3])

            code, payload, err = json_out(run_cli(["--json", "todo", "rm", "--ids", "1,2",
                                                   "--dry-run"], env, api))
            self.assertEqual(code, 0, err)
            self.assertEqual([e["id"] for e in payload["would_remove"]], [1, 2])
            code, payload, err = json_out(run_cli(["--json", "todo"], env, api))
            self.assertEqual([e["id"] for e in payload["todos"]], [1, 2])

            code, payload, err = json_out(run_cli(["--json", "todo", "rm", "--ids", "1,2"],
                                                  env, api))
            self.assertEqual(code, 0, err)
            self.assertEqual([e["id"] for e in payload["removed"]], [1, 2])

            code, _, err = json_out(run_cli(["--json", "todo", "add", "after the wipe"],
                                            env, api))
            self.assertEqual(code, 0, err)
            code, _, err = json_out(run_cli(["--json", "todo", "done", "4"], env, api))
            self.assertEqual(code, 0, err)
            code, payload, err = json_out(run_cli(["--json", "todo", "prune", "--older-than", "24"],
                                                  env, api))
            self.assertEqual(code, 0, err)
            self.assertEqual(payload["pruned"], [])
            code, payload, err = json_out(run_cli(["--json", "todo", "list", "--all"], env, api))
            self.assertEqual([e["status"] for e in payload["todos"]], ["done"])

    def test_todo_lifecycle_refusals(self):
        from test_cmd_board import json_out, pane_api, run_cli

        with TempState() as ts:
            env = ts.env_with(HERDR_PANE_ID="w2:p1")
            api = pane_api()
            code, _, err = json_out(run_cli(["--json", "todo", "add", "one"], env, api))
            self.assertEqual(code, 0, err)
            # a refusal is either a usage error (rc 2, code "usage") or a team
            # error (rc 1, the named code) -- never a silent success.
            cases = ((["--json", "todo", "edit", "9", "nope"], 1, "todo_not_found"),
                     (["--json", "todo", "move", "1"], 2, "usage"),
                     (["--json", "todo", "move", "9", "--up"], 1, "todo_not_found"),
                     (["--json", "todo", "rm"], 2, "usage"),
                     (["--json", "todo", "rm", "--ids", "abc"], 2, "usage"),
                     (["--json", "todo", "edit", "--ids", "1,2", "x"], 2, "usage"),
                     (["--json", "todo", "edit", "1"], 2, "usage"))
            for argv, want_code, want_reason in cases:
                code, _, err = json_out(run_cli(argv, env, api))
                self.assertEqual(code, want_code, argv)
                self.assertEqual(err["code"], want_reason, argv)


if __name__ == "__main__":
    unittest.main()
