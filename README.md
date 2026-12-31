# Chick

![I am CHICK. Animated pixel-art poster by MxBv](assets/chick-poster.gif)

Chick shows the unread count and oldest unread age for a Claude or Codex conversation. It can also offer one short notice at a supported `PostToolUse` event so the recipient can read the inbox at a suitable point. Coura stores, delivers, and acknowledges the letters.

**New in 0.3.0** — [Open queued Codex conversations on Windows](docs/wake.md) after a minute without keyboard or mouse input. This optional listener can switch tabs. It waits for local mail events without scheduled model calls.

## Install

In a fresh Python 3.10 or later environment with Git available, run these commands from a Chick checkout or the unpacked source directory.

```text
python -m pip install .
python -m pip show coura-chick
```

Chick pins Coura 0.2.0 to commit `f14fa8b028b31ddfddca7707d6370143c84799b6`. It uses Coura's `Inbox.owns`, `Inbox.attention_rows` and `Inbox.attention_snapshot` APIs.

## Verify with local source

Point `CHICK_COURA_SOURCE` at a clean Coura checkout of that exact commit. These checks use temporary mailboxes and need no installation or running Claude or Codex client.

```sh
git -C "PATH_TO_COURA" status --short
git -C "PATH_TO_COURA" rev-parse HEAD
CHICK_COURA_SOURCE="PATH_TO_COURA" python -B -X utf8 tests/check_all.py
```

In PowerShell, set `$env:CHICK_COURA_SOURCE = 'PATH_TO_COURA'` before running the same Python command.

## Use the Coura profile

```text
chick --config CONFIG attention RECIPIENT
chick --config CONFIG attention RECIPIENT --window
chick --config CONFIG attention RECIPIENT --hook
```

Use `--reader READER.json` when the selected address uses an existing external mailbox. The optional window needs Tk and a graphical display. A recipient can confirm an expected-reply offer with `--shown TOKEN`. This records confirmation of the offer. Use `coura --config CONFIG inbox-read RECIPIENT` and `inbox-ack RECIPIENT --read ID` to read and acknowledge an exact letter.

The [attention guide](docs/attention.md) covers the metadata reader, hook setup, and mailbox commands. [Release notes](docs/attention-release-notes.md) describe the behavior carried into this checkout.

## Wake Codex Desktop on Windows

Use a Coura profile that sends directly to the Codex queue. Run `check` first to inspect the Windows URL handler, the journal scan and pending candidates. It opens no tabs.

```text
chick --config CONFIG wake check
chick --config CONFIG wake watch
```

`watch` also checks messages already waiting. Chick asks Windows to open a conversation only when a single unchanged message matches a Coura receipt, the last turn had finished by the time the message was queued and the user has been idle for at least 60 seconds. Opening a tab can start a queued turn and use your model allowance. File-only deliveries stay in the inbox.

To limit which sender labels can trigger an opening, put `wake_senders` in a separate `CONFIG.wake.json` file. Labels are case-sensitive and do not authenticate the sender. The [Windows guide](docs/wake.md) covers the filter, temporary retries, sign-in startup and how to stop the listener.

## Acknowledge Codex mail

Read the Coura file inbox for a Codex recipient. Starting with the oldest unread letter, pass the IDs you have read in order.

```text
coura --config CONFIG inbox-read RECIPIENT
chick --config CONFIG ack RECIPIENT --read ID1 ID2
```

Check both `ack` and `items` in the JSON response. A durable read receipt can accompany exit code 2 if the queue owner is unavailable. The standalone command leaves native items in place. Removal requires a host with original placement receipts and an atomic hold on the pending revision.

See [Codex notice retirement](docs/retirement.md) for the batch mailbox interface, recovery and offline checks. The [queue owner guide](docs/owner.md) explains how a compatible host can observe read receipts automatically. Installing Chick alone does not enable automatic removal in Codex Desktop.

## Family

- [Coura](https://github.com/petronushowcore-mx/notification-courier) delivers messages and small payloads between sessions.
- [Meta-Coura](https://github.com/petronushowcore-mx/meta-coura) receives signed delegated requests and verifies them against the receiver's registration.
- [Zanuda](https://github.com/petronushowcore-mx/coura-zanuda) publishes addressed snapshots and offers a portable observation policy.
