# Connecting the existing queue writer

`chick_owner.OwnerBridge` runs in the authorized host that already owns a loaded local Codex thread. It never starts an app server, attaches to a socket, reads a queue database or edits a conversation. The host must provide the [batch mailbox interface](retirement.md), verified intent history and an authenticated connection to the active queue writer. It must support original placement receipts, revision checks, atomic ACK holds and start receipts. Ordinary queue add/list/delete support alone is insufficient.

The host modules and the Codex server are external dependencies. Installing Chick alone does not enable automatic removal in Codex Desktop.

## Lifetime

1. Retain the host's route, profile and verified journal generation. Use the existing verified history on restart. Provision a new history only in an empty state directory. Adoption of an existing journal requires independently reconciled history. A hash computed from the current file alone cannot prove this.
2. Construct one bridge for the loaded writer before any ACK. Supply `current()` from the host's own per-thread access and capability checks. Return a `Binding(thread, route, profile, history.generation)` only while the host has the same writer and permission to perform all queue operations. Return `None` on disconnect, handover or denial. A running turn does not grant authority.
3. Keep the existing delivery path, letter storage, refusal handling, sleep policy, user pauses, pending predecessor check and PostToolUse ring. Supply the decision from that path as `due(thread, notice)`. It returns exactly True only when the existing sender would place the original notification. It must not reacquire the transition guard. `turn_open(thread)` reads the host's current turn state and returns True, False or None for unknown.
4. Call `deliver(notice)` instead of the native enqueue at that authorized point, outside the recipient lock. For deferred delivery, call it again after the host observes the turn boundary and rechecks the policy. If every letter has been read by then, there is nothing to place. Record the selected direct source only once. The bridge writes its own placement row in the courier journal. Do not separately invoke a CLI dispatcher or a second boundary logger. On ambiguity use the existing exact placement reconciliation before another attempt. The host must not turn a placement failure into generic queue add.
5. Keep the normal batch reader and ACK operation. Run the monitor on a worker, with the original thread's RPC available on a separate reader. Stop it and revoke the binding on unload. Persist every report. An inconclusive reply leaves work for owner reconciliation. A pause or explicit refusal does not authorize an automatic retry.

```python
from chick_owner import OwnerBridge
from ack_hold_owner_rpc import AckHoldOwnerRpc

bridge = OwnerBridge(
    wake, state, thread, rpc=host.request, rpc_type=AckHoldOwnerRpc,
    route=route, profile=profile, history=history,
    current=host.current_binding, due=host.original_placement_due,
    turn_open=host.turn_open, budget=10,
)
# Run this on a dedicated host worker.
def observe_receipts():
    bridge.monitor.run(stop_event, publish_report)

# Call this from the sender, outside the mailbox lock.
def on_delivery_due(notice_id):
    return bridge.deliver(notice_id)
```

`host.request(frame, seconds)` must enforce a deadline including writes and return only the correlated JSON-RPC response. Use `Replies(send)` if the host supplies raw frames. Feed responses to `receive` from the host reader, route unrelated frames back to their normal handlers, and call `close` on disconnect. The host must serialize writes and bound write time. Do not use the test harness as a production authority.

Run `tests/check_owner_bridge.py` and `tests/break_owner_bridge.py` with the same dependencies as the host tests in [retirement.md](retirement.md). The offline suite also checks response routing without the external host. These checks do not start a native server.
