"""Task type and fill on a work item (W-223 / IT-2).

The fields replay from create/update events, an update is a real verb, and an
old log still loads (forward compatibility).
"""
import json
import threading
import unittest

from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli

from herdr_team import store, task_types as TT, work as W


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        TT.seed_registry(self.ts.team)

    def append(self, event):
        event.setdefault("v", W.WORK_VERSION)
        event.setdefault("at", "2026-12-14T00:00:00Z")
        with open(W.work_jsonl(self.ts.team), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event) + "\n")

    def test_create_carries_the_type_and_fill(self):
        self.append({"op": "create", "id": "W-1", "by": "a", "title": "t",
                     "task_type": "build", "fill": {"by": "role", "roles": ["builder"]}})
        item = W.load(self.ts.team)["W-1"]
        self.assertEqual(item.task_type, "build")
        self.assertEqual(item.fill, {"by": "role", "roles": ["builder"]})
        self.assertEqual(item.to_json()["task_type"], "build")

    def test_an_update_replaces_the_fill_and_can_clear_the_type(self):
        self.append({"op": "create", "id": "W-1", "by": "a", "title": "t",
                     "task_type": "build", "fill": {"by": "role", "roles": ["builder"]}})
        self.append({"op": "update", "id": "W-1", "by": "a", "task_type": "",
                     "fill": {"by": "open"}})
        item = W.load(self.ts.team)["W-1"]
        self.assertIsNone(item.task_type)
        self.assertEqual(item.fill, {"by": "open"})

    def test_an_old_event_without_the_fields_still_loads(self):
        self.append({"op": "create", "id": "W-1", "by": "a", "title": "t"})
        item = W.load(self.ts.team)["W-1"]
        self.assertIsNone(item.task_type)
        self.assertEqual(item.fill, {})

    def test_an_unknown_future_event_field_is_ignored(self):
        self.append({"op": "create", "id": "W-1", "by": "a", "title": "t",
                     "task_type": "build", "future_thing": {"x": 1}})
        self.assertEqual(W.load(self.ts.team)["W-1"].task_type, "build")


class CliTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        TT.seed_registry(self.ts.team)
        self.api = live_api()
        self.env = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1")

    def run_cli(self, *argv):
        return json_out(run_cli(["--json", "--team", "alpha", *argv], self.env, self.api))

    def test_add_with_a_type_and_fill_round_trips(self):
        code, payload, err = self.run_cli("work", "add", "Typed", "--to", "alpha-worker",
                                         "--type", "build", "--fill-role", "builder")
        self.assertEqual(code, 0, err)
        row = payload["work"]
        self.assertEqual((row["task_type"], row["fill"]["by"], row["fill"]["roles"]),
                         ("build", "role", ["builder"]))

    def test_an_unknown_type_is_refused(self):
        code, _payload, err = self.run_cli("work", "add", "Typed", "--type", "nope")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "work_unknown_type")

    def test_a_organizer_only_fill_is_refused_by_the_cli(self):
        code, _payload, err = self.run_cli("work", "add", "Typed", "--type", "review",
                                          "--fill-role", "organizer")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "work_fill_role_generic")

    def test_update_changes_the_type_and_the_fill(self):
        _code, payload, _err = self.run_cli("work", "add", "Typed", "--to", "alpha-worker")
        wid = payload["work"]["id"]
        code, payload, err = self.run_cli("work", "update", wid, "--type", "fix",
                                          "--fill-role", "analysis")
        self.assertEqual(code, 0, err)
        self.assertEqual((payload["work"]["task_type"], payload["work"]["fill"]["roles"]),
                         ("fix", ["analysis"]))
        notes = [r for r in store.BoardStore(self.ts.team).read()
                 if (r.get("work") or {}).get("id") == wid and (r.get("work") or {}).get("op") == "update"]
        self.assertEqual(len(notes), 1, "the update is announced on the board")

    def test_a_fill_team_must_exist(self):
        code, _payload, err = self.run_cli("work", "add", "Typed", "--fill-team", "no-such-team")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "work_team_unknown")

    def test_list_filters_by_type_and_by_fit(self):
        _c, mine, _e = self.run_cli("work", "add", "Mine", "--type", "build", "--fill-role", "builder")
        _c, theirs, _e = self.run_cli("work", "add", "Theirs", "--type", "fix", "--fill-role", "analysis")
        _c, open_, _e = self.run_cli("work", "add", "Open", "--type", "build")
        code, payload, err = self.run_cli("work", "list", "--type", "build")
        self.assertEqual(code, 0, err)
        self.assertEqual(sorted(r["id"] for r in payload["work"]), sorted([mine["work"]["id"], open_["work"]["id"]]))
        # alpha-worker (role worker) matches neither role fill, only the open one
        code, payload, err = self.run_cli("work", "list", "--ready", "--for-me")
        self.assertEqual(code, 0, err)
        self.assertEqual([r["id"] for r in payload["work"]], [open_["work"]["id"]],
                         "a role fill you do not match is hidden; an open one is not")


class FitGateTests(unittest.TestCase):
    """IT-3: the fill is enforced inside W.validate (under the lock) and the claim records who passed."""

    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        TT.seed_registry(self.ts.team, force=True, types={"job": {"description": "t", "roles": ["reviewer", "worker"]}})
        self.api = live_api()
        self.env = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1")

    def cli(self, *argv, env=None):
        return json_out(run_cli(["--json", "--team", "alpha", *argv], env or self.env, self.api))

    def add(self, *extra):
        code, payload, err = self.cli("work", "add", "Job", "--type", "job", *extra)
        self.assertEqual(code, 0, err)
        return payload["work"]["id"]

    def test_the_role_holder_claims_and_the_attempt_records_its_role(self):
        wid = self.add("--fill-role", "reviewer")
        code, payload, err = self.cli("work", "claim", wid)
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["work"]["attempt"]["owner"], "alpha-reviewer")
        events = [json.loads(l) for l in open(W.work_jsonl(self.ts.team), encoding="utf-8") if l.strip()]
        claim = [e for e in events if e.get("op") == "claim"][-1]
        self.assertEqual((claim["by_role"], claim["by_team"]), ("reviewer", "alpha"))

    def test_a_wrong_role_is_refused(self):
        wid = self.add("--fill-role", "worker")
        code, _payload, err = self.cli("work", "claim", wid)  # alpha-reviewer is not the worker
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "work_role_mismatch")
        wid2 = self.add("--fill-role", "reviewer")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "work_role_mismatch")

    def test_an_owned_item_is_still_taken(self):
        wid = self.add("--to", "alpha-worker")
        code, _payload, err = self.cli("work", "claim", wid)
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "work_taken")

    def test_the_wip_cap_refuses_a_fourth(self):
        for _ in range(W.WIP_LIMIT):
            wid = self.add()
            code, _payload, err = self.cli("work", "claim", wid)
            self.assertEqual(code, 0, err)
        wid = self.add()
        code, _payload, err = self.cli("work", "claim", wid)
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "work_wip_limit")

    def test_a_team_mismatch_is_refused(self):
        item = W.Item(id="W-9", title="t", requester="r", created_at="x",
                      fill={"by": "open", "team": "beta"})
        event = {"op": W.OP_CLAIM, "id": "W-9", "by": "alpha-worker", "at": "y",
                 "by_team": "alpha", "by_role": "worker"}
        with self.assertRaises(Exception) as caught:
            W.validate({"W-9": item}, event)
        self.assertEqual(getattr(caught.exception, "code", ""), "work_team_mismatch")


class AssignWipTests(unittest.TestCase):
    """SU-C3 assign-time WIP clause (synapse_upgrade 08 section 7 remainder):
    a manager assign must refuse when the assignee already holds the cap of
    in-progress items, exactly as a claim by that seat would. The held set is
    the claim-time one: other items the assignee owns with an open attempt.
    The fixture team has no manager member, so the assign is driven by the
    item's requester, which _require_manage admits for its own item.
    """

    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        TT.seed_registry(self.ts.team)
        self.api = live_api()
        self.env = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1")

    def cli(self, *argv, env=None):
        return json_out(run_cli(["--json", "--team", "alpha", *argv], env or self.env, self.api))

    def add(self):
        code, payload, err = self.cli("work", "add", "Job")
        self.assertEqual(code, 0, err)
        return payload["work"]["id"]

    def test_assign_to_a_seat_at_the_cap_is_refused(self):
        held = [self.add() for _ in range(W.WIP_LIMIT)]
        for wid in held:
            code, _p, err = self.cli("work", "assign", wid, "alpha-worker")
            self.assertEqual(code, 0, err)
            env = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p2")
            code, _p, err = self.cli("work", "claim", wid, env=env)
            self.assertEqual(code, 0, err)
        wid = self.add()
        code, _p, err = self.cli("work", "assign", wid, "alpha-worker")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "work_wip_limit")

    def test_assign_under_the_cap_is_allowed(self):
        for _ in range(W.WIP_LIMIT - 1):
            wid = self.add()
            code, _p, err = self.cli("work", "assign", wid, "alpha-worker")
            self.assertEqual(code, 0, err)
            env = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p2")
            code, _p, err = self.cli("work", "claim", wid, env=env)
            self.assertEqual(code, 0, err)
        wid = self.add()
        code, _p, err = self.cli("work", "assign", wid, "alpha-worker")
        self.assertEqual(code, 0, err)

    def test_reassigning_their_own_item_to_them_is_not_double_counted(self):
        held = [self.add() for _ in range(W.WIP_LIMIT)]
        for wid in held:
            code, _p, err = self.cli("work", "assign", wid, "alpha-worker")
            self.assertEqual(code, 0, err)
            env = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p2")
            code, _p, err = self.cli("work", "claim", wid, env=env)
            self.assertEqual(code, 0, err)
        code, _p, err = self.cli("work", "assign", held[0], "alpha-worker")
        self.assertEqual(code, 0, err)

    def test_validate_assign_directly(self):
        items = {}
        for n in range(W.WIP_LIMIT):
            it = W.Item(id="W-{}".format(n), title="t", requester="r", created_at="x")
            it.owner = "alpha-worker"
            it.attempts.append(W.Attempt(n=1, owner="alpha-worker", gen=1, claimed_at="y"))
            items[it.id] = it
        target = W.Item(id="W-T", title="t", requester="r", created_at="x")
        items[target.id] = target
        event = {"op": W.OP_ASSIGN, "id": "W-T", "by": "alpha-worker", "at": "z",
                 "owner": "alpha-worker"}
        with self.assertRaises(Exception) as caught:
            W.validate(items, event)
        self.assertEqual(getattr(caught.exception, "code", ""), "work_wip_limit")
        # Unassigning (owner cleared) is never capped.
        event["owner"] = None
        W.validate(items, event)


class ClaimIdentityLockingTests(unittest.TestCase):
    """D-4 (synapse_upgrade 08 section 5a): by_role/by_team are computed from
    the roster under team_lock, not stamped by the caller from a pre-lock read.

    The role edit is injected after the caller's stamp and before the append
    takes the lock -- the C-A3 window. Pre-fix, the demoted reviewer claims on
    the stale stamp, the promoted worker is refused on it, and a directly
    appended event carrying a lying by_role/by_team passes the gate it should
    fail.
    """

    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        TT.seed_registry(self.ts.team, force=True, types={"job": {"description": "t", "roles": ["reviewer", "worker"]}})
        self.api = live_api()
        self.env = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1")

    def cli(self, *argv, env=None):
        return json_out(run_cli(["--json", "--team", "alpha", *argv], env or self.env, self.api))

    def add(self, *extra):
        code, payload, err = self.cli("work", "add", "Job", "--type", "job", *extra)
        self.assertEqual(code, 0, err)
        return payload["work"]["id"]

    def _set_role(self, name, role):
        doc = store.RosterStore(self.ts.team).load()
        for member in doc.get("members") or []:
            if member.get("name") == name:
                member["role"] = role
        store.write_json(self.ts.team.team_json, doc)

    def _claim_with_role_edit(self, wid, name, new_role, env=None):
        from herdr_team import cmd_work
        original = cmd_work._native_append
        edited = []

        def wrapped(team, author, doc, event, before=None):
            if not edited:
                edited.append(True)
                self._set_role(name, new_role)
            return original(team, author, doc, event, before=before)

        cmd_work._native_append = wrapped
        try:
            return self.cli("work", "claim", wid, env=env)
        finally:
            cmd_work._native_append = original

    def _claim_events(self):
        with open(W.work_jsonl(self.ts.team), encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def test_a_role_demotion_between_stamp_and_append_is_honoured(self):
        wid = self.add("--fill-role", "reviewer")
        code, _payload, err = self._claim_with_role_edit(wid, "alpha-reviewer", "worker")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "work_role_mismatch")
        self.assertEqual([e for e in self._claim_events() if e.get("op") == "claim"], [])
        self.assertFalse(W.load(self.ts.team)[wid].owner)

    def test_a_role_promotion_between_stamp_and_append_is_honoured(self):
        wid = self.add("--fill-role", "reviewer")
        worker_env = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p2")  # alpha-worker
        code, _payload, err = self._claim_with_role_edit(wid, "alpha-worker", "reviewer", env=worker_env)
        self.assertEqual(code, 0, err)
        claims = [e for e in self._claim_events() if e.get("op") == "claim"]
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[-1]["by_role"], "reviewer")

    def test_append_recomputes_a_lying_by_role(self):
        wid = self.add("--fill-role", "reviewer")
        event = {"op": W.OP_CLAIM, "id": wid, "by": "alpha-worker", "gen": 1,
                 "by_role": "reviewer", "by_team": "alpha"}
        with self.assertRaises(Exception) as caught:
            W.append(self.ts.team, event)
        self.assertEqual(getattr(caught.exception, "code", ""), "work_role_mismatch")
        self.assertFalse(W.load(self.ts.team)[wid].owner)

    def test_append_recomputes_a_lying_by_team(self):
        code, payload, err = self.cli("work", "add", "Job", "--fill-team", "alpha")
        self.assertEqual(code, 0, err)
        wid = payload["work"]["id"]
        event = {"op": W.OP_CLAIM, "id": wid, "by": "alpha-reviewer", "gen": 1,
                 "by_role": "worker", "by_team": "beta"}
        _before, _after, stored = W.append(self.ts.team, event)
        self.assertEqual(stored["by_team"], "alpha")
        self.assertEqual(stored["by_role"], "reviewer")

    def test_two_racers_one_owner(self):
        wid = self.add("--fill-role", "reviewer")
        barrier = threading.Barrier(2)
        results = {}

        def attempt(name):
            event = {"op": W.OP_CLAIM, "id": wid, "by": name, "gen": 1,
                     "by_role": "reviewer", "by_team": "alpha"}
            barrier.wait(timeout=30)
            try:
                W.append(self.ts.team, event)
                results[name] = "claimed"
            except Exception as exc:  # noqa: BLE001 - the code is the assertion
                results[name] = getattr(exc, "code", type(exc).__name__)

        threads = [threading.Thread(target=attempt, args=(name,))
                   for name in ("alpha-reviewer", "alpha-worker")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(results["alpha-reviewer"], "claimed")
        self.assertIn(results["alpha-worker"], ("work_role_mismatch", "work_taken"))
        claims = [e for e in self._claim_events() if e.get("op") == "claim"]
        self.assertEqual(len(claims), 1)
        self.assertEqual((claims[0]["by"], claims[0]["by_role"]), ("alpha-reviewer", "reviewer"))
        self.assertEqual(W.load(self.ts.team)[wid].owner, "alpha-reviewer")


class CorruptRegistryTests(unittest.TestCase):
    """Case 5 (02 C-8): a registry that exists but cannot be read fails closed
    as corrupt -- never silently as empty (unadopted)."""

    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.api = live_api()
        self.env = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1")

    def cli(self, *argv):
        return json_out(run_cli(["--json", "--team", "alpha", *argv], self.env, self.api))

    def test_unreadable_registry_fails_closed_not_as_empty(self):
        TT.registry_path(self.ts.team).write_text("{not json", encoding="utf-8")
        with self.assertRaises(Exception) as caught:
            TT.load_registry(self.ts.team)
        self.assertEqual(getattr(caught.exception, "code", ""), "task_registry_corrupt")
        code, _payload, err = self.cli("work", "add", "Typed", "--type", "build")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "task_registry_corrupt")

    def test_a_registry_without_a_types_map_is_corrupt(self):
        TT.registry_path(self.ts.team).write_text('{"v": 1}', encoding="utf-8")
        with self.assertRaises(Exception) as caught:
            TT.load_registry(self.ts.team)
        self.assertEqual(getattr(caught.exception, "code", ""), "task_registry_corrupt")

    def test_a_missing_registry_is_unadopted_not_corrupt(self):
        code, _payload, err = self.cli("work", "add", "Typed", "--type", "build")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "work_unknown_type")


if __name__ == "__main__":
    unittest.main()


