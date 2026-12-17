"""Work notes: annotations attached to an item without claiming it."""
from __future__ import annotations

import unittest
from unittest import mock

from herdr_team import work as W
from herdr_team import work_store as WS

from test_work import Rig


class NoteLedger(unittest.TestCase):
    """The event and its replay, without the CLI."""

    def test_a_note_replays_with_positional_numbers(self):
        from support import TempState

        with TempState() as ts:
            W.append(ts.team, {"op": W.OP_CREATE, "id": "W-1", "title": "T", "by": "human",
                               "at": "2026-12-11T05:00:00Z"})
            for text in ("first", "second"):
                W.append(ts.team, {"op": W.OP_NOTE, "id": "W-1", "by": "alpha-reviewer",
                                   "at": "2026-12-11T06:00:0{}Z".format(len(text)), "text": text})
            item = W.load(ts.team)["W-1"]
            self.assertEqual([n["n"] for n in item.notes], [1, 2])
            self.assertEqual([n["text"] for n in item.notes], ["first", "second"])
            self.assertNotIn("notes", item.to_json(), "queue rows must not carry notes")
        # A note for an item that does not exist is ignored, never fatal.
        items = {}
        W._apply(items, {"op": W.OP_NOTE, "id": "W-9", "by": "x",
                         "at": "2026-12-11T06:00:00Z", "text": "hi"})
        self.assertEqual(items, {})


class NoteNative(unittest.TestCase):
    """The bead comment round trip."""

    def test_the_comment_round_trips(self):
        event = {"op": W.OP_NOTE, "by": "runner2", "at": "2026-12-11T06:00:00Z",
                 "text": "gate suite needs the env fix", "refs": ["src/gate.py"]}
        comment = WS._native_comment(event, "runner2")
        self.assertTrue(comment.startswith("NOTE: runner2: "))
        self.assertIn("refs: src/gate.py", comment)
        parsed = WS.parse_native_comments([{"text": comment, "created_at": "2026-12-11T06:00:00Z"}])
        self.assertEqual(parsed["notes"], [{"at": "2026-12-11T06:00:00Z", "by": "runner2",
                                            "text": "gate suite needs the env fix",
                                            "refs": ["src/gate.py"], "n": 1}])
        self.assertIsNone(parsed["status"], "a note is not a status move")

    def test_a_rebuild_emits_the_note(self):
        item = W.Item(id="W-1", title="T", requester="human", created_at="2026-12-11T05:00:00Z",
                      notes=[{"n": 1, "at": "2026-12-11T06:00:00Z", "by": "runner2",
                              "text": "hello", "refs": []}])
        events = WS._replay_events(item)
        notes = [e for e in events if e.get("op") == W.OP_NOTE]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["text"], "hello")
        self.assertEqual(notes[0]["by"], "runner2")


class NoteCli(Rig):
    """The CLI: add without claiming, list across items, bounded show."""

    def add_item(self, title="Something", *extra):
        return self.ok(self.human("work", "add", title, *extra))["work"]["id"]

    def test_a_member_notes_an_item_it_does_not_own(self):
        wid = self.add_item()
        payload = self.ok(self.reviewer("work", "note", "add", wid,
                                       "looks like a gate issue", "--ref", "src/gate.py"))
        self.assertEqual(payload["note"]["n"], 1)
        self.assertEqual(payload["note"]["by"], "alpha-reviewer")
        self.assertEqual(payload["note"]["refs"], ["src/gate.py"])
        payload = self.ok(self.worker("work", "note", "add", wid, "checked, not the gate"))
        self.assertEqual(payload["note"]["n"], 2)
        shown = self.ok(self.reviewer("work", "show", wid))
        self.assertEqual([n["text"] for n in shown["work"]["notes"]],
                         ["looks like a gate issue", "checked, not the gate"])
        self.assertEqual(shown["work"]["notes_total"], 2)
        code, payload, _ = self.cli(["work", "show", wid])
        self.assertEqual([n["n"] for n in payload["work"]["notes"]], [1, 2])

    def test_a_note_does_not_claim_or_move_the_item(self):
        wid = self.add_item()
        before = self.ok(self.human("work", "show", wid))["work"]
        self.ok(self.reviewer("work", "note", "add", wid, "just noting"))
        after = self.ok(self.human("work", "show", wid))["work"]
        self.assertEqual(after["status"], before["status"])
        self.assertEqual(after["owner"], before["owner"])
        self.assertIsNone(after["attempt"])

    def test_list_filters_by_item_owner_and_epic(self):
        epic = self.add_item("Epic")
        child = self.add_item("Child", "--epic", epic)
        other = self.add_item("Other")
        self.ok(self.reviewer("work", "note", "add", child, "on the child"))
        self.ok(self.worker("work", "note", "add", other, "on the other"))
        rows = self.ok(self.reviewer("work", "note", "list", "--owner", "me"))["notes"]
        self.assertEqual([r["work"] for r in rows], [child])
        rows = self.ok(self.reviewer("work", "note", "list", "--item", other))["notes"]
        self.assertEqual([r["work"] for r in rows], [other])
        rows = self.ok(self.reviewer("work", "note", "list", "--epic", epic))["notes"]
        self.assertEqual([r["work"] for r in rows], [child])
        rows = self.ok(self.reviewer("work", "note", "list", "--since", "2999-01-01T00:00:00Z"))["notes"]
        self.assertEqual(rows, [])
        rows = self.ok(self.reviewer("work", "note", "list", "--limit", "1"))["notes"]
        self.assertEqual(len(rows), 1)

    def test_queue_rows_do_not_carry_notes(self):
        wid = self.add_item()
        self.ok(self.reviewer("work", "note", "add", wid, "a note"))
        rows = self.ok(self.reviewer("work", "list", "--all"))["work"]
        row = [r for r in rows if r["id"] == wid][0]
        self.assertNotIn("notes", row)

    def test_the_cap_refuses_before_writing(self):
        wid = self.add_item()
        with mock.patch.object(W, "MAX_NOTES", 1):
            self.ok(self.reviewer("work", "note", "add", wid, "one"))
            code, _, err = self.reviewer("work", "note", "add", wid, "two")
            self.assertEqual(code, 1)
            self.assertEqual(err["code"], "work_notes_full")
        self.assertEqual(len(self.ok(self.human("work", "show", wid))["work"]["notes"]), 1)

    def test_marker_text_is_refused(self):
        wid = self.add_item()
        code, _, err = self.reviewer("work", "note", "add", wid, "[herdr-team nudge] hi")
        self.assertEqual(code, 4)
        self.assertEqual(err["code"], "echo_rejected")

    def test_an_unknown_item_is_refused(self):
        code, _, err = self.reviewer("work", "note", "add", "W-999", "hi")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "work_not_found")


if __name__ == "__main__":
    unittest.main()
