"""Match ordinary Coura queue receipts to pending Codex items.

The direct queue route has no file inbox. Its letter identity is the dispatch
attempt, and its content witness is the digest of the bytes sent to Codex.
The host must compare the exact native text and revision before opening.
"""

from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from types import SimpleNamespace

from courier import (CodexQueue, ID, MAX_RECORD, Refused, _send_options_from_args,
                     try_file_lock, unique_object)


class JournalBusy(ValueError):
    """A cooperating writer or reader temporarily owns the journal lock."""


@dataclass(frozen=True)
class Delivery:
    thread: str
    item: str
    letter: str
    text_sha256: str
    placed: float
    sender: str = ""


_BASE = {"client", "id", "key", "sender", "attempt", "attempted_body_sha256"}
_RECEIPT = {"dispatch", "detail", "recipient_id", "queue_item_id", "held_status", "read"}


def _time(stamp):
    value = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
    if value.strftime("%Y-%m-%dT%H:%M:%SZ") != stamp:
        raise ValueError("Invalid Coura timestamp")
    return value.replace(tzinfo=timezone.utc).timestamp()


def _logical(metadata):
    """Round-trip the pinned send CLI's optional, unsigned task labels."""
    if not isinstance(metadata, dict) or metadata.get("sender_supplied_signed") is not False:
        return False
    labels = metadata.get("sender_supplied")
    if not isinstance(labels, dict) or "local_task" in labels:
        return False
    args = SimpleNamespace(**labels, local_task=metadata.get("local_task"))
    try:
        return _send_options_from_args(args) == {"logical": metadata}
    except Refused:
        return False


def _bound(request, result):
    # Accept only the ordinary queue schema. Stage signals, projections of
    # batches and host facts cannot authorize opens.
    fields = _BASE | {"ts", "status"}
    if "lens" in result:
        fields |= {"lens", "lens_text"}
    if "logical" in result:
        if not _logical(result["logical"]):
            return False
        fields.add("logical")
    final = fields | _RECEIPT
    if "observer_body" in result:
        final.add("observer_body")
    if (result.keys() != final or not isinstance(result["detail"], str)
            or result["held_status"] is not None
            or result["read"] != "UNMEASURED"):
        return False
    for field in fields - {"ts", "status", "logical"}:
        if not isinstance(result[field], str) or not result[field]:
            return False
    attempt, digest = result["attempt"], result["attempted_body_sha256"]
    if not re.fullmatch("[0-9a-f]{32}", attempt) or not re.fullmatch("[0-9a-f]{64}", digest):
        return False
    if request is not None and (request.keys() != fields or request["status"] != "REQUESTED"
                                or ("logical" in request and not _logical(request["logical"]))
                                or any(request[k] != result[k] for k in fields - {"ts", "status"})):
        return False
    try:
        finished = _time(result["ts"])
        return request is None or _time(request["ts"]) <= finished
    except (TypeError, ValueError):
        return False


def _not_started(prior, attempts):
    # Coura serializes sends per address and key. Each failure is either a
    # standalone refusal or one reservation immediately followed by its refusal.
    # The global count also catches reuse of an attempt outside this group.
    request = None
    for refusal in prior:
        if request is None and refusal.get("status") == "REQUESTED":
            request = refusal
            continue
        width = 1 if request is None else 2
        if not (_bound(request, refusal) and refusal["status"] == "REFUSED"
                and refusal["dispatch"] == "NOT_STARTED" and refusal["queue_item_id"] is None
                and refusal["recipient_id"] is None and "observer_body" not in refusal
                and attempts[refusal["attempt"]] == width):
            return False
        request = None
    return request is None


def _pair(request, result):
    if (not _bound(request, result) or result["status"] != "QUEUED"
            or result["dispatch"] != "POSSIBLE" or result["recipient_id"] != result["id"]):
        return None
    attempt, digest = result["attempt"], result["attempted_body_sha256"]
    if "observer_body" in result:
        body = result["observer_body"]
        if not isinstance(body, str) or sha256(body.encode("utf-8")).hexdigest() != digest:
            return None
    placed = _time(result["ts"])
    return Delivery(result["id"], result["queue_item_id"], attempt, digest, placed, result["sender"])


def _matches(stream, pending):
    # courier.records would take the journal lock a second time. Keep its
    # size and framing checks while reading under the existing lock.
    groups = defaultdict(list)
    items, attempts = Counter(), Counter()
    targets = {thread for _, thread in pending}
    while raw := stream.readline(MAX_RECORD + 1):
        if len(raw) > MAX_RECORD or not raw.endswith(b"\n"):
            raise ValueError("Incomplete or oversized Coura record")
        row = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        if not isinstance(row, dict):
            raise ValueError("Invalid Coura record")
        items[row.get("queue_item_id")] += 1
        attempts[row.get("attempt")] += 1
        if row.get("client") == "codex" and row.get("id") in targets:
            groups[row["id"], row.get("key")].append(row)

    events = []
    for (thread, _), rows in groups.items():
        if len(rows) < 2:
            continue
        item = rows[-1].get("queue_item_id")
        if ((item, thread) in pending and items[item] == 1
                and attempts[rows[-1].get("attempt")] == 2
                and _not_started(rows[:-2], attempts)):
            event = _pair(*rows[-2:])
            if event is not None:
                events.append(event)
    return events


@contextmanager
def _snapshot(courier, pending):
    path = courier.state / "journal.jsonl"
    targets = {a.identity for a in courier.recipients.values() if a.client == "codex"}
    candidates = {(item, thread) for item, thread in pending
                  if thread in targets and isinstance(item, str) and ID.fullmatch(item)}
    if (not candidates or courier.codex_mailbox is not False
            or type(courier.queue) is not CodexQueue or courier.queue._unloaded_probe is not None):
        yield []
        return
    with ExitStack() as locks:
        try:
            path.stat()
        except FileNotFoundError:
            yield []
            return
        except OSError as error:
            raise ValueError("Coura journal unavailable") from error
        try:
            if not locks.enter_context(try_file_lock(path)):
                raise JournalBusy("Coura journal busy")
            with path.open("rb") as stream:
                events = _matches(stream, candidates)
        except (OSError, Refused, TypeError, RecursionError) as error:
            raise ValueError("Unverified Coura journal") from error
        yield events


def deliveries(courier, pending: set[tuple[str, str]]) -> list[Delivery]:
    """Discover candidates from (native item ID, thread ID) pairs."""
    with _snapshot(courier, pending) as events:
        return events


@contextmanager
def recheck(courier, event: Delivery):
    """Keep Coura's journal lock for the caller's short, local handoff only."""
    with _snapshot(courier, {(event.item, event.thread)}) as events:
        if events != [event]:
            raise ValueError("Coura delivery changed")
        yield event
