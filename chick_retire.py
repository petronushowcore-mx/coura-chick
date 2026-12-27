"""Retire exact, acknowledged Codex notices through a bound queue owner.

The host owns the authenticated connection and its timeout. The owner adapter
implements the placement receipt and ACK hold protocol. Never start a second
server and never substitute an unconditional queue deletion.
"""

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import time
from uuid import UUID, uuid5

from courier import MAX_BATCH, Address, CodexQueue, Inbox, Refused, append_record, file_lock, records


@dataclass(frozen=True)
class Owner:
    """One trusted host binding, valid under the recipient's delivery guard.

    api is the host's bounded AckHoldOwnerRpc adapter. It validates RPC ids,
    exact result shapes and terminal list pages. allowed checks live pauses,
    profile, writer ownership, journal continuity and pending-only hold support.
    """

    thread_id: str
    route: str
    profile: str
    api: object
    allowed: object
    prior_intent: object = None


def _uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def _digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def _available(owner, thread):
    if owner is None:
        return "owner_unavailable"
    if (owner.thread_id != thread or not _uuid(thread)
            or not all(isinstance(s, str) and s.strip() for s in (owner.route, owner.profile))):
        return "owner_mismatch"
    if owner.allowed() is not True:
        return "owner_not_authorized"
    return None


def _started(api, subject, fallback):
    result = api.inspect_start(**subject)
    proof = result.proof
    if proof is not None and all(getattr(proof, k) == v for k, v in subject.items()):
        if isinstance(proof.accepted_turn_id, str) and proof.accepted_turn_id:
            return dict(status="started", turn=proof.accepted_turn_id)
    return dict(status=fallback, start_check=result.reason)


def _retire(owner, event, lookup, log, *, recovery=None):
    """Run only with the recipient and mailbox locked and all receipts durable."""
    thread, item = event["thread_id"], event["queue_item_id"]
    notice = event["notice_id"]
    if not (_uuid(thread) and _uuid(item) and _uuid(notice)):
        return dict(status="invalid_binding")
    reason = _available(owner, thread)
    if reason:
        return dict(status=reason)
    api = owner.api
    if not _digest(lookup["input_sha256"]) or lookup["attempt_id"] != notice:
        return dict(status="unverified_placement")
    placement = api.lookup_mail_placement_receipt(**lookup)
    if placement is None:
        return dict(status="unverified_placement", reason="placement_lookup_unconfirmed")
    if (not isinstance(placement, dict)
            or any(placement.get(k) != lookup[k] for k in
                   ("thread_id", "notice_id", "attempt_id", "input_sha256"))
            or placement.get("queue_item_id") != item
            or not _digest(placement.get("payload_sha256"))):
        return dict(status="unverified_placement")
    rev = placement.get("revision")
    if (type(rev) is not int or not 0 <= rev < 2**53
            or ("revision" in event and (type(event["revision"]) is not int or event["revision"] != rev))):
        return dict(status="unverified_revision")
    event.update(revision=rev, input_sha256=lookup["input_sha256"],
                 payload_sha256=placement["payload_sha256"], route=owner.route, profile=owner.profile)
    # Independent of the ACK slice. A later overlapping slice cannot create
    # another hold on the same placement.
    key = json.dumps([owner.route, owner.profile, notice, item, rev, event["input_sha256"]])
    operation = str(uuid5(UUID(thread), key))
    if recovery and recovery["operation_id"] != operation:
        return dict(status="operation_mismatch")
    event.update(operation_id=operation)
    subject = dict(thread_id=thread, queue_item_id=item, revision=rev)
    hold = dict(subject, operation_id=operation)
    checked = dict(subject, input_sha256=event["input_sha256"])

    # A previous call may have lost either its prepare or its commit reply.
    observed = api.inspect(**hold)
    proof = observed.proof
    if proof is None:
        if observed.reason != "owner_ack_hold_absent":
            return dict(status="inspection_unconfirmed", reason=observed.reason)
        state = None
    elif any(getattr(proof, k) != v for k, v in hold.items()):
        return dict(status="inspection_mismatch")
    else:
        state = proof.state
        if state is None:
            return dict(status="inspection_mismatch")
    if recovery and (state is None or (state == "prepared" and recovery["status"] not in
                                      ("preparing", "prepare_unconfirmed"))):
        return dict(status="owner_reconciliation_required", owner_state=state)
    if state is None:
        mismatch = api.check_old_pending(**checked)
        if mismatch == "old_item_not_observed":
            return _started(api, subject, "already_absent")
        if mismatch is not None:
            return dict(status="pending_mismatch", reason=mismatch)
        if _available(owner, thread):
            return dict(status="owner_not_authorized")
        append_record(log, dict(event, status="preparing"))
        response = api.prepare(**hold)
        if response.state is None:
            # A correlated null means no hold. A claimed item can still be
            # visible. Only an exact start receipt proves admission to Core.
            if response.reason == "owner_operation_not_observed":
                started = _started(api, subject, "not_prepared")
                if started["status"] == "started":
                    return started
                return dict(started, pending_check=api.check_old_pending(**checked))
            status = "refused" if response.reason == "owner_prepare_refused" else "prepare_unconfirmed"
            return dict(status=status, reason=response.reason)
        state = response.state
    if state == "prepared":
        # The hold serializes with edits and dispatch. No retry with a new
        # revision, no release to bypass a pause, no mutation on a lost reply.
        if _available(owner, thread):
            return dict(status="prepared", reason="owner_not_authorized")
        append_record(log, dict(event, status="committing"))
        response = api.resolve(**hold, decision="commit")
        if response.state is None:
            return dict(status="commit_unconfirmed", reason=response.reason)
        state = response.state
    if state == "notPending":
        return _started(api, subject, "not_pending")
    if state != "removed":
        return dict(status=state if state in ("released", "revisionChanged") else "hold_unconfirmed")
    after = api.check_old_pending(**checked)
    if after != "old_item_not_observed":
        return dict(status="absence_unconfirmed", owner_state=state, reason=after or "still_listed")
    return dict(status="removed", owner_state=state, readback="absent")


def _finish(event, log, action):
    try:
        result = action()
    except Exception as error:
        result = dict(status="operation_unconfirmed", reason=type(error).__name__)
    row = dict(event, **result)
    try:
        append_record(log, row)
    except Exception as error:
        return dict(row, status="journal_unconfirmed", observation=row["status"], reason=type(error).__name__)
    return row


def _read_ids(snapshot):
    return {i for i, receipt in (snapshot["read"] or {}).items()
            if receipt["status"] == "read" and receipt["receipt"].strip()}


def _waiting(log, thread):
    """Retry only previously linked operations, always from authoritative input."""
    last = {}
    for row in records(log):
        if row["thread_id"] == thread and row.get("notice_id"):
            last[row["notice_id"]] = row
    return {notice: row for notice, row in last.items() if row["status"] in {
        "preparing", "committing", "prepared", "prepare_unconfirmed", "commit_unconfirmed",
        "operation_unconfirmed", "absence_unconfirmed", "inspection_unconfirmed", "unread_remainder",
    }}


def _batch_items(box, batch, state, reminders, owner, log, *, recovery=None):
    """Use the host's history including letters joined after the reservation."""
    thread = box.recipient[6:]
    read = _read_ids(state["snapshots"][batch])
    if not read:
        return [dict(status="no_read_receipts")]
    if "notice_history" not in state:
        return [dict(status="legacy_placement_unverified", thread_id=thread, batch=batch,
                     letter_ids=sorted(read))]
    items = []
    waiting = _waiting(log, thread)
    for notice, members in state["notice_history"].items():
        if recovery and notice != recovery["notice_id"]:
            continue
        n = state["notices"][notice]
        if n["lane"] != "ordinary" or n["route"] != "codex-queue":
            continue
        origin = batch
        if not read.intersection(members):
            previous = waiting.get(notice)
            if not previous or previous["queue_item_id"] != n["receipt"]:
                continue
            origin = previous["batch"]
            original = state["snapshots"].get(origin)
            if not original or not _read_ids(original).intersection(members):
                continue
        event = dict(thread_id=thread, notice_id=notice, batch=origin,
                     letter_ids=sorted(members), queue_item_id=n["receipt"])
        wake = {k: event[k] for k in ("thread_id", "notice_id", "queue_item_id")}

        def verify():
            if not members <= state["acked"] or any(
                    state["receiver_results"][i]["status"] != "read"
                    or not state["receiver_results"][i]["receipt"].strip() for i in members):
                return dict(status="partial_ack")
            if set(state["letters"]) != state["acked"] or box._ordinary(state) is not None:
                return dict(status="unread_remainder")
            if (n["status"] != "queued" or not n["retired"]
                    or not box.recheck_queued_wake(wake, reminder_rows=reminders)):
                return dict(status="unverified_binding")
            plan = state["placement_plans"].get(notice)
            digest, revision = box._placement_evidence(state, notice, n["receipt"])
            if not plan or "input_frame" not in plan or digest != plan["input_sha256"] or revision is None:
                return dict(status="unverified_placement")
            if owner is not None and (plan["owner_route"], plan["owner_profile"]) != (owner.route, owner.profile):
                return dict(status="owner_mismatch")
            if owner and owner.prior_intent and owner.prior_intent(**wake) is not None:
                return dict(status="host_intent_exists")
            event["revision"] = revision
            lookup = box._original_placement_input(state, plan, thread, notice)
            return _retire(owner, event, lookup, log, recovery=recovery)

        items.append(_finish(event, log, verify))
    return items or [dict(status="no_linked_notice")]


def acknowledge_batch(box, batch, results, *, guard, load_reminders, log, owner=None):
    """Apply exact results to a writable host mailbox, under its delivery guard.

    guard() holds recipient transition and reminder exclusion in delivery order.
    load_reminders() must read the complete, verified local reminder history.
    No untrusted arguments can select a native item or supply a revision.
    """
    if not box.recipient.startswith("codex:") or not _uuid(box.recipient[6:]) or not _uuid(batch):
        raise ValueError("An exact Codex mailbox and batch are required")
    ack = "unconfirmed"
    try:
        with guard():
            box.ack(batch, reader=box.recipient, results=results)
            with box.lock(box.path):
                if not hasattr(box, "_sync_ack_state_locked"):
                    state, reminders = box._load(), ()
                    ack = "recorded"
                else:
                    reminders = tuple(load_reminders())
                    state, match, reason = box._sync_ack_state_locked(batch, results, reminders, False, None)
                    if match != "exact":
                        return dict(ack=ack, batch=batch, items=[dict(status="receipt_unconfirmed", reason=reason)])
                    ack = "durable"
                if state["snapshots"][batch]["read"] != results:
                    return dict(ack="unconfirmed", items=[dict(status="receipt_mismatch")])
                items = _batch_items(box, batch, state, reminders, owner, Path(log))
        return dict(ack=ack, batch=batch, items=items)
    except Exception as error:
        return dict(ack=ack, batch=batch, items=[dict(status="coordination_unconfirmed",
                                                  reason=type(error).__name__)])


class BatchMonitor:
    """Observe new durable reads on a host-owned mailbox. Never issue an ACK.

    One monitor runs on the host's worker, outside its stdio reader. A checkpoint
    binds an append-only prefix to the thread and owner. No historical sweep is
    performed on first attachment. Use the same state directory after restart.
    """

    def __init__(self, box, *, guard, load_reminders, owner_factory, directory):
        self.box = box
        self.guard = guard
        self.load_reminders = load_reminders
        self.owner_factory = owner_factory
        owner = owner_factory()
        if (box.recipient != "codex:" + owner.thread_id or not _uuid(owner.thread_id)
                or not hasattr(box, "_sync_ack_state_locked")):
            raise ValueError("A versioned Codex mailbox is required")
        self.binding = dict(thread_id=owner.thread_id, route=owner.route, profile=owner.profile)
        root = Path(directory) / owner.thread_id
        self.checkpoint = root / "observed.jsonl"
        self.log = root / "retirement.jsonl"
        self._size = None
        self._next_check = 0
        with self.guard(), box.lock(box.path):
            data = self._data()
            if not self.checkpoint.exists():
                self._advance(data)
            else:
                self._offset(data)

    def _data(self):
        try:
            data = self.box.path.read_bytes()
        except FileNotFoundError:
            data = b""
        if data and not data.endswith(b"\n"):
            raise Refused("Incomplete mailbox")
        return data

    def _advance(self, data):
        append_record(self.checkpoint, dict(self.binding, offset=len(data), sha256=sha256(data).hexdigest()))
        self._size = len(data)

    def _offset(self, data):
        last = None
        for row in records(self.checkpoint):
            last = row
        if not last or any(last.get(k) != v for k, v in self.binding.items()):
            raise Refused("Observer binding changed")
        offset = last["offset"]
        if (type(offset) is not int or not 0 <= offset <= len(data)
                or sha256(data[:offset]).hexdigest() != last["sha256"]):
            raise Refused("Mailbox prefix changed")
        return offset

    def _pending(self):
        # A failed observation never grants permission to repeat a mutation.
        pending = {}
        for row in records(self.log):
            key = row.get("notice_id")
            if not key or row["thread_id"] != self.binding["thread_id"]:
                continue
            status = row["status"]
            if row.get("operation_id") and (status in ("preparing", "committing", "absence_unconfirmed")
                    or (status in ("prepare_unconfirmed", "commit_unconfirmed") and
                        row.get("reason") in ("owner_transport_unconfirmed", "owner_deadline_exhausted"))):
                pending[key] = row
            elif status != "operation_unconfirmed" and row.get("reason") != "placement_lookup_unconfirmed":
                pending.pop(key, None)
        return list(pending.values())

    def _process(self, event, reminders, *, recovery=None):
        batch, results = event["batch"], event["results"]
        if (not _uuid(batch) or event["recipient"] != self.box.recipient
                or event["reader"] != self.box.recipient):
            raise Refused("Unbound read event")
        state, match, reason = self.box._sync_ack_state_locked(batch, results, reminders, False, None)
        if match != "exact" or state["snapshots"][batch]["read"] != results:
            raise Refused(reason or "Receipt mismatch")
        owner = self.owner_factory()
        if any(getattr(owner, k) != v for k, v in self.binding.items()):
            raise Refused("Owner changed")
        items = _batch_items(self.box, batch, state, reminders, owner, self.log, recovery=recovery)
        if any(row["status"] == "journal_unconfirmed" for row in items):
            raise Refused("Retirement journal unavailable")
        return dict(batch=batch, ack="durable", items=items)

    def poll(self):
        """Process new reads and reconcile a lost response by its original operation."""
        try:
            size = self.box.path.stat().st_size
        except FileNotFoundError:
            size = 0
        if size == self._size and time.monotonic() < self._next_check:
            return []
        reports = []
        with self.guard(), self.box.lock(self.box.path):
            data = self._data()
            pos = self._offset(data)
            reminders = tuple(self.load_reminders())
            pending = self._pending()
            if pending:
                reads = {row["batch"]: row for line in data[:pos].splitlines()
                         if (row := json.loads(line)).get("kind") == "read"}
                for previous in pending:
                    if previous["batch"] in reads:
                        reports.append(self._process(reads[previous["batch"]], reminders, recovery=previous))
            for line in data[pos:].splitlines(keepends=True):
                pos += len(line)
                event = json.loads(line)
                if event.get("kind") != "read":
                    continue
                reports.append(self._process(event, reminders))
                self._advance(data[:pos])
            if self._size != len(data):
                self._advance(data)
            self._next_check = time.monotonic() + 2 if self._pending() else float("inf")
        return reports

    def run(self, stop, publish, *, interval=0.25):
        """Use a host-supplied stop event and an observable result callback."""
        if not 0 < interval <= 60:
            raise ValueError("Expected a bounded poll interval")
        while not stop.is_set():
            try:
                reports = self.poll()
            except Exception as error:
                publish(dict(status="monitor_stopped", reason=type(error).__name__, **self.binding))
                return
            for report in reports:
                publish(report)
            stop.wait(interval)


def monitor_host(wake, state, thread, *, rpc, rpc_type, route, profile, history, authorized, budget=5):
    """Attach to the loaded writer using the host's existing delivery and RPC APIs."""
    from contextlib import contextmanager

    if not _uuid(thread) or not callable(rpc) or not callable(authorized):
        raise ValueError("Expected a bound queue owner")
    required = ("_verified_owner_intent_history", "codex_mailbox", "recipient_transition",
                "_reminder_ack_guard", "codex_paused", "mail_wake_allowed", "_owner_rpc_with_history",
                "_cleanup_reminder_rows", "file_lock")
    if not all(callable(getattr(wake, key, None)) for key in required):
        raise Refused("unsupported_host")
    from ack_hold_intent import load_prepare_intent
    if not wake._verified_owner_intent_history(history, state, route, profile):
        raise Refused("Owner intent history unavailable")
    _, box = wake.codex_mailbox(thread, state)

    @contextmanager
    def guard():
        with wake.recipient_transition(thread, state), wake._reminder_ack_guard(box):
            yield

    def allowed():
        return (authorized() is True and wake.codex_paused(state) is None
                and wake.mail_wake_allowed(thread, state, True)
                and wake._verified_owner_intent_history(history, state, route, profile))

    def owner_factory():
        api = rpc_type(wake._owner_rpc_with_history(rpc, history), budget)
        def prior_intent(**subject):
            return load_prepare_intent(history.journal, lock=wake.file_lock, **subject)
        return Owner(thread, route, profile, api, allowed, prior_intent)

    def reminders():
        return wake._cleanup_reminder_rows(state, owner_intent_history=history)

    return BatchMonitor(box, guard=guard, load_reminders=reminders, owner_factory=owner_factory,
                        directory=Path(state) / "chick-observer")


def bound_stage_queue(state, owner, timeout=5):
    """Coura CodexQueue runner for a single mechanical stage, with no CLI fallback."""
    state = Path(state)
    inbox = Inbox(state, codex_mailbox=True)

    def place(argv, budget):
        thread, text = argv[-3], argv[-1]
        if argv[:-1] != ["owner", "queue", "--thread", thread, "--message"] or _available(owner, thread):
            raise Refused("Unverified queue owner or request")
        target = Address("codex", thread)
        # Coura serializes mechanical signals for this recipient. Its requested()
        # callback has already bound the original attempt to an active letter.
        with inbox.attention_snapshot(target) as rows:
            stages = [r for r in records(state / "journal.jsonl")
                      if (r.get("client"), r.get("id")) == ("codex", thread) and r.get("stage_notice_key")]
            row = stages[-1]
            digest = sha256(text.encode("utf-8")).hexdigest()
            if (row["status"] != "REQUESTED" or row["attempted_body_sha256"] != digest
                    or [r["id"] for r in rows].count(row["stage_letter_id"]) != 1
                    or _available(owner, thread)):
                raise Refused("Stage request changed")
            notice = str(UUID(hex=row["attempt"]))
            item, detail, revision = owner.api.place_original_mail(thread, notice, text, budget)
            if not _uuid(item) or type(revision) is not int or not 0 <= revision < 2**53:
                raise Refused("Placement not confirmed")
            append_record(state / "attention" / thread / "placement.jsonl", dict(
                notice_id=notice, thread_id=thread, queue_item_id=item, revision=revision,
                route=owner.route, profile=owner.profile, input_sha256=digest, letter_ids=[row["stage_letter_id"]]))
            return 0, detail.encode("utf-8"), b""

    return CodexQueue(["owner"], runner=place, timeout=timeout)


def _stage_signals(courier, target, read, waiting):
    """Expand only original Coura receipts, never a projected batch subset."""
    journal = courier.state / "journal.jsonl"
    rows = [r for r in records(journal) if (r.get("client"), r.get("id")) == ("codex", target.identity)]
    batches = {r["attempt"] for r in rows if "stage_batch_sha256" in r}
    seen = {}
    for r in rows:
        if r.get("queue_item_id"):
            seen.setdefault(r["queue_item_id"], set()).add(r["attempt"])
    for row in rows:
        if row.get("status") != "QUEUED":
            continue
        attempt = row["attempt"]
        if "stage_batch_sha256" in row:
            members = courier._stage_batch_members(target, row)
            text = "Read the resumed stage submissions in this Coura inbox when safe."
        elif attempt in batches or not row.get("stage_notice_key"):
            continue
        else:
            stage = row["stage_notice_key"]
            if (not re.fullmatch(r"stage-v1\.[0-9a-f]{64}", stage)
                    or row["key"] != "stage-wake-v1." + stage.split(".")[1]):
                raise Refused("Unverified notice key")
            members = [row]
            text = (f"Check {row['key']} from {row['sender']}. "
                    f"A completed stage is stored in this Coura inbox. Read {stage} when safe.")
            if sha256(text.encode("utf-8")).hexdigest() != row["attempted_body_sha256"]:
                raise Refused("Unverified notice text")
        ids = [m["stage_letter_id"] for m in members]
        prior = waiting.get(str(UUID(hex=attempt)))
        if not read.intersection(ids) and not (prior and prior["queue_item_id"] == row["queue_item_id"]):
            continue
        item = row["queue_item_id"]
        if (row.get("recipient_id") != target.identity or seen.get(item) != {attempt}
                or not re.fullmatch("[0-9a-f]{32}", attempt)):
            raise Refused("Ambiguous native receipt")
        notice = str(UUID(hex=attempt))
        lookup = dict(thread_id=target.identity, notice_id=notice, attempt_id=notice,
                      text=text, input_sha256=sha256(text.encode("utf-8")).hexdigest())
        yield dict(thread_id=target.identity, notice_id=notice, queue_item_id=item,
                   letter_ids=ids), lookup


def _cursor_digest(identity):
    return sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _ack_file(inbox, target, receipt, journal, receipts):
    """Persist the expected cursor before the public ACK, so an exact retry can repair a gap."""
    ids = receipt["letter_ids"]
    paths = inbox.paths(target)
    with file_lock(paths["offset"]):
        rows, _, expected = inbox._unread(target, limit=len(ids), identify=True)
        if [row["id"] for row in rows] == ids:
            intent = dict(receipt, status="intent", cursor=_cursor_digest(expected))
            append_record(journal, intent)
            recover = False
        else:
            actual = _cursor_digest(inbox._cursor(paths)[1])
            intent = dict(receipt, status="intent", cursor=actual)
            if intent not in receipts:
                raise Refused("Unverified inbox prefix or cursor")
            recover = True
    if not recover and inbox.ack_batch(target, ids) != len(ids):
        raise Refused("Incomplete acknowledgement")
    append_record(journal, receipt)


def _placed(owner, event, lookup, log, placements):
    rows = [r for r in placements if r["notice_id"] == event["notice_id"]]
    if len(rows) != 1 or any(rows[0][key] != event[key] for key in
                             ("thread_id", "queue_item_id", "letter_ids")):
        return dict(status="unverified_placement")
    row = rows[0]
    if row["input_sha256"] != lookup["input_sha256"]:
        return dict(status="unverified_placement")
    if owner is not None and (owner.route, owner.profile) != (row["route"], row["profile"]):
        return dict(status="owner_mismatch")
    event["revision"] = row["revision"]
    return _retire(owner, event, lookup, log)


def acknowledge(courier, target, ids, *, owner=None):
    """Save an exact Coura ACK. Repeat the same IDs to recover its queue result."""
    thread = target.identity
    if target.client != "codex" or not _uuid(thread) or not courier.inbox.owns(target):
        raise Refused("Expected a Codex file inbox")
    ids = list(ids)
    if not 0 < len(ids) <= MAX_BATCH or not all(_digest(i) for i in ids) or len(set(ids)) != len(ids):
        raise Refused("Expected distinct Coura letter IDs")
    root = courier.state / "attention" / thread
    journal = root / "read.jsonl"
    log = root / "retirement.jsonl"
    batch = sha256(json.dumps(ids, separators=(",", ":")).encode("ascii")).hexdigest()
    receipt = dict(thread_id=thread, batch=batch, status="read", letter_ids=ids)
    inbox = courier.inbox
    with file_lock(root / "reconcile"):
        receipts = list(records(journal))
        replay = receipt in receipts
        try:
            if not replay:
                _ack_file(inbox, target, receipt, journal, receipts)
                receipts.append(receipt)
            else:
                with journal.open("r+b") as ledger:
                    os.fsync(ledger.fileno())
        except OSError as error:
            return dict(ack="unconfirmed", batch=batch, items=[
                dict(status="receipt_journal_unconfirmed", reason=type(error).__name__)])
        report = dict(ack="durable", batch=batch, replay=replay)
        try:
            with file_lock(courier._stage_signal_lock(target)), inbox.attention_snapshot(target) as rows:
                # The public snapshot omits paused letters. A pause is never a read.
                unread = rows or inbox._holds(inbox._cursor(inbox.paths(target))[1])
                reads = {i for entry in receipts if entry.get("thread_id") == thread
                         and entry.get("status") == "read" for i in entry["letter_ids"]}
                waiting = _waiting(log, thread)
                placements = list(records(root / "placement.jsonl"))
                items = []
                for event, lookup in _stage_signals(courier, target, set(ids), waiting):
                    members = set(event["letter_ids"])
                    event["batch"] = batch if members.intersection(ids) else waiting[event["notice_id"]]["batch"]
                    if not members <= reads:
                        action = lambda: dict(status="partial_ack")
                    elif unread:
                        action = lambda: dict(status="unread_remainder")
                    else:
                        action = lambda: _placed(owner, event, lookup, log, placements)
                    items.append(_finish(event, log, action))
                return dict(report, items=items or [dict(status="no_linked_notice")])
        except Exception as error:
            return dict(report, items=[dict(status="coordination_unconfirmed", reason=type(error).__name__)])
