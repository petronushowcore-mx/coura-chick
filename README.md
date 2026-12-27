# Chick

![I am CHICK. Animated pixel-art poster by MxBv](assets/chick-poster.gif)

Chick shows the unread count and oldest unread age for a Claude or Codex conversation. It can also offer one short notice at a supported `PostToolUse` event so the recipient can read the inbox at a suitable point. Coura stores, delivers, and acknowledges the letters.

## Install

In a fresh Python environment with Git available, run this from a Chick checkout.

```text
python -m pip install .
```

Chick pins Coura 0.2.0 to commit `f14fa8b028b31ddfddca7707d6370143c84799b6`. It uses Coura's `Inbox.owns`, `Inbox.attention_rows` and `Inbox.attention_snapshot` APIs.

## Verify with local source

Point `CHICK_COURA_SOURCE` at a clean Coura checkout of that exact commit. These checks use temporary mailboxes and need no installation or running Claude or Codex client.

```sh
git -C "PATH_TO_COURA" status --short
git -C "PATH_TO_COURA" rev-parse HEAD
CHICK_COURA_SOURCE="PATH_TO_COURA" python -B -X utf8 tests/check_attention.py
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

## Acknowledge Codex mail

After reading an exact prefix of a Coura file inbox, use `chick --config CONFIG ack RECIPIENT --read ID1 ID2`. The command acknowledges those letters and reports the native queue outcome separately. Removal requires a host with original placement receipts and an atomic pending-only hold. The standalone command leaves native items in place.

See [Codex notice retirement](docs/retirement.md) for the batch mailbox interface, recovery and offline checks. The [queue owner guide](docs/owner.md) explains how a compatible host can observe read receipts automatically. Installing Chick alone does not enable automatic removal in Codex Desktop.

## Family

- [Coura](https://github.com/petronushowcore-mx/notification-courier) delivers messages and small payloads between sessions.
- [Meta-Coura](https://github.com/petronushowcore-mx/meta-coura) receives signed delegated requests and verifies them against the receiver's registration.
- [Zanuda](https://github.com/petronushowcore-mx/coura-zanuda) publishes addressed snapshots and offers a portable observation policy.
