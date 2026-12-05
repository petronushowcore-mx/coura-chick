"""Unread mailbox metadata and recipient-scoped notices at native hook boundaries."""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from uuid import UUID, uuid4


VIEW_SCHEMA = "coura.attention.mailbox.v1"
ATTENTION_IO_BUDGET = 0.1
EXPECTED_RETRY_SECONDS = 60
OFFER_TOKEN = re.compile(r"[0-9a-f]{32}")


def check_recipient(address):
    if not isinstance(address, str):
        raise ValueError("Invalid attention recipient")
    client, _, sid = address.partition(":")
    if client not in ("claude", "codex") or str(UUID(sid)) != sid:
        raise ValueError("Attention requires a full Claude or Codex session UUID")
    return address


@dataclass(frozen=True)
class MailStatus:
    recipient: str
    ids: tuple[str, ...]
    oldest_age_seconds: int | None
    expected_reply_ids: tuple[str, ...] = ()
    offer_ids: tuple[str, ...] = ()

    @property
    def count(self):
        return len(self.ids)

    @property
    def generation(self):
        raw = json.dumps([self.recipient, sorted(self.offer_ids or self.ids)], separators=(",", ":"))
        return sha256(raw.encode("utf-8")).hexdigest()


def read_status(recipient, view, *, now: datetime | None = None):
    """Validate a recipient-scoped mailbox view. Missing legacy times stay unknown."""
    check_recipient(recipient)
    if (not isinstance(view, dict) or view.get("schema") != VIEW_SCHEMA
            or view.get("recipient") != recipient or not isinstance(view.get("letters"), list)):
        raise ValueError("Invalid attention mailbox view or recipient")
    now = datetime.now(timezone.utc) if now is None else now
    oldest, ids, offer_ids, unknown = None, {}, {}, False
    for letter in view["letters"]:
        if not isinstance(letter, dict):
            raise ValueError("Invalid attention letter")
        ident = letter.get("id")
        if not isinstance(ident, str) or not ident or len(ident) > 256 or ident in ids:
            raise ValueError("Invalid or duplicate attention letter ID")
        offer_id = letter.get("offer_id", ident)
        if not isinstance(offer_id, str) or not offer_id or len(offer_id) > 256:
            raise ValueError("Invalid attention offer identity")
        ids[ident] = None
        offer_ids[ident] = offer_id
        timestamp = letter.get("stored_at")
        if timestamp is None:
            unknown = True
            continue
        if not isinstance(timestamp, str) or not timestamp.endswith("Z"):
            raise ValueError("Invalid attention storage time")
        parsed = datetime.fromisoformat(timestamp[:-1] + "+00:00")
        oldest = parsed if oldest is None else min(oldest, parsed)
    expected = view.get("expected_reply_ids", [])
    if (not isinstance(expected, list)
            or any(not isinstance(ident, str) or ident not in ids for ident in expected)
            or len(set(expected)) != len(expected)):
        raise ValueError("Expected replies must be distinct unread letter IDs")
    age = None if unknown or oldest is None else max(0, int((now - oldest).total_seconds()))
    if len(set(offer_ids.values())) != len(offer_ids):
        raise ValueError("Duplicate attention offer identity")
    return MailStatus(recipient, tuple(ids), age, tuple(expected), tuple(offer_ids.values()))


@dataclass(frozen=True)
class Notice:
    expected_token: str | None = None


def reserve_notice(path, status, *, now: float | None = None):
    """Offer ordinary mail once and give an unconfirmed expected reply one retry.

    An explicit clock value is in Unix epoch seconds.
    """
    if not status.ids:
        return None
    from courier import ensure_private_dir

    path = Path(path)
    ensure_private_dir(path.parent)
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(descriptor)
    with closing(sqlite3.connect(path, timeout=ATTENTION_IO_BUDGET)) as conn, conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS offered (
            recipient TEXT NOT NULL, letter TEXT NOT NULL, PRIMARY KEY (recipient, letter)
        )""")
        new_mail = conn.executemany("INSERT OR IGNORE INTO offered VALUES (?, ?)",
                                   ((status.recipient, ident)
                                    for ident in (status.offer_ids or status.ids))).rowcount
        expected_token = None
        if status.expected_reply_ids:
            expected_token = reserve_expected(conn, status, time.time() if now is None else now)
        return Notice(expected_token) if new_mail or expected_token else None


def reserve_expected(conn, status, now):
    conn.execute("""CREATE TABLE IF NOT EXISTS expected_offers (
        recipient TEXT NOT NULL, letter TEXT NOT NULL, first_token TEXT NOT NULL,
        first_at REAL NOT NULL, retry_token TEXT, confirmed INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (recipient, letter)
    )""")
    token = uuid4().hex
    changed = False
    offers = dict(zip(status.ids, status.offer_ids or status.ids))
    for letter_id in status.expected_reply_ids:
        ident = offers[letter_id]
        inserted = conn.execute("""INSERT OR IGNORE INTO expected_offers
            (recipient, letter, first_token, first_at) VALUES (?, ?, ?, ?)""",
                                (status.recipient, ident, token, now)).rowcount
        if inserted:
            changed = True
            continue
        retried = conn.execute("""UPDATE expected_offers SET retry_token = ?
            WHERE recipient = ? AND letter = ? AND confirmed = 0 AND retry_token IS NULL
              AND first_at <= ?""",
                               (token, status.recipient, ident, now - EXPECTED_RETRY_SECONDS)).rowcount
        changed = changed or bool(retried)
    return token if changed else None


def confirm_notice(path, recipient, token):
    """Record recipient confirmation of a visible offer without touching the mailbox."""
    check_recipient(recipient)
    if not isinstance(token, str) or not OFFER_TOKEN.fullmatch(token):
        raise ValueError("Invalid attention offer token")
    if not Path(path).is_file():
        return False
    with closing(sqlite3.connect(path, timeout=ATTENTION_IO_BUDGET)) as conn, conn:
        if not conn.execute("""SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'expected_offers'""").fetchone():
            return False
        return bool(conn.execute("""UPDATE expected_offers SET confirmed = 1
            WHERE recipient = ? AND (first_token = ? OR retry_token = ?)""",
                                 (recipient, token, token)).rowcount)


def matches_event(payload, recipient):
    return (isinstance(payload, dict) and payload.get("hook_event_name") == "PostToolUse"
            and payload.get("session_id") == recipient.split(":", 1)[1])


def hook_notice(payload, recipient, load_status, state_path, *, now: float | None = None):
    """Offer mailbox metadata for a matching event without consuming or acknowledging letters."""
    address = check_recipient(recipient)
    if not matches_event(payload, address):
        return {}
    status = load_status()
    if status.recipient != address:
        raise ValueError("Attention snapshot belongs to another recipient")
    offer = reserve_notice(state_path, status, now=now)
    if offer is None:
        return {}
    age = ("oldest age unavailable" if status.oldest_age_seconds is None else
           f"oldest {status.oldest_age_seconds}s")
    expected = ""
    if offer.expected_token:
        expected = (
            "An expected reply is available. If this notice was visible, confirm it with "
            f"the configured attention command and --shown {offer.expected_token}. "
        )
    return {"hookSpecificOutput": {
        "hookEventName": "PostToolUse",
        "additionalContext": (
            f"Coura · {status.count} unread · {age} · {status.generation}. {expected}"
            "Open the configured inbox now if the current step is interruptible. "
            "Otherwise leave it unread until your next safe checkpoint."
        ),
    }}


def _configured_view(config, recipient):
    from courier import MAX_RECORD, command_prefix, run_command

    definition = json.loads(Path(config).read_text(encoding="utf-8-sig"))
    if not isinstance(definition, dict) or set(definition) - {"argv", "timeout"}:
        raise ValueError("Invalid attention reader configuration")
    argv = definition.get("argv")
    timeout = definition.get("timeout", 1.0)
    if (not isinstance(argv, list) or not argv
            or any(not isinstance(word, str) or not word or "\x00" in word for word in argv)):
        raise ValueError("Attention reader requires explicit executable arguments")
    if type(timeout) not in (int, float) or not 0 < timeout <= 5:
        raise ValueError("Attention reader timeout must be within 5 seconds")
    request = json.dumps({"schema": VIEW_SCHEMA, "recipient": recipient}).encode("utf-8")
    code, stdout, _ = run_command(command_prefix(argv), timeout, request)
    if code or len(stdout) > MAX_RECORD:
        raise ValueError("Configured reader did not return a bounded mailbox view")
    return json.loads(stdout.decode("utf-8"))


def run_cli(courier, target, args, stdin, out, err):
    from courier import Refused

    recipient = check_recipient(f"{target.client}:{target.identity}")
    state_path = courier.state / "attention" / "offered.sqlite3"
    if args.shown is not None:
        try:
            confirmed = confirm_notice(state_path, recipient, args.shown)
        except sqlite3.Error as error:
            raise Refused("Attention offer ledger is unavailable") from error
        if not confirmed:
            raise Refused("No such attention offer for this recipient")
        print(json.dumps({"notice": "confirmed"}), file=out, flush=True)
        return 0

    def local_status(rows):
        return read_status(recipient, {"schema": VIEW_SCHEMA, "recipient": recipient,
                                       "letters": rows})

    def load():
        if args.reader:
            return read_status(recipient, _configured_view(args.reader, recipient))
        if courier.inbox.owns(target):
            rows = courier.inbox.attention_rows(
                target, budget=ATTENTION_IO_BUDGET if args.window else None)
            return local_status(rows)
        raise ValueError("A Codex recipient needs its existing mailbox reader")

    if args.window:
        from coura_attention_window import show_window
        return show_window(load, err=err)
    if args.hook:
        try:
            raw = stdin.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("Oversized attention hook input")
            payload = json.loads(raw)
            if not args.reader and courier.inbox.owns(target) and matches_event(payload, recipient):
                with courier.inbox.attention_snapshot(target, budget=ATTENTION_IO_BUDGET) as rows:
                    notice = hook_notice(payload, recipient, lambda: local_status(rows), state_path)
                    print(json.dumps(notice, ensure_ascii=True), file=out, flush=True)
                return 0
            notice = hook_notice(payload, recipient, load, state_path)
        except (ValueError, OSError, RuntimeError, sqlite3.Error, Refused):
            print("Coura attention unavailable on this event", file=err, flush=True)
            notice = {}
        print(json.dumps(notice, ensure_ascii=True), file=out, flush=True)
        return 0
    status = load()
    print(json.dumps({"recipient": status.recipient, "count": status.count,
                      "oldest_age_seconds": status.oldest_age_seconds}), file=out, flush=True)
    return 0
