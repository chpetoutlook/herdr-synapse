"""P4 observability: retention sweep, DLQ inspection, transition stream, status JSON.

The queue log is the audit trail (C-OBS-03), so the sweep, the dead-letter
inspection and ``queue history`` all read the same file. The tests drive the
retention sweep against a real queue over ``TempState`` and the CLI surfaces
through ``cli.main`` the way the operator would.
"""
from __future__ import annotations

import time
import unittest

from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli

from herdr_team import prompt_queue_jsonl as S
from herdr_team import store
from herdr_team.prompt_queue import PromptQueue
from herdr_team.queue_archive import (
    ARCHIVE_INTERVAL_S,
    QUEUE_ARCHIVE_DEFAULTS,
    QueueArchive,
    archive_config,
    inspect_dlq,
    transition_stream,
)

REVIEWER = "alpha-reviewer"
WORKER = "alpha-worker"
T0 = 1_800_000_000.0


class Rig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.now = T0

    def configure_queue(self, **cfg):
        doc = store.read_json(self.ts.team.team_json)
        doc.setdefault("config", {})["queue"] = dict(cfg)
        store.write_json(self.ts.team.team_json, doc)

    def q(self, **kw):
        kw.setdefault("now", lambda: self.now)
        return PromptQueue(self.ts.team, **kw)

    def roster(self):
        return store.read_json(self.ts.team.team_json)

    def archive(self, **kw):
        kw.setdefault("now", lambda: self.now)
        return QueueArchive(**kw)

    def completed(self, prompt="done work", member=REVIEWER, at=None):
        """A COMPLETED item, completed at ``at`` (defaults to the current clock)."""
        if at is not None:
            self.now = at
        q = self.q()
        item = q.enqueue(prompt, target_member=member)
        q.next_for_member(member)
        q.mark_completed(item["id"], response="ok")
        return item

    def stored(self, item):
        return S.load(self.ts.team).items[item["id"]]

    def cli(self, *argv, pane=None):
        overrides = {"HERDR_PANE_ID": pane} if pane else {}
        return json_out(run_cli(["--json"] + list(argv), env_no_daemon(self.ts, **overrides), live_api()))

    def ok(self, result):
        code, payload, err = result
        self.assertEqual(code, 0, err)
        return payload


class RetentionSweep(Rig):
    def test_a_completed_item_past_the_ttl_archives(self):
        item = self.completed(at=T0)
        self.now = T0 + 31 * 86400
        moved = self.archive().archive_tick(self.ts.team, self.roster())
        self.assertEqual([m.item_id for m in moved], [item["id"]])
        stored = self.stored(item)
        self.assertEqual(stored["status"], S.STATUS_ARCHIVED)
        self.assertIsNotNone(stored["archived_at"])
        self.assertEqual(stored["completed_at"] is not None, True)   # history kept

    def test_a_completed_item_inside_the_ttl_is_left_alone(self):
        item = self.completed(at=T0)
        self.now = T0 + 29 * 86400
        self.assertEqual(self.archive().archive_tick(self.ts.team, self.roster()), [])
        self.assertEqual(self.stored(item)["status"], S.STATUS_COMPLETED)

    def test_archived_items_leave_the_default_listing(self):
        item = self.completed(at=T0)
        self.now = T0 + 31 * 86400
        self.archive().archive_tick(self.ts.team, self.roster())
        q = self.q()
        self.assertEqual(q.list(), [])
        self.assertEqual([i["id"] for i in q.list(include_archived=True)], [item["id"]])
        self.assertEqual([i["id"] for i in q.list(status=S.STATUS_ARCHIVED)], [item["id"]])

    def test_the_ttl_comes_from_the_team_config(self):
        self.configure_queue(completed_ttl_days=1)
        item = self.completed(at=T0)
        self.now = T0 + 2 * 86400
        moved = self.archive().archive_tick(self.ts.team, self.roster())
        self.assertEqual([m.item_id for m in moved], [item["id"]])
        self.assertEqual(archive_config(self.roster())["completed_ttl_days"], 1)

    def test_zero_means_keep_forever(self):
        self.configure_queue(completed_ttl_days=0)
        item = self.completed(at=T0)
        self.now = T0 + 3650 * 86400
        self.assertEqual(self.archive().archive_tick(self.ts.team, self.roster()), [])
        self.assertEqual(self.stored(item)["status"], S.STATUS_COMPLETED)

    def test_working_items_are_never_archived(self):
        q = self.q()
        pending = q.enqueue("still waiting", target_member=REVIEWER)
        dead = q.enqueue("doomed", target_member=WORKER)
        q.dead_letter(dead["id"], "ttl expired")
        self.now = T0 + 3650 * 86400
        self.assertEqual(self.archive().archive_tick(self.ts.team, self.roster()), [])
        self.assertEqual(self.stored(pending)["status"], S.STATUS_PENDING)
        self.assertEqual(self.stored(dead)["status"], S.STATUS_DEAD_LETTER)

    def test_every_session_shares_the_team_retention(self):
        item = self.completed(at=T0)
        night = self.q(session="night")
        nitem = night.enqueue("night work", target_member=REVIEWER)
        night.next_for_member(REVIEWER)
        night.mark_completed(nitem["id"])
        self.now = T0 + 31 * 86400
        moved = self.archive().archive_tick(self.ts.team, self.roster())
        self.assertEqual([m.item_id for m in moved], [item["id"], nitem["id"]])
        self.assertEqual({self.stored(i)["status"] for i in (item, nitem)}, {S.STATUS_ARCHIVED})

    def test_the_sweep_is_gated_by_its_interval(self):
        item = self.completed(at=T0)
        self.now = T0 + 31 * 86400
        sweep = self.archive()
        self.assertEqual(len(sweep.archive_tick(self.ts.team, self.roster())), 1)
        self.assertEqual(sweep.archive_tick(self.ts.team, self.roster()), [])   # not due yet
        self.assertEqual(ARCHIVE_INTERVAL_S, 3600)

    def test_defaults_fill_in_and_bad_values_are_safe(self):
        self.assertEqual(archive_config({}), QUEUE_ARCHIVE_DEFAULTS)
        cfg = archive_config({"config": {"queue": {"completed_ttl_days": "soon"}}})
        self.assertEqual(cfg["completed_ttl_days"], 30)      # unparseable -> default, not forever
        cfg = archive_config({"config": {"queue": {"completed_ttl_days": -7}}})
        self.assertEqual(cfg["completed_ttl_days"], 0)       # negative -> forever


class DeadLetterInspection(Rig):
    def test_the_dlq_lists_items_with_their_reasons(self):
        q = self.q()
        a = q.enqueue("a", target_member=REVIEWER)
        b = q.enqueue("b", target_member=REVIEWER)
        c = q.enqueue("c", target_member=WORKER)
        q.dead_letter(a["id"], "ttl expired")
        q.dead_letter(b["id"], "ttl expired")
        q.dead_letter(c["id"], "drained")
        dlq = inspect_dlq(self.ts.team)
        self.assertEqual(dlq["total"], 3)
        self.assertEqual(dlq["by_reason"], {"drained": 1, "ttl expired": 2})
        self.assertEqual([i["id"] for i in dlq["items"]], [a["id"], b["id"], c["id"]])

    def test_a_live_item_is_not_in_the_dlq(self):
        self.q().enqueue("fine", target_member=REVIEWER)
        self.assertEqual(inspect_dlq(self.ts.team)["total"], 0)

    def test_the_dlq_can_be_scoped_to_a_session(self):
        q = self.q()
        item = q.enqueue("a", target_member=REVIEWER)
        q.dead_letter(item["id"], "ttl expired")
        night = self.q(session="night")
        nitem = night.enqueue("b", target_member=REVIEWER)
        night.dead_letter(nitem["id"], "drained")
        self.assertEqual([i["id"] for i in inspect_dlq(self.ts.team)["items"]], [item["id"], nitem["id"]])
        self.assertEqual([i["id"] for i in inspect_dlq(self.ts.team, session="night")["items"]], [nitem["id"]])


class TransitionStream(Rig):
    def test_the_log_is_a_numbered_transition_stream(self):
        q = self.q()
        item = q.enqueue("x", target_member=REVIEWER)
        q.next_for_member(REVIEWER)
        q.mark_delivered(item["id"], {"adapter": "test"})
        q.mark_completed(item["id"], response="ok")
        events = transition_stream(self.ts.team)
        self.assertEqual([e["op"] for e in events], ["enqueue", "claim", "deliver", "complete"])
        self.assertEqual([e["seq"] for e in events], [1, 2, 3, 4])
        self.assertTrue(all(e["id"] == item["id"] for e in events))

    def test_since_seq_pages_forward(self):
        q = self.q()
        q.enqueue("a", target_member=REVIEWER)
        q.enqueue("b", target_member=REVIEWER)
        tail = transition_stream(self.ts.team, since_seq=1)
        self.assertEqual([e["seq"] for e in tail], [2])

    def test_filters_apply_before_the_limit(self):
        q = self.q()
        a = q.enqueue("a", target_member=REVIEWER)
        b = q.enqueue("b", target_member=REVIEWER)
        q.cancel(b["id"], "nope")
        only = transition_stream(self.ts.team, item_id=a["id"])
        self.assertEqual([e["op"] for e in only], ["enqueue"])
        cancels = transition_stream(self.ts.team, op=S.OP_CANCEL)
        self.assertEqual([e["id"] for e in cancels], [b["id"]])
        first = transition_stream(self.ts.team, limit=1)
        self.assertEqual(len(first), 1)


class StatusJson(Rig):
    def test_status_exposes_the_documented_fields(self):
        payload = self.ok(self.cli("queue", "submit", "a", "--priority", "2", pane="w2:p2"))
        status = self.ok(self.cli("queue", "status", pane="w2:p2"))
        for key in ("depth", "pending", "in_flight", "delivered", "completed_24h",
                    "dead_letter", "archived", "by_priority"):
            self.assertIn(key, status)
        self.assertEqual(status["depth"], 1)
        self.assertEqual(status["by_priority"], {"2": 1})

    def test_same_name_status_reports_dlq_details(self):
        item = self.ok(self.cli("queue", "submit", "a", pane="w2:p2"))
        self.ok(self.cli("queue", "cancel", str(item["id"]), "--reason", "nope", pane="w2:p2"))
        status = self.ok(self.cli("queue", "status", "--dlq", pane="w2:p2"))
        self.assertEqual(status["dead_letter"], 1)
        self.assertEqual(status["dlq"]["total"], 1)
        self.assertEqual(status["dlq"]["by_reason"], {"nope": 1})
        plain = self.ok(self.cli("queue", "status", pane="w2:p2"))
        self.assertNotIn("dlq", plain)

    def test_history_verb_pages_the_transition_log(self):
        item = self.ok(self.cli("queue", "submit", "a", pane="w2:p2"))
        self.ok(self.cli("queue", "cancel", str(item["id"]), "--reason", "nope", pane="w2:p2"))
        payload = self.ok(self.cli("queue", "history", pane="w2:p2"))
        self.assertEqual([e["op"] for e in payload["events"]], ["enqueue", "cancel"])
        cancels = self.ok(self.cli("queue", "history", "--op", "cancel", pane="w2:p2"))
        self.assertEqual([e["id"] for e in cancels["events"]], [item["id"]])
        page = self.ok(self.cli("queue", "history", "--since-seq", "1", pane="w2:p2"))
        self.assertEqual([e["seq"] for e in page["events"]], [2])


class ArchiveVerb(Rig):
    def test_archive_defaults_to_the_team_ttl(self):
        self.configure_queue(completed_ttl_days=1)
        item = self.completed(at=time.time() - 2 * 86400)   # the CLI uses the wall clock
        payload = self.ok(self.cli("queue", "archive"))
        self.assertEqual(payload["completed_ttl_days"], 1)
        self.assertEqual(payload["archived"], 1)
        self.assertEqual(self.stored(item)["status"], S.STATUS_ARCHIVED)

    def test_forever_ttl_archives_nothing(self):
        self.configure_queue(completed_ttl_days=0)
        item = self.completed(at=T0)
        payload = self.ok(self.cli("queue", "archive"))
        self.assertEqual(payload["archived"], 0)
        self.assertEqual(self.stored(item)["status"], S.STATUS_COMPLETED)

    def test_a_worker_may_not_archive(self):
        self.completed(at=T0)
        code, _payload, err = self.cli("queue", "archive", pane="w2:p2")
        self.assertEqual(code, 1)   # EXIT_REFUSED, as cmd_queue's own pause test
        self.assertEqual(err["code"], "queue_not_authorized")


if __name__ == "__main__":
    unittest.main()
