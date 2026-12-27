# Retiring a Codex queue notice

A visible notice, a delivered letter and an acknowledged letter are separate events. The attention hook and window never acknowledge anything. The queue stays under the control of the active Codex owner.

## Acknowledge a Coura file inbox

Read the inbox and pass the exact letter IDs, in order, for the prefix you finished reading.

```text
coura --config CONFIG inbox-read RECIPIENT
chick --config CONFIG ack RECIPIENT --read ID1 ID2
```

This command uses Coura's file inbox for a Codex recipient. It advances the same cursor as Coura. Use one ACK path per batch. A previous direct `coura inbox-ack` has no Chick intent and cannot be reconstructed from a cursor alone. Repeating the Chick command with identical IDs recovers the recorded receipt. An interrupted write between the cursor and the read receipt is recoverable only when the exact expected cursor still matches. On a mismatch, inspect the inbox before proceeding.

The JSON response separates `ack` from `items`. For example, `ack=durable` and `status=owner_unavailable` means the letters have been acknowledged and the native result is unknown. A standalone CLI has no authenticated connection. It can record a read, describe a missing placement or owner, and leave the queue untouched. A host may supply the owner through the Python API. There is no socket discovery or second server.

Exit 0 covers a confirmed removal, no linked notice, an already absent item, a proven start or a protected unread remainder. Exit 2 with a JSON response requires checking the individual results. Invalid arguments also return 2 and print usage to stderr. Exit 1 reports a rejected command or inbox failure. Only an item with `status=removed`, `owner_state=removed` and `readback=absent` confirms removal.

## Host contract

For automatic handling of batch read receipts, see [Connecting the existing queue writer](owner.md).

Use an authenticated, deadline-bound adapter on the existing owner's connection. Its placement receipt must survive edits and starts. Its operation journal must be durable and idempotent. Preparing a hold must compare the original revision and exclude concurrent edits and dispatch, including accepted starts whose rows are still visible. Never advertise support based solely on a schema. A host with unconditional deletion alone cannot enable this feature.

```python
from chick_retire import Owner, acknowledge, acknowledge_batch, bound_stage_queue

owner = Owner(thread_id, route, profile, api, allowed)
# Supply this as mechanical_queue when constructing the sender's Coura Courier.
queue = bound_stage_queue(state_dir, owner)

# On the receiver, bind a fresh deadline to the same owner and profile.
report = acknowledge(courier, recipient_address, read_ids, owner=owner)
```

The optional runner binds one mechanical stage to Coura's requested attempt and physical letter before returning its queue receipt. It uses `place_original_mail` and never launches a command. Plain command placements, unbound resumed batches, reminders and manual messages do not acquire that proof. Use the existing Coura queue for unrelated deliveries. The runner does not implement Coura's separate process-start guard for resumed batches.

For a host with a batch mailbox, use its existing snapshot and per-letter results.

```python
report = acknowledge_batch(
    mailbox, snapshot["batch"], results,
    guard=recipient_and_reminder_guard,
    load_reminders=read_complete_reminder_history,
    log=recipient_retirement_log, owner=owner,
)
```

Use a dedicated local log per recipient. The guard must exclude delivery transitions and reminders in the host's normal lock order. Chick takes the mailbox lock after recording results and syncs the exact receipt again under that lock. The integration uses the host's mailbox replay, placement plans, revision evidence and queued-wake recheck. The host supplies these APIs and its strict `AckHoldOwnerRpc` adapter. Neither is installed by this package. An older inbox without that evidence is ACK-only.

The membership check includes letters that arrived after placement or after the read snapshot. A partial read, a non-read outcome or an outstanding ordinary notice preserves the wake. A subsequent read can recover a previously deferred operation using its own original batch and item. The file-inbox path also preserves paused letters. A newly queued unrelated message is never a substitute for an original receipt.

### Automatic retirement on an existing batch host

Use this observer when the host still writes its ordinary `batch_ack` receipts.
Attach it before the first receipt to be observed. New placements must use the
same owner's `place_original_mail` and preserve the original frame, revision
and notice history. Keep one retirement worker per recipient. An existing
host intent belongs to that host's recovery path.

```python
from threading import Event, Thread
from ack_hold_owner_rpc import AckHoldOwnerRpc
from chick_retire import monitor_host

monitor = monitor_host(
    wake_peer, state, thread_id, rpc=owner_request, rpc_type=AckHoldOwnerRpc,
    route=route, profile=profile, history=verified_history,
    authorized=still_authorized, budget=5,
)
stop = Event()
worker = Thread(target=monitor.run, args=(stop, publish))
worker.start()
# The host continues its regular receive and ACK loop.
# At shutdown, call stop.set() and worker.join() before closing the transport.
```

The owner connection must support independent response dispatch while the
worker is waiting. The connection, route, profile and verified journal come
from the authenticated host. The observer never creates or adopts a journal
and never authorizes itself. An incompatible host is refused at attachment.
Both the local ACK and remote result must be observed. A missing reply
produces a separate report even if the same operation can later be verified.

The observer stores a byte offset and prefix digest under
`chick-observer/<thread>/observed.jsonl`. It never converts an existing snapshot
or an old unread entry into an ACK. A new monitor establishes its boundary at
the end of the mailbox. Restore with the same state directory. A missing or
changed mailbox prefix, lost authorization or invalid journal needs operator
attention. The callback receives a stop report on a replay error. Reports of
attempts are in `retirement.jsonl`.

For a lost transport reply the observer correlates the original operation
after a delay or restart. A proven prepared hold after a lost preparation
may be committed. A lost commit requires a proven removed state and a fresh
complete list. An ambiguous hold stays protected. The worker does not infer a
start from a null preparation result, issue a second preparation in recovery
or repeat a rejected mutation. A correlated positive start receipt is
reported as `started`. With only a null reply, inspect the `not_prepared`
report for its start and current revision observations.

### Owner methods

| Adapter method | Required evidence |
| --- | --- |
| `lookup_mail_placement_receipt` | Original thread, notice, attempt, item, input digest, payload digest and integer revision |
| `inspect` | Correlated observation of this operation, or an explicit absent hold |
| `check_old_pending` | Exact pending input and revision, or verified absence on a complete list |
| `prepare` | Atomic pending-only hold on the original revision |
| `resolve` | Commit for the same operation, subject and revision |
| `inspect_start` | Acceptance receipt for the same item and revision |

The adapter rejects malformed replies, mismatched request IDs and incomplete list pages. The `allowed` callback must check current authority, pauses, continuity and capabilities each time. The owner enforces these conditions at mutation time. Method names, thread selection, route and profile never come from the message body.

### Recovery

- `refused`, `owner_not_authorized` and `owner_mismatch` preserve the restriction. Resolve the cause with the owner before any retry.
- `prepare_unconfirmed` and `commit_unconfirmed` require inspection of the same stable operation. A prepared hold remains protected while delivery is paused or mail is unread.
- `revisionChanged`, `pending_mismatch`, `not_pending` and `started` never cause a retry at a newer revision.
- `already_absent` alone supplies no evidence about who removed or started an item. `absence_unconfirmed` retains the owner's response for follow-up.
- Keep the Coura state directory intact. The per-thread files under `attention` contain IDs, digests and outcomes. Restrict access like other mailbox state.

## Offline checks

Run `python -B -X utf8 tests/check_all.py` and `python -B -X utf8 tests/break_chick_retire.py` with the pinned Coura dependency installed or `CHICK_COURA_SOURCE` set. For optional integration checks set `CHICK_BATCH_SOURCE` to the complete matching host library directory, including `wake_peer.py`, `mail_batch_core.py`, `ack_hold_intent.py`, `chat_sleep.py` and `ack_hold_owner_rpc.py`. Run `tests/check_batch_host.py` and `tests/break_chick_retire.py --host` with the same Python interpreter. All checks use temporary mailboxes and a simulated queue.
