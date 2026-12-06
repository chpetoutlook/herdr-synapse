"""``QueueWebhook``: fire-and-forget completion events to an external consumer (P5).

The queue is the system of record; a webhook is a notification, never a second
log to write back into.  The design puts four constraints on it (C-WHB-01..04):

* the body is signed with HMAC-SHA256 over the exact bytes sent and carried in
  ``X-Synapse-Signature``, so a receiver can prove the sender holds
  ``webhook_secret`` (C-WHB-01);
* the body never contains ``prompt`` - sensitive text stays in the queue, and
  the payload is exactly ``{id, team, member, session, status, completed_at,
  response, delivery_evidence}`` (C-WHB-02);
* delivery is asynchronous: ``notify`` puts the event on a queue and returns;
  one worker thread drains it with exponential backoff, so a slow or dead
  endpoint can never hold up a daemon tick (C-WHB-03);
* only the configured event names fire - ``completed`` and ``dead-letter`` by
  default (C-WHB-04).

The daemon (bead .16) calls :meth:`QueueWebhook.notify_transitions` once per
tick with the log position it last saw; this module turns the new
``complete`` / ``fail`` / ``dead_letter`` / ``cancel`` transitions into events.
Reading the transition log instead of hooking each call site means a webhook
fires for an operator's manual retry/drain exactly as it does for automatic
expiry.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import queue as _queue
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from herdr_team import prompt_queue_jsonl as S

#: Defaults from InterfaceSpec §9; a team's ``config.queue`` may override each.
WEBHOOK_DEFAULTS = {
    "webhook_url": "",
    "webhook_secret": "",
    "webhook_events": ["completed", "dead-letter"],
    "webhook_timeout_s": 10,
    "webhook_max_retries": 3,
}

#: Which log transition is which external event.
EVENT_FOR_OP = {
    S.OP_COMPLETE: "completed",
    S.OP_FAIL: "dead-letter",
    S.OP_DEAD_LETTER: "dead-letter",
    S.OP_CANCEL: "dead-letter",
}

SIGNATURE_HEADER = "X-Synapse-Signature"


def webhook_config(doc: Dict[str, Any]) -> Dict[str, Any]:
    """The team's webhook knobs, defaults filled in and values made safe."""
    config = doc.get("config") if isinstance(doc.get("config"), dict) else {}
    queue_cfg = config.get("queue") if isinstance(config.get("queue"), dict) else {}
    merged = dict(WEBHOOK_DEFAULTS)
    for key in WEBHOOK_DEFAULTS:
        if key in queue_cfg:
            merged[key] = queue_cfg[key]
    merged["webhook_url"] = str(merged["webhook_url"] or "").strip()
    merged["webhook_secret"] = str(merged["webhook_secret"] or "")
    events = merged["webhook_events"]
    if isinstance(events, str):
        events = [part.strip() for part in events.split(",") if part.strip()]
    if not isinstance(events, (list, tuple)):
        events = list(WEBHOOK_DEFAULTS["webhook_events"])
    merged["webhook_events"] = [str(e) for e in events]
    try:
        merged["webhook_timeout_s"] = max(1, int(merged["webhook_timeout_s"]))
    except (TypeError, ValueError):
        merged["webhook_timeout_s"] = WEBHOOK_DEFAULTS["webhook_timeout_s"]
    try:
        merged["webhook_max_retries"] = max(0, int(merged["webhook_max_retries"]))
    except (TypeError, ValueError):
        merged["webhook_max_retries"] = WEBHOOK_DEFAULTS["webhook_max_retries"]
    return merged


def sign(secret: str, body: bytes) -> str:
    """``sha256=<hex>`` over ``body``, keyed by ``secret`` (C-WHB-01)."""
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return "sha256=" + digest


def build_payload(team_name: str, item: Dict[str, Any],
                  event: Optional[str] = None) -> Dict[str, Any]:
    """The event body: exactly the C-WHB-02 keys, and never the prompt text.

    ``event`` is accepted so a caller can label the notification, but it is not
    added to the body: the contract's key set is exactly the list in C-WHB-02,
    and ``status`` already says which terminal state the item reached.
    """
    payload = {
        "id": item.get("id"),
        "team": team_name,
        "member": item.get("member"),
        "session": item.get("session") or S.DEFAULT_SESSION,
        "status": item.get("status"),
        "completed_at": item.get("completed_at"),
        "response": item.get("response"),
        "delivery_evidence": item.get("delivery_evidence"),
    }
    return payload


class QueueWebhook:
    """Drains queued completion events to ``webhook_url`` on a worker thread."""

    def __init__(self, sender: Optional[Callable[[str, bytes, Dict[str, str], float], Any]] = None,
                 sleep: Optional[Callable[[float], None]] = None,
                 now: Optional[Callable[[], float]] = None) -> None:
        self._sender = sender or _http_sender
        self._sleep = sleep or time.sleep
        self._now = now or time.time
        self._queue: "_queue.Queue[Optional[Tuple[str, bytes, Dict[str, str], float, int]]]" = _queue.Queue()
        self._worker: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        #: Delivery outcomes, for tests and the daemon log.
        self.sent: int = 0
        self.failed: int = 0
        self.errors: List[str] = []

    # -- public ---------------------------------------------------------

    def event_for(self, op: str) -> Optional[str]:
        return EVENT_FOR_OP.get(op)

    def notify_transitions(self, team: Any, doc: Dict[str, Any], since_seq: int,
                           limit: int = 10_000) -> Tuple[int, List[Dict[str, Any]]]:
        """Queue one event per new terminal transition; returns ``(new_since_seq, events)``.

        ``since_seq`` is the log line this caller last consumed, so a tick that
        sees no new lines does no work.  Items are read from the replayed state,
        never from the event alone: the payload is the item as it now stands,
        which is what an external consumer can reconcile against.
        """
        team_paths = getattr(team, "paths", team)
        team_name = getattr(team, "name", None) or getattr(team_paths, "name", "")
        cfg = webhook_config(doc)
        events: List[Dict[str, Any]] = []
        new_since = int(since_seq)
        consumed = 0
        state = None
        for seq, event in enumerate(S.read_events(team_paths), start=1):
            if seq <= new_since:
                continue
            new_since = seq
            consumed += 1
            if consumed > limit:
                break
            name = EVENT_FOR_OP.get(event.get("op"))
            if name is None or name not in cfg["webhook_events"]:
                continue
            if not cfg["webhook_url"]:
                continue
            if state is None:
                state = S.load(team_paths)
            item = state.items.get(int(event.get("id", 0)))
            if item is None:
                continue
            payload = build_payload(team_name, item, event=name)
            self._enqueue(cfg, payload)
            events.append(payload)
        return new_since, events

    def notify_item(self, team_name: str, doc: Dict[str, Any], item: Dict[str, Any],
                    event: str) -> bool:
        """Notify one item's event if the team's config arms it; returns whether queued."""
        cfg = webhook_config(doc)
        if not cfg["webhook_url"] or event not in cfg["webhook_events"]:
            return False
        self._enqueue(cfg, build_payload(team_name, item, event=event))
        return True

    def send_test(self, team_name: str, doc: Dict[str, Any]) -> Dict[str, Any]:
        """The ``test-webhook`` verb: one synthetic event, delivered synchronously.

        Synchronous on purpose: the verb's job is to tell the operator whether
        the endpoint answered, which a fire-and-forget send cannot report.
        """
        cfg = webhook_config(doc)
        if not cfg["webhook_url"]:
            return {"sent": False, "error": "no webhook_url configured"}
        payload = build_payload(team_name, {
            "id": 0, "member": None, "session": S.DEFAULT_SESSION, "status": "test",
            "completed_at": None, "response": "synapse webhook test", "delivery_evidence": None,
        }, event="test")
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        try:
            self._deliver(cfg, body)
        except Exception as exc:  # noqa: BLE001 - the verb reports any failure
            return {"sent": False, "error": str(exc)}
        return {"sent": True}

    def drain(self, timeout: float = 5.0) -> bool:
        """Wait until every queued event has been attempted; returns False on timeout."""
        deadline = time.time() + timeout
        while True:
            if self._queue.unfinished_tasks == 0:
                return True
            if time.time() >= deadline:
                return False
            time.sleep(0.005)

    # -- delivery -------------------------------------------------------

    def _enqueue(self, cfg: Dict[str, Any], payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if cfg["webhook_secret"]:
            headers[SIGNATURE_HEADER] = sign(cfg["webhook_secret"], body)
        self._queue.put((cfg["webhook_url"], body, headers, cfg["webhook_timeout_s"],
                         cfg["webhook_max_retries"]))
        self._ensure_worker()

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._worker = threading.Thread(target=self._run, name="queue-webhook", daemon=True)
            self._worker.start()

    def _run(self) -> None:
        while True:
            job = self._queue.get()
            try:
                if job is None:
                    return
                self._deliver_with_retries(job)
            finally:
                self._queue.task_done()

    def _deliver_with_retries(self, job: Tuple[str, bytes, Dict[str, str], float, int]) -> None:
        url, body, headers, timeout, max_retries = job
        attempt = 0
        while True:
            try:
                self._sender(url, body, headers, timeout)
                self.sent += 1
                return
            except Exception as exc:  # noqa: BLE001 - any transport error is retryable
                self.errors.append(str(exc))
                if attempt >= max_retries:
                    self.failed += 1
                    return
                # Exponential backoff (C-WHB-03): 1 s, 2 s, 4 s ... between attempts.
                self._sleep(float(2 ** attempt))
                attempt += 1

    def _deliver(self, cfg: Dict[str, Any], body: bytes) -> None:
        headers = {"Content-Type": "application/json"}
        if cfg["webhook_secret"]:
            headers[SIGNATURE_HEADER] = sign(cfg["webhook_secret"], body)
        self._deliver_with_retries((cfg["webhook_url"], body, headers,
                                    cfg["webhook_timeout_s"], cfg["webhook_max_retries"]))


def _http_sender(url: str, body: bytes, headers: Dict[str, str], timeout: float) -> Any:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - operator-configured URL
        status = getattr(response, "status", 200)
        if not 200 <= int(status) < 300:
            raise RuntimeError("webhook answered HTTP {}".format(status))
        return status


__all__ = [
    "QueueWebhook", "webhook_config", "build_payload", "sign",
    "WEBHOOK_DEFAULTS", "EVENT_FOR_OP", "SIGNATURE_HEADER",
]
