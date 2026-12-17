"""The task-type registry (W-222 / IT-1).

Closed vocabulary, specific default roles, a generic-only fill refused, and a
corrupt registry failing closed while a missing one only disables typed writes.
"""
import json
import unittest

from support import TempState

from herdr_team import task_types as TT


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)

    def test_a_missing_registry_has_no_types_but_does_not_crash(self):
        self.assertEqual(TT.load_registry(self.ts.team), {})
        with self.assertRaises(TT.TaskTypeError) as caught:
            TT.validate_type(self.ts.team, "build")
        self.assertEqual(caught.exception.code, "work_unknown_type")

    def test_seeding_writes_the_defaults_and_never_overwrites(self):
        path = TT.seed_registry(self.ts.team)
        types = TT.load_registry(self.ts.team)
        self.assertEqual(sorted(types), sorted(TT.DEFAULT_TYPES))
        self.assertNotIn("organizer", types["build"]["roles"],
                         "the default build roles are specific, not the generic role")
        path.write_text('{"v": 1, "types": {"mine": {"roles": ["x"]}}}', encoding="utf-8")
        TT.seed_registry(self.ts.team)
        self.assertEqual(sorted(TT.load_registry(self.ts.team)), ["mine"])

    def test_a_corrupt_registry_fails_closed(self):
        path = TT.registry_path(self.ts.team)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{ not json", encoding="utf-8")
        with self.assertRaises(TT.TaskTypeError) as caught:
            TT.load_registry(self.ts.team)
        self.assertEqual(caught.exception.code, "task_registry_corrupt")
        path.write_text('{"v": 1, "types": []}', encoding="utf-8")
        with self.assertRaises(TT.TaskTypeError):
            TT.load_registry(self.ts.team)

    def test_a_known_type_loads_and_an_unknown_one_is_refused(self):
        TT.seed_registry(self.ts.team)
        self.assertEqual(TT.validate_type(self.ts.team, "build")["roles"], ["builder"])
        with self.assertRaises(TT.TaskTypeError) as caught:
            TT.validate_type(self.ts.team, "nope")
        self.assertEqual(caught.exception.code, "work_unknown_type")

    def test_a_organizer_only_fill_is_refused(self):
        entry = TT.validate_type(self.ts.team, "build") if TT.seed_registry(self.ts.team) else {}
        with self.assertRaises(TT.TaskTypeError) as caught:
            TT.validate_fill({"roles": ["organizer"]}, ["organizer"])
        self.assertEqual(caught.exception.code, "work_fill_role_generic")

    def test_a_fill_role_must_be_named_by_the_type(self):
        entry = {"roles": ["builder"]}
        self.assertEqual(TT.validate_fill(entry, ["builder"]), ["builder"])
        with self.assertRaises(TT.TaskTypeError) as caught:
            TT.validate_fill(entry, ["lead"])
        self.assertEqual(caught.exception.code, "work_fill_role_unknown")
        with self.assertRaises(TT.TaskTypeError) as caught:
            TT.validate_fill(entry, [])
        self.assertEqual(caught.exception.code, "work_fill_empty")


if __name__ == "__main__":
    unittest.main()
