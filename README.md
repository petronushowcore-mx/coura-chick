# Chick

![I am CHICK. Animated pixel-art poster by MxBv](assets/chick-poster.gif)

Chick shows the unread count and oldest unread age for a Claude or Codex conversation. It can also offer one short notice at a supported `PostToolUse` event so the recipient can read the inbox at a suitable point. Coura stores, delivers, and acknowledges the letters.

## Install from local checkouts

Choose a clean companion Coura checkout at the intended commit and record that commit. Use a fresh Python environment with setuptools and wheel already available. Install both packages from your local checkouts.

```text
git -C "PATH_TO_COURA" status --short
git -C "PATH_TO_COURA" rev-parse HEAD
python -m pip install --no-index --no-deps --no-build-isolation "PATH_TO_COURA"
python -m pip install --no-index --no-deps --no-build-isolation "PATH_TO_CHICK"
python -c "import courier; print(courier.__file__)"
python "PATH_TO_CHICK/tests/check_attention.py"
```

Chick uses Coura's `Inbox.owns`, `Inbox.attention_rows` and `Inbox.attention_snapshot` APIs. Choose the companion build by its commit, since a version label alone can refer to an older build without those APIs. The test uses temporary mailboxes and checks the installed Coura dependency without opening a Claude or Codex conversation.

## Use the Coura profile

```text
chick --config CONFIG attention RECIPIENT
chick --config CONFIG attention RECIPIENT --window
chick --config CONFIG attention RECIPIENT --hook
```

Use `--reader READER.json` when the selected address uses an existing external mailbox. The optional window needs Tk and a graphical display. A recipient can confirm an expected-reply offer with `--shown TOKEN`. This records confirmation of the offer. Use `coura --config CONFIG inbox-read RECIPIENT` and `inbox-ack RECIPIENT --read ID` to read and acknowledge an exact letter.

The [attention guide](docs/attention.md) covers the metadata reader, hook setup, and mailbox commands. [Release notes](docs/attention-release-notes.md) describe the behavior carried into this checkout.

## Family

- [Coura](https://github.com/petronushowcore-mx/notification-courier) delivers messages and small payloads between sessions.
- [Meta-Coura](https://github.com/petronushowcore-mx/meta-coura) receives signed delegated requests and verifies them against the receiver's registration.
