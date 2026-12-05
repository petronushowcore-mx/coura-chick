# Chick attention

Attention offers a short notice at the next supported PostToolUse event for the configured conversation. It tells the conversation how many messages are pending. It can read the inbox now or defer until a safe checkpoint. Attaching the optional notice does not advance the mailbox cursor or acknowledge a letter.

## Use it

Get the current unread count and oldest age for a Coura profile:

```text
chick --config CONFIG attention RECIPIENT
chick --config CONFIG attention RECIPIENT --window
```

RECIPIENT is a configured Claude or Codex session UUID alias. The optional local window needs Python with Tk support (`tkinter`) and a graphical display. It refreshes independently of the conversation. If the window cannot initialize, it explains the failure on stderr and exits with status 2. Run `attention` without `--window` for terminal status. It shows an unavailable state if a read fails. Reading a window or changing the age never emits a hook notice.

For a Coura file inbox, use `coura --config CONFIG inbox-read RECIPIENT` to print the current batch. Then use `coura --config CONFIG inbox-ack RECIPIENT --read ID ...` with the exact ordered prefix that was read. A later arrival stays unread. The inbox retains a letter when the separate local signal fails. The send receipt reports stored mail and the signal error. Reusing the same send key leaves the original letter available without a second copy. The `coura show` command advances the cursor after output. Profiles that need explicit acknowledgement should use the two separate commands for reading and ACK.

The offset, inbox identity and paused positions are saved together by one replacement. An existing numeric cursor and its identity sidecar are read at their recorded position. For a Coura file inbox, each of `show`, `inbox-ack`, and MCP `read_inbox` migrates the cursor when that operation advances it. A client using the older file format must be stopped before switching that inbox.

### Submit a completed stage

Keep progress notes with the person or conversation doing the work. On completion,
send the reviewer one ordinary submission with a stable stage ID, the revision
being handed over, a short result and a reference the reviewer can open.

```text
coura --config CONFIG send-stage REVIEWER --sender AUTHOR --stage-id project/step-2 --revision r7 --evidence REPORT --result "Completed the replay check"
```

Coura derives the key from the stage ID and revision. The full recipient address
scopes that key. Repeating the same submission preserves the original letter.
A different sender, result or evidence for the same recipient, stage and revision
is refused. Use a new revision for a new completed result. The supplied fields
describe the sender's handoff. Coura does not verify completion or the evidence.
Reply to a specific request, ask for a decision or flag a stop through the
appropriate existing route. Track a missed work deadline against the current
stage in the work plan.

The file inbox saves the letter before attempting the local signal. A `STORED`
receipt confirms storage. `signal` reports `RING_UPDATED`, `RING_UNCONFIRMED`
or `UNMEASURED`. Updating the ring confirms the local signal file operation on a regular
file. A directory at that path leaves the signal unconfirmed.
Native display or start needs evidence from the client. If a final receipt
cannot be written, the outcome remains unknown and the key stays reserved.
Open the same inbox to recover a saved submission. Repeating the submission
with a held key does not attempt another signal.

Use `inbox-read` and acknowledge the exact letter ID with `inbox-ack`.
Acknowledgement records receipt of the letter. Review and acceptance are separate.
Attention can surface the saved letter at the next supported event even if the
ring update was unconfirmed. Pausing hides it from active reads and attention.
An operator can resume the same letter ID later. This command requires a Coura
file inbox. The native Codex queue route tracks queue placement separately and
does not provide this storage-and-acknowledgement contract.

### Pause a letter

In a Coura file inbox, read the pending IDs first. Then an operator can put an
unacknowledged letter to sleep, look it up later, or return one or all sleeping
letters for that recipient to the active queue.

```text
coura --config CONFIG inbox-read RECIPIENT
coura --config CONFIG inbox-pause RECIPIENT --id LETTER_ID
coura --config CONFIG inbox-read RECIPIENT --paused
coura --config CONFIG inbox-resume RECIPIENT --id LETTER_ID
coura --config CONFIG inbox-resume RECIPIENT --all
```

A sleeping letter stays on disk across restarts. The normal read, show, watch
and attention paths skip it. The exact active prefix can still be acknowledged,
including letters that arrived after a sleeping one. Resuming makes the same
letter ID available again in mailbox order. The attention hook can offer it
again at the next supported event. After saving a nonempty resume, Coura updates
the local signal file once for that recipient, including when resuming all.
The resume receipt reports `RING_UPDATED`, `RING_UNCONFIRMED` or
`NOT_ATTEMPTED` for an empty selection. A local signal failure leaves the
reported IDs active. Host wake and reading have separate receipts.
There is no automatic wake deadline.

A local operator can request the configured native Codex signal for one already
resumed mechanical stage letter with its exact ID:

```text
coura --config CONFIG inbox-signal-resumed RECIPIENT --id LETTER_ID
```

The command uses the storage receipt and the existing per-stage signal key.
It makes no new inbox entry. A previous queue receipt may be returned on a
repeat. An unknown signal outcome stays reserved. If the letter is acknowledged,
paused or resumed again before process creation, the obsolete selection does not
reserve a signal. A queue receipt establishes placement and the native item ID.
The local `inbox-resume --all` resumes all sleeping letters and updates the
mailbox signal once. For the configured native Codex route, an operator can then
request a single queue signal for the active, resumed mechanical stage letters
that have no signal reservation:

```text
coura --config CONFIG inbox-signal-resumed RECIPIENT --all
```

The receipt lists the new signal members and separately lists previously held
letters. Regular inbox letters remain available for the same recipient. Coura
rechecks the selected group before reserving; if a member changes, the group can
be inspected and selected again. An unknown queue outcome holds every member of
its reservation. Keep the queue journal and its stage batch manifests together.
Coura also records one compatible reservation per stage key before starting the
Queue process. A sender using the previous stage-key journal format can share
these reservations when it uses the same state directory and queue journal.
An interruption before all per-key records are durable prevents the batch
process from starting. A sender using the previous format can report an unknown
outcome if it has a reservation and its terminal receipt is unavailable.
A notification already emitted before pausing cannot be withdrawn. Before
switching back to an older Coura reader, resume and acknowledge held letters.
The older reader refuses an inbox cursor that still carries held letters.
If saving a pause, resume or ACK succeeds and printing fails, stderr reports
INBOX_OUTPUT_FAILED with the saved IDs when stderr is available. Read the inbox
before retrying.

Claude uses the existing Coura file inbox. For a Codex profile that should use
the same pause controls, set `"codex_mailbox": true` in its Coura configuration
and omit `codex_queue_command`. The built-in Codex file inbox uses a distinct
recipient path and supports local notice, read, ACK, pause and resume. Configure
the PostToolUse hook for that profile without `--reader`. This setting has no
effect on items already in the application's own native Codex queue.

For Codex profiles using their existing native mailboxes, point attention at the reader for the mailbox you already use. Add `--reader READER.json` to the commands above. Keep the existing read and acknowledge commands for that mailbox.

```json
{"argv":["/absolute/path/to/your-mailbox-reader"],"timeout":1.0}
```

The reader receives `{"schema":"coura.attention.mailbox.v1","recipient":"codex:FULL-UUID"}` on stdin and returns the same schema and recipient plus an ordered `letters` array with `id` and `stored_at` for each unread letter. Use the real ISO 8601 UTC storage time ending in Z, or null when the mailbox has no storage timestamp. Match the requested recipient before reading. Return a failure, rather than a partial or empty result, for an unreadable mailbox. The reader needs no letter bodies and does not create read snapshots or acknowledgements. A recipient-controlled reader for either client can also return `expected_reply_ids`, an optional list of distinct unread letter IDs. Include an ID only when your reader can match the incoming sender and reply reference to an open request of that recipient. Omit the list if the mailbox cannot establish this link. The built-in Claude reader has no reply metadata and treats its letters as ordinary mail.

## Operational limits

- The hook and window use nonblocking locks and a 0.1-second scan budget for Coura file inboxes. Terminal status uses the regular mailbox lock wait. Even a read can create lock files and their directories. The unread cursor stays at its current position.
- The attention database waits up to 0.1 seconds to acquire a SQLite lock when offering or confirming a notice. These scan and lock budgets apply to those operations. Total command time also includes startup and output.
- An external reader defaults to a 1-second timeout and accepts a configured timeout up to 5 seconds. After a timeout, Chick asks the runner to terminate the direct child and waits up to 2 more seconds for its exit. A reader whose exit could not be confirmed, or any of its descendants, may still be running.
- The external reader's stdout is limited to 8,192 bytes of UTF-8 JSON. The hook accepts up to 1,048,576 bytes of JSON on stdin. The reader view must name the same full recipient and contain distinct unread letter IDs. Chick trusts the configured reader to report the mailbox accurately. If any unread letter lacks a storage time, the oldest age is unavailable.

If the inbox is busy, the scan runs over budget, or the reader fails, the hook reports unavailability on stderr and returns `{}` without recording a new offer. A later eligible event can try again. The window shows unavailable metadata and schedules its next refresh. Terminal status returns a refusal rather than an empty count. To diagnose a hook or window failure, run terminal status with the same configuration and reader.

## Optional native hook

Register the following literal argument list at PostToolUse for the selected profile, using the client’s normal hook settings. For a CLI that does not support this event or additional context, use the local window and the existing explicit read path.

```text
chick --config CONFIG attention RECIPIENT --hook
chick --config CONFIG attention RECIPIENT --reader READER.json --hook
```

### Codex on Windows

For a profile whose `Bash` hooks run through PowerShell, add this entry to its `hooks.json`. Replace the paths and `codex-mailbox` with your own paths and configured recipient alias. Confirm the hook in Codex before using it.

```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "^Bash$",
        "hooks": [
          {
            "type": "command",
            "command": "& 'C:/path/to/chick.exe' '--config' 'C:/path/to/coura.json' 'attention' 'codex-mailbox' '--reader' 'C:/path/to/reader.json' '--hook'",
            "timeout": 5
          }
        ]
      }
    ]
  }
}
```

Use the first command above for Claude's built-in inbox. Register it under Claude's `PostToolUse` settings for the intended profile and matcher. A launcher passes the event JSON through stdin and returns Chick's stdout as the hook response.

### Notice behavior

The hook verifies the event's full session ID. An ordinary letter can trigger a notice once. A newly stored ID can trigger another notice whose unread count includes earlier deferred mail. This relies on mailbox IDs being stable and never reused for that recipient.

A reply to an open request gets an expected-reply notice on the next supported event, even if its ordinary notice appeared earlier. While the reply remains unread and expected, Chick can offer it once more on a supported event at least 60 seconds after its first expected-reply offer. Chick keeps both offers across restarts. A recipient that actually saw either notice can confirm it using its token:

```text
chick --config CONFIG attention RECIPIENT --shown TOKEN
```

This confirmation suppresses the expected-reply retry for the letters covered by that token. Use the same Coura state directory for hook notices and confirmation. A recorded offer describes an attempt to attach context. The client can drop it after Chick records the offer. `--shown` records the recipient's confirmation for that token. Use the mailbox's read and ACK receipts to establish that the exact letter was read and acknowledged.

A `PostToolUse` hook can attach context only at an eligible event. Use the window for count and age during a running tool call or use the ordinary inbox commands. Chick offers ordinary mail once per offer and an expected reply at most twice as an expected reply, including when that letter already prompted an ordinary notice. Existing wake and delivery routing are independent.
