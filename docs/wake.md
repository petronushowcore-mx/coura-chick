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

### Optional sender filter

Without a filter, any sender label on an otherwise eligible delivery can trigger an opening. To limit the labels, create a file next to the Coura profile. For `mail.json`, name it `mail.json.wake.json`. Leave the Coura profile unchanged. Use the same profile path for each command. A shortcut keeps the selected name even when it points to a symbolic link.

```json
{"wake_senders": ["writer", "editor"]}
```

Use only `wake_senders` and supply a nonempty array of distinct, nonempty strings of up to 100 characters each. Chick matches the receipt's `sender` exactly, including case. Anyone who can send through the profile can supply a label. The filter cannot verify identity or prevent delivery to the queue.

Restart the listener after adding, changing or removing the filter. An invalid filter blocks watching. You can still run `wake stop` and `wake uninstall`.

## Try it in the foreground

After [installing Chick](../README.md#install), replace `CONFIG` with the profile path.

```text
chick --config CONFIG wake check
chick --config CONFIG wake watch
```

`check` never opens a conversation. It reports `idle_ms`, `stopped` and the following diagnostics. Check `scan` before interpreting an empty `items` list.

| Field | How to read it |
| --- | --- |
| `handler` | `registered` means Windows has a handler for the `codex` URL scheme. `handler_missing` means none was found. `handler_unknown` means Chick could not verify registration. Only `registered` permits a request. |
| `scan` | `ok` means the scan completed. `journal_busy` means another process held the journal lock. `scan_failed` means Chick could not verify the data. Retry the check after the journal or queue becomes available. |
| `last_scan_issue` | Inspect this field for details of a scan problem. |
| `items` | Candidates with matching Coura receipts. Other items can still be queued. Chick rechecks each `eligible` item before opening. |
| `items[].queue_journal_delta_ms` | Queue creation time minus the Coura queue receipt time, in milliseconds, when available. A positive value means the queue timestamp is later. |

Chick logs a time difference of 90 seconds or more in either direction. The accepted range is −120,000 to +120,000 ms, including both endpoints. Outside that range, `clock_skew` blocks the opening. Check the timestamps and the system clock.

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

Each command is independent. `install` writes one per-user Startup shortcut for the **next sign-in** using this installation's `pythonw.exe` and the Windows Shell Link interface. It requires hard link support in the Startup directory. A shortcut for a different installation or profile is left alone. Uninstall the shortcut before moving or deleting your virtual environment.

`stop` requests a persistent pause. Wait for `stopped` in the local log. An action already handed to Windows cannot be recalled. `uninstall` removes only the verified shortcut and does not stop a running watcher. To start again, clear the pause explicitly and start the listener.

```text
chick --config CONFIG wake resume
chick --config CONFIG wake watch
```

Only one listener can run per state directory. The listener exits if the profile changes. Stop it before changing `state_dir` so the pause applies to the original directory.

## Checks and limitations

Chick matches the registered recipient, Coura dispatch attempt, native queue item ID and SHA-256 hash of the exact UTF-8 message. It needs a unique `REQUESTED` record followed by a matching `QUEUED` receipt. Earlier attempts under the same key are allowed only if each ended in a verified `REFUSED` with `dispatch` set to `NOT_STARTED`. Chick skips the item if any earlier attempt may have delivered the message or if the history is incomplete or contradictory.

Chick waits 12 seconds for normal dispatch, then waits for idle time. Open requests are spaced at least a minute apart while the listener runs.

### When Chick checks again

- Before requesting an opening, Chick checks that Windows has a URL handler. For temporary problems such as a missing handler, a busy database or a second pending item in the thread, it checks again every 30 seconds for up to 10 minutes. No new letter is needed. Each attempt repeats the safety checks.
- The message must be the only pending input in the thread, with an unchanged timestamp and a single plain text message. Chick skips archived, active, interrupted or unverifiable conversations. Completing a new turn after the item was queued still blocks the opening (`newer_turn`).
- Chick reads the default profile's `queue_1.sqlite`, `state_5.sqlite` and session logs in read-only mode. These Desktop formats can change. Turn checks use the last 8 MiB. Compressed logs require a Node.js installation under Program Files with streaming Zstandard support. An unrecognized format or missing decoder prevents opening.

### What a request means

Keep the state directory on a local volume that supports hard links, such as NTFS. Chick saves an item-specific `.once` file before asking Windows to open a tab. If writing the file fails before the request, Chick makes no call to Windows and can check the item again. If the retry window expires during sleep, Chick waits for a new scan or restart. An existing `.once` blocks another attempt even after a restart. If the shell fails, its response is lost or the listener crashes after saving the file, check Desktop manually. Keep the `.once` files.

The final checks and the Windows handoff are separate operations. Input or a turn can still start between them. The listener cannot determine which tab you are reading. It never uses a second Codex server.

The private log `chick-wake/events.jsonl` records local IDs, times and outcomes without message bodies. When the log exceeds 1 MiB, Chick keeps one archive, `events.jsonl.1`. Rotation leaves `.once` files alone. Readback is bounded and may miss a native event if the session log rotates or grows quickly.

## Offline verification

Run these commands from the extracted source after installation or with the [pinned Coura checkout](../README.md#verify-with-local-source).

```text
python -B -X utf8 tests/check_all.py
python -B -X utf8 tests/break_chick_wake.py
```

The tests use disposable profiles and intercept the Desktop handoff. The second command changes one condition at a time in a temporary copy and checks that the corresponding test fails. CI runs it on Windows and Linux with Python 3.12. Real directory notifications and shortcut checks run only on Windows.
