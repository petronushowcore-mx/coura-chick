# Open queued Codex conversations on Windows

A letter can wait in a Codex Desktop queue until someone opens the conversation. Chick watches the local Coura delivery journal and asks Windows to open the matching conversation after at least **60 seconds without keyboard or mouse input**. This may change the selected tab, even if you are reading or watching a video. Codex may then process the queued message and use your usual model allowance.

The listener is optional. It uses Windows directory notifications, with no scheduled model calls. Starting it also checks eligible items already pending in the configured profile.

## Choose a profile

Use the default local Windows Codex Desktop profile, a working `codex://threads/` URL handler and a Coura profile that already delivers directly to the Codex queue. Keep that profile, its state directory and the Python installation private to your Windows account. Choose only recipients you want Chick to open.

Here is an example profile. Replace the sample ID and the path with your recipient and existing queue executable. The sender and listener must use the same local state directory.

```json
{
  "state_dir": "./mail-state",
  "recipients": {
    "desk": {"client": "codex", "id": "11111111-1111-4111-8111-111111111111"}
  },
  "codex_queue_command": ["C:/Apps/Codex/codex.exe"]
}
```

The executable must support Coura's direct `queue --thread ID --message TEXT` protocol with an exact queue item and recipient echo. Chick never invokes the sender. File-only mailboxes (`codex_mailbox`), mechanical stage signals, hook events and urgent deliveries are outside this listener's scope. For file inbox receipts see [acknowledging mail](retirement.md).

## Try it in the foreground

After [installing Chick](../README.md#install), replace `CONFIG` with the profile path.

```text
chick --config CONFIG wake check
chick --config CONFIG wake watch
```

`check` reports idle milliseconds, the stop flag and matching receipt candidates. An empty list means no verified candidate was found. Other items can still be queued. An eligible item is subject to fresh checks at handoff. The check never opens a conversation.

If you want to send a real test letter to a consenting recipient, use a unique key in a second terminal.

```text
coura --config CONFIG send desk --key sample-1 --sender writer --note "Please review the draft."
```

Leave the keyboard and mouse alone for a minute. Look for an `open_requested` entry in `chick-wake/events.jsonl` under the Coura state directory. A later `readback` reports whether a matching native user message was observed and whether the item remains pending. Neither is a read receipt. This feature never acknowledges a letter, edits a queue or cancels an active turn.

## Start at sign-in or stop

```text
chick --config CONFIG wake install
chick --config CONFIG wake stop
chick --config CONFIG wake uninstall
```

Each command is independent. Install writes one per-user Startup shortcut for the **next sign-in** using this installation's `pythonw.exe` and the Windows Shell Link interface. It requires hard link support in the Startup directory. A shortcut for a different installation or profile is left alone. Uninstall the shortcut before moving or deleting your virtual environment.

`stop` requests a persistent pause. Wait for `stopped` in the local log. An action already handed to Windows cannot be recalled. `uninstall` removes only the verified shortcut and does not stop a running watcher. To start again, clear the pause explicitly and start the listener.

```text
chick --config CONFIG wake resume
chick --config CONFIG wake watch
```

The listener exits if the profile changes. Restart it after editing the profile. A single listener holds the instance lock per state directory.

## Checks and limitations

- Chick matches a unique Coura request and successful queue receipt to the registered thread, item ID and exact UTF-8 message hash. It waits 12 seconds for normal dispatch, then waits for idle time. Open requests are spaced at least one minute apart while the listener is running.
- The item must be the only pending input in that thread, with an unchanged timestamp and a single plain text message. An archived, active, interrupted or unverifiable thread is skipped. A completed turn newer than the item also blocks opening. A new journal change or a restart can cause another inspection.
- Chick reads the default profile's `queue_1.sqlite`, `state_5.sqlite` and session logs in read-only mode. These Desktop formats can change. Turn checks use the last 8 MiB. Compressed logs require a Node.js installation under Program Files with streaming Zstandard support. An unrecognized format or missing decoder prevents opening.
- The final local checks and Windows URI handoff are separate operations. Input or a turn can still start between them. The listener cannot determine which tab a user is reading. It never uses a second Codex server.
- Before a handoff, Chick persists an item-specific `.once` file. A lost response, failed shell call or crash can leave that item pending. Check Desktop manually in that case. The listener will not retry a claimed item. Keep the claim files to preserve this behavior across restarts.
- The log records local IDs, times and outcomes without message bodies. Treat it as private. Readback is bounded and may miss a native event if the log rotates or grows quickly.

## Offline verification

Run these commands from the extracted source after installation or with the [pinned Coura checkout](../README.md#verify-with-local-source).

```text
python -B -X utf8 tests/check_all.py
python -B -X utf8 tests/break_chick_wake.py
```

The tests use disposable profiles and intercept the Desktop handoff. Real directory notifications and shortcut checks run only on Windows.
