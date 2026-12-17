"""P5 advanced: batch semantics, linked-team routing, and the completion webhook.

Three surfaces, three things to pin:

* ``submit-batch`` is N independent items sharing a ``batch_id`` for grouping
  only - their ``correlation_id``\\ s are unique, so one retrying does not touch
  the others (DesignArtifact's "Explicit ``batch_id`` label (not correlation_id)").
* ``--member team:<other>`` puts the prompt in the *other* team's queue, aimed
  at that team's manager, only when a link is active (C-AUTH-03).
* ``QueueWebhook`` signs the exact body with HMAC-SHA256, never includes the
  prompt text, and delivers off the calling thread (C-WHB-01..04).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import unittest

from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli
from test_links import A_MANAGER, B_MANAGER, Rig as TwoTeamRig, set_manager

from herdr_team import prompt_queue_jsonl as S
from herdr_team import store
from herdr_team.prompt_queue import PromptQueue
from herdr_team.queue_webhook import (
    SIGNATURE_HEADER,
    QueueWebhook,
    WEBHOOK_DEFAULTS,
    build_payload,
    sign,
    webhook_config,
)

REVIEWER = "alpha-reviewer"   # alpha's manager in TwoTeamRig
WORKER = "alpha-worker"


class Rig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)

    def configure_queue(self, team="alpha", **cfg):
        path = self.ts.session.team(team).team_json
        doc = store.read_json(path)
        doc.setdefault("config", {})["queue"] = dict(cfg)
        store.write_json(path, doc)

    def roster(self, team="alpha"):
        return store.read_json(self.ts.session.team(team).team_json)

    def q(self, team="alpha", **kw):
        return PromptQueue(self.ts.session.team(team), now=lambda: 1_800_000_000.0, **kw)

    def cli(self, *argv, pane=None, api=None):
        overrides = {"HERDR_PANE_ID": pane} if pane else {}
        return json_out(run_cli(["--json"] + list(argv), env_no_daemon(self.ts, **overrides), api or live_api()))

    def ok(self, result):
        code, payload, err = result
        self.assertEqual(code, 0, err)
        return payload

    def items(self, team="alpha"):
        return S.load(self.ts.session.team(team)).items

    def terminal(self, team="alpha", member=REVIEWER, fail=False):
        q = self.q(team)
        item = q.enqueue("work", target_member=member)
        q.next_for_member(member)
        if fail:
            q.dead_letter(item["id"], "ttl expired")
        else:
            q.mark_completed(item["id"], response="ok")
        return item


class BatchSemantics(Rig):
    def write_batch(self, prompts):
        path = self.ts.tmp / "batch.json"
        path.write_text(json.dumps(prompts), encoding="utf-8")
        return path

    def test_a_batch_is_n_items_sharing_a_batch_id(self):
        path = self.write_batch(["one", "two", "three"])
        payload = self.ok(self.cli("queue", "submit-batch", "--prompts-file", str(path), "--member", WORKER, pane="w2:p2"))
        self.assertEqual(len(payload["items"]), 3)
        ids = [i["id"] for i in payload["items"]]
        self.assertEqual(len(set(ids)), 3)                       # N items, not one with N prompts
        self.assertEqual({i["batch_id"] for i in payload["items"]}, {payload["batch_id"]})
        corr = [i["correlation_id"] for i in payload["items"]]
        self.assertEqual(len(set(corr)), 3)                      # each its own idempotency key
        self.assertEqual(corr, ["{}:{}".format(payload["batch_id"], n) for n in range(3)])

    def test_resubmitting_a_batch_is_idempotent_per_item(self):
        path = self.write_batch(["one", "two"])
        first = self.ok(self.cli("queue", "submit-batch", "--prompts-file", str(path), "--batch-id", "b-fixed", pane="w2:p2"))
        again = self.ok(self.cli("queue", "submit-batch", "--prompts-file", str(path), "--batch-id", "b-fixed", pane="w2:p2"))
        self.assertEqual([i["id"] for i in first["items"]], [i["id"] for i in again["items"]])
        self.assertEqual(len(self.items()), 2)

    def test_one_items_failure_does_not_touch_its_batch_siblings(self):
        path = self.write_batch(["one", "two"])
        batch = self.ok(self.cli("queue", "submit-batch", "--prompts-file", str(path), "--member", WORKER, pane="w2:p2"))
        a, b = batch["items"]
        q = PromptQueue(self.ts.session.team("alpha"))   # the CLI stamped the wall clock
        q.next_for_member(WORKER)
        q.dead_letter(a["id"], "ttl expired")
        self.assertEqual(self.items()[a["id"]]["status"], S.STATUS_DEAD_LETTER)
        self.assertEqual(self.items()[b["id"]]["status"], S.STATUS_PENDING)
        self.assertEqual([i["id"] for i in q.list(batch_id=batch["batch_id"])], [a["id"], b["id"]])

    def test_batch_to_another_team_is_refused(self):
        code, _payload, err = self.cli("queue", "submit-batch", "--prompts-file", "nope.json", "--member", "team:beta", pane="w2:p2")
        self.assertNotEqual(code, 0)


class LinkedTeamRouting(TwoTeamRig):
    """TwoTeamsRig owns ``cli``; here it only needs an ``ok`` helper."""

    def ok(self, result):
        code, payload, err = result
        self.assertEqual(code, 0, err)
        return payload

    def as_manager(self):
        return env_no_daemon(self.ts)

    def manager_cli(self, argv):
        """The operator acts on alpha explicitly: two teams make an unqualified hint ambiguous."""
        return self.cli(["--team", "alpha"] + argv, env=self.as_manager())

    def items(self, team):
        return S.load(self.ts.session.team(team)).items

    def test_a_linked_manager_queues_into_the_other_team(self):
        self.link()
        payload = self.ok(self.manager_cli(["queue", "submit", "take a look", "--member", "team:beta"]))
        self.assertEqual(payload["member"], B_MANAGER)
        self.assertEqual(payload["origin"], "team:alpha")
        self.assertEqual(payload["metadata"]["link_from"], "alpha")
        self.assertEqual(self.items("alpha"), {})                 # nothing filed locally
        self.assertEqual([i["id"] for i in self.items("beta").values()], [payload["id"]])

    def test_an_unlinked_team_is_refused(self):
        # Links are on by default: the opt-out is an explicit unlink, which
        # records a broken entry. The prompt is then refused, never rerouted.
        from herdr_team import links as _links
        _links.unlink(self.ts.session, "alpha", "beta", "human")
        code, _payload, err = self.manager_cli(["queue", "submit", "x", "--member", "team:beta"])
        self.assertNotEqual(code, 0)
        self.assertEqual(err["code"], "link_broken")

    def test_a_non_manager_member_may_speak_across_a_link(self):
        # Operator decision 2026-12-11: membership, not the manager seat, is
        # what a cross-team message needs; it still lands with beta's manager.
        self.link()
        worker_env = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p2")   # alpha-worker, not the manager
        payload = self.ok(self.cli(["--team", "alpha", "queue", "submit", "x", "--member", "team:beta"], env=worker_env))
        self.assertEqual(payload["member"], B_MANAGER)
        self.assertEqual(payload["origin"], "team:alpha")

    def test_a_team_cannot_be_told_to_prompt_itself(self):
        self.link()
        code, _payload, err = self.manager_cli(["queue", "submit", "x", "--member", "team:alpha"])
        self.assertEqual(err["code"], "team_self_target")


class WebhookPayloadAndSignature(Rig):
    def test_the_signature_is_hmac_sha256_over_the_exact_body(self):
        body = b'{"id": 7}'
        sig = sign("topsecret", body)
        wanted = "sha256=" + hmac.new(b"topsecret", body, hashlib.sha256).hexdigest()
        self.assertEqual(sig, wanted)

    def test_the_payload_never_carries_the_prompt(self):
        item = self.terminal()
        payload = build_payload("alpha", self.items()[item["id"]], event="completed")
        self.assertNotIn("prompt", payload)
        self.assertEqual(set(payload), {"id", "team", "member", "session", "status",
                                        "completed_at", "response", "delivery_evidence"})
        self.assertEqual(payload["response"], "ok")

    def test_config_defaults_and_sanitising(self):
        self.assertEqual(webhook_config({}), WEBHOOK_DEFAULTS)
        cfg = webhook_config({"config": {"queue": {"webhook_events": "completed",
                                                   "webhook_timeout_s": 0,
                                                   "webhook_max_retries": -2}}})
        self.assertEqual(cfg["webhook_events"], ["completed"])
        self.assertEqual(cfg["webhook_timeout_s"], 1)
        self.assertEqual(cfg["webhook_max_retries"], 0)


class WebhookDelivery(Rig):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.responses = []
        self.slept = []

    def sender(self, url, body, headers, timeout):
        self.calls.append((url, body, dict(headers), timeout))
        outcome = self.responses.pop(0) if self.responses else True
        if outcome is not True:
            raise RuntimeError(outcome)
        return 200

    def webhook(self):
        return QueueWebhook(sender=self.sender, sleep=self.slept.append)

    def test_a_completion_is_delivered_signed_and_off_the_log(self):
        self.configure_queue(webhook_url="https://example.test/hook", webhook_secret="s3cr3t")
        item = self.terminal()
        hook = self.webhook()
        since, events = hook.notify_transitions(self.ts.team, self.roster(), since_seq=0)
        self.assertEqual([e["id"] for e in events], [item["id"]])
        self.assertTrue(hook.drain())
        [(url, body, headers, timeout)] = self.calls
        self.assertEqual(url, "https://example.test/hook")
        self.assertEqual(timeout, 10)
        self.assertNotIn(b'"prompt"', body)
        self.assertEqual(headers[SIGNATURE_HEADER], sign("s3cr3t", body))
        self.assertEqual(json.loads(body)["id"], item["id"])

    def test_the_event_name_filters_what_fires(self):
        self.configure_queue(webhook_url="https://example.test/hook",
                             webhook_events=["dead-letter"])
        done = self.terminal()
        failed = self.terminal(member=WORKER, fail=True)
        hook = self.webhook()
        _since, events = hook.notify_transitions(self.ts.team, self.roster(), since_seq=0)
        self.assertEqual([e["id"] for e in events], [failed["id"]])
        self.assertNotEqual(done["id"], failed["id"])

    def test_no_url_means_no_delivery_and_no_work(self):
        hook = self.webhook()
        _since, events = hook.notify_transitions(self.ts.team, self.roster(), since_seq=0)
        self.assertEqual(events, [])
        self.assertEqual(self.calls, [])

    def test_since_seq_makes_a_second_tick_cheap(self):
        self.configure_queue(webhook_url="https://example.test/hook", webhook_events=["completed"])
        self.terminal()
        hook = self.webhook()
        since, first = hook.notify_transitions(self.ts.team, self.roster(), since_seq=0)
        self.assertEqual(len(first), 1)
        again, second = hook.notify_transitions(self.ts.team, self.roster(), since_seq=since)
        self.assertEqual(second, [])
        self.assertEqual(again, since)

    def test_failed_delivery_retries_with_backoff_then_gives_up(self):
        self.configure_queue(webhook_url="https://example.test/hook", webhook_max_retries=2)
        self.terminal()
        self.responses = ["boom", "boom", "boom"]      # max_retries=2 -> 3 attempts
        hook = self.webhook()
        hook.notify_transitions(self.ts.team, self.roster(), since_seq=0)
        self.assertTrue(hook.drain())
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.slept, [1.0, 2.0])       # exponential, not a tight loop
        self.assertEqual((hook.sent, hook.failed), (0, 1))

    def test_a_late_success_stops_the_retries(self):
        self.configure_queue(webhook_url="https://example.test/hook", webhook_max_retries=3)
        self.terminal()
        self.responses = ["boom", True]
        hook = self.webhook()
        hook.notify_transitions(self.ts.team, self.roster(), since_seq=0)
        self.assertTrue(hook.drain())
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(hook.sent, 1)

    def test_notify_returns_before_the_delivery_happens(self):
        self.configure_queue(webhook_url="https://example.test/hook")
        self.terminal()
        gate = []
        def blocking(url, body, headers, timeout):
            gate.append(1)
            while len(gate) < 2:
                pass
            return 200
        hook = QueueWebhook(sender=blocking, sleep=self.slept.append)
        hook.notify_transitions(self.ts.team, self.roster(), since_seq=0)   # must not block
        gate.append(2)                                                     # let the worker finish
        self.assertTrue(hook.drain())


class TestWebhookVerb(Rig):
    def test_the_verb_delivers_a_synthetic_event(self):
        self.configure_queue(webhook_url="https://example.test/hook")
        calls = []
        from unittest import mock
        with mock.patch("herdr_team.queue_webhook._http_sender",
                        lambda url, body, headers, timeout: calls.append(body) or 200):
            payload = self.ok(self.cli("queue", "test-webhook"))
        self.assertTrue(payload["sent"])
        self.assertEqual(len(calls), 1)
        self.assertNotIn(b'"prompt"', calls[0])
        self.assertEqual(json.loads(calls[0])["status"], "test")

    def test_a_worker_may_not_send_a_test(self):
        self.configure_queue(webhook_url="https://example.test/hook")
        code, _payload, err = self.cli("queue", "test-webhook", pane="w2:p2")
        self.assertEqual(err["code"], "queue_not_authorized")

    def test_no_url_is_a_reported_failure(self):
        code, _payload, err = self.cli("queue", "test-webhook")
        self.assertNotEqual(code, 0)
        self.assertEqual(err["code"], "webhook_failed")


if __name__ == "__main__":
    unittest.main()
