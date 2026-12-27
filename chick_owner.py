"""In-process integration for a host which already owns a loaded Codex thread.

There is deliberately no command to attach to a socket, open a profile or create
a writer. The host supplies its current writer grant, delivery policy and RPC.
"""
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from time import monotonic

from chick_retire import _uuid, monitor_host


class Replies:
    """Optional adapter for a host that multiplexes stdio replies on its reader.

    Deliver only responses here. A false return leaves the frame to the host.
    send must serialize the complete write and enforce its time budget.
    """

    def __init__(self, send):
        self._send = send
        self._lock = Lock()
        self._pending = {}
        self._closed = False

    def request(self, frame, timeout):
        key = frame["id"]
        future = Future()
        deadline = monotonic() + timeout
        with self._lock:
            if self._closed or key in self._pending:
                raise ConnectionError("owner closed or duplicate request")
            self._pending[key] = future
        try:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError
            self._send(frame, remaining)
            return future.result(timeout=max(0, deadline - monotonic()))
        finally:
            with self._lock:
                self._pending.pop(key, None)

    def receive(self, message):
        if not isinstance(message, dict) or "method" in message:
            return False
        key = message.get("id")
        if not isinstance(key, str):
            return False
        with self._lock:
            future = self._pending.get(key)
            if not future or future.done():
                return False
            future.set_result(message)
            return True

    def close(self):
        with self._lock:
            self._closed = True
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(ConnectionError("owner closed"))


@dataclass(frozen=True)
class Binding:
    thread: str
    route: str
    profile: str
    generation: str


_METHODS = frozenset("thread/queue/" + name for name in (
    "placeMailWithReceipt", "lookupMailPlacementReceipt", "list",
    "inspectAckHold", "inspectStart", "prepareAck", "resolveAck",
))


class OwnerBridge:
    """Bind the host's confirmed delivery point and its existing ACK stream.

    current() returns the Binding only for an authorized, loaded local writer.
    due(thread, notice) is the host's delivery decision after all policy checks,
    including predecessor checks. An open turn in the midturn pilot defers even
    a positive decision. The host calls deliver again at the actual boundary.
    """

    def __init__(self, wake, state, thread, *, rpc, rpc_type, route, profile, history,
                 current, due, turn_open, budget=5):
        if not all(map(callable, (current, due, turn_open, rpc, rpc_type))):
            raise TypeError("host callbacks required")
        self.wake, self.state = wake, Path(state)
        self.binding = Binding(thread, route, profile, history.generation)
        self.history, self._current, self._due = history, current, due
        self._turn_open, self._request = turn_open, rpc
        self._rpc_type, self._budget = rpc_type, budget
        if not self._authorized():
            raise PermissionError("loaded writer not confirmed")
        self.monitor = monitor_host(
            wake, self.state, thread, rpc=self._rpc, rpc_type=rpc_type, route=route,
            profile=profile, history=history, authorized=self._authorized, budget=budget)

    def _authorized(self):
        grant = self._current()
        return isinstance(grant, Binding) and grant == self.binding

    def _rpc(self, request, timeout):
        deadline = monotonic() + timeout
        b = self.binding
        if (request["method"] not in _METHODS or request["params"]["threadId"] != b.thread
                or not self._authorized() or self.wake.codex_paused(self.state) is not None
                or not self.wake.mail_wake_allowed(b.thread, self.state, True)):
            raise PermissionError("owner unavailable for this request")
        # No retry and no generic queue/add or queue/delete fallback.
        if (request["method"] == "thread/queue/placeMailWithReceipt"
                and self.wake.midturn_allowed(b.thread, self.state)
                and self._turn_open(b.thread) is not False):
            raise PermissionError("turn boundary changed")
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("owner verification exhausted the RPC budget")
        return self._request(request, remaining)

    def _permission(self, notice):
        b, wake = self.binding, self.wake
        if not self._authorized():
            return "owner_not_authorized"
        if (wake.codex_paused(self.state) is not None
                or not wake.mail_wake_allowed(b.thread, self.state, True)):
            return "paused"
        if wake.midturn_allowed(b.thread, self.state):
            active = self._turn_open(b.thread)
            if active is not False:
                return "at_boundary" if active is True else "turn_unknown"
        if self._due(b.thread, notice) is not True:
            return "deferred"
        if not wake._verified_owner_intent_history(self.history, self.state, b.route, b.profile):
            return "history_unconfirmed"
        return None

    def deliver(self, notice):
        """Place one authorized READY notification. No new letter or ACK is created."""
        if not _uuid(notice):
            raise ValueError("canonical notice id required")
        wake, state, b = self.wake, self.state, self.binding
        core, box = wake.codex_mailbox(b.thread, state)
        with wake.recipient_transition(b.thread, state):
            reason = self._permission(notice)
            if reason:
                return dict(status=reason)
            if box.ready_wake_source(notice) is None:
                return dict(status="not_ready")
            client = self._rpc_type(wake._owner_rpc_with_history(self._rpc, self.history), self._budget)
            result = wake._place_authorized_ready(
                core, box, b.thread, notice, client.remaining_seconds(), state,
                owner_route=b.route, owner_profile=b.profile, authorize_ready=None,
                owner=client, original_placement=True, return_outcome=True)
            if result is None:
                return dict(status="not_ready")
            with box.lock(box.path):
                data = box._load()
                entry, plan = data["notices"][notice], data["placement_plans"][notice]
                letter = plan["letter_id"]
                source = data["letters"][letter]
                item = entry["receipt"] if entry["status"] == "queued" else None
            if (not result[0] or not _uuid(item) or plan["owner_route"] != b.route
                    or plan["owner_profile"] != b.profile):
                return dict(status="refused" if entry["status"] == "refused" else "placement_unconfirmed")
            # The selected direct source need not be the last letter in the box.
            wake.note_sent(dict(ts=wake._now(), side="codex", id=b.thread, route="codex-mailbox",
                                result="woke", key=source["case"], sender=source["sender"],
                                letter=letter, queue_item=item, detail="owner placement confirmed"), state)
            return dict(status="queued", notice_id=notice, queue_item_id=item, letter_id=letter)
