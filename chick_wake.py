"""Opt-in Windows listener for Coura's direct Codex queue route.

Only the shell handles a thread URI. Queue and transcript access is read-only.
"""
import ctypes
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import time
import tempfile
from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import closing, contextmanager
from hashlib import sha256
from threading import Thread
from datetime import datetime, timezone

from courier import Courier, ID, Refused, try_file_lock, unique_object
from chick_delivery import JournalBusy, deliveries, recheck
from chick_startup import _delete_verified, handler_status


IDLE_MS = 60_000
GRACE = 12
COOLDOWN = 60
LOG_LIMIT = 1024 * 1024
RETRY_INTERVAL = 30
RETRY_WINDOW = 600
TEMPORARY = {"queue_changed", "active_or_interrupted", "rollout_changed", "compressed_changed",
             "turn_unknown", "incomplete_tail", "compressed_unknown", "empty_rollout",
             "handler_missing", "handler_unknown", "rollout_missing"}
UNKNOWN = (ValueError, KeyError, TypeError, OSError, AttributeError, sqlite3.Error,
           IndexError, OverflowError, RecursionError, Refused)


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def epoch(text):
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.utcoffset() is None:
        raise ValueError("timezone missing")
    return dt.timestamp()


def read_db(path, sql, args):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        return db.execute(sql, args).fetchall()


class Hold(Exception):
    pass


def need(value, reason):
    if not value:
        raise Hold(reason)


def home():
    return Path.home() / ".codex"


def pending():
    return set(read_db(home() / "queue_1.sqlite", "SELECT id, thread_id FROM queued_items", ()))


def placements(courier):
    if fingerprint(courier.state / "journal.jsonl") is None:
        return []
    return deliveries(courier, pending())


def exact_item(event, diagnostics=None):
    thread, item = event.thread, event.item
    rows = read_db(home() / "queue_1.sqlite", "SELECT id, created_at_ms, updated_at_ms, payload_json "
                   "FROM queued_items WHERE thread_id=?", (thread,))
    need(len(rows) == 1 and rows[0][0] == item, "queue_changed")
    _, created, updated, raw = rows[0]
    need(type(created) is int and type(updated) is int and created == updated, "revision_changed")
    delta = created - round(event.placed * 1000)
    if diagnostics is not None:
        diagnostics["queue_journal_delta_ms"] = delta
    need(abs(delta) <= 120000, "clock_skew")
    payload = json.loads(raw, object_pairs_hook=unique_object)
    need(set(payload) == {"UserInput"}, "input_changed")
    message = payload["UserInput"]
    need(set(message) == {"client_id", "content"} and ID.fullmatch(message["client_id"]), "client_unknown")
    content = message["content"]
    need(len(content) == 1 and set(content[0]) <= {"text", "type", "text_elements"}
         and content[0]["type"] == "text" and content[0].get("text_elements", []) == [], "input_changed")
    text = content[0]["text"]
    need(sha256(text.encode("utf-8")).hexdigest() == event.text_sha256, "text_changed")
    return message["client_id"], created


def rollout(thread):
    rows = read_db(home() / "state_5.sqlite",
                   "SELECT rollout_path FROM threads WHERE id=? AND archived=0 AND archived_at IS NULL "
                   "AND source='vscode' AND originator='Codex Desktop' AND agent_path IS NULL "
                   "AND attached_thread_parent_id IS NULL", (thread,))
    need(len(rows) == 1, "not_desktop")
    path = Path(rows[0][0])
    sessions = home() / "sessions"
    name = rf"rollout-.+-{thread}(?:_{ID.pattern})?\.jsonl(?:\.zst)?"
    need(re.fullmatch(name, path.name) and path.is_absolute() and len(path.parents) >= 4
         and path.parents[3].samefile(sessions), "rollout_mismatch")
    # Resolve extended Win32 paths through the current profile only.
    path = sessions.joinpath(*path.parts[-4:])
    if path.suffix != ".zst" and fingerprint(path) is None:
        path = path.with_suffix(".jsonl.zst")
    need(path.is_file() and path.resolve().is_relative_to(sessions.resolve()), "rollout_missing")
    return path


def tail(path):
    if path.suffix == ".zst":
        # Decode to EOF so a truncated archive cannot hide a new turn.
        js = """
        const fs = require('node:fs'), z = require('node:zlib');
        let chunks = [], size = 0, cap = 8 * 1024 * 1024;
        require('node:stream/promises').pipeline(fs.createReadStream(process.argv[1]),
          z.createZstdDecompress(), async function (src) {
            for await (const chunk of src) {
              size += chunk.length; chunks.push(chunk);
              while (size - chunks[0].length >= cap) size -= chunks.shift().length;
            }
          }).then(() => process.stdout.write(Buffer.concat(chunks))).catch(() => process.exit(1));
        """
        node = Path(os.environ["ProgramFiles"]) / "nodejs/node.exe"
        try:
            data = subprocess.run([str(node), "-e", js, str(path)], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
                                  timeout=25, creationflags=subprocess.CREATE_NO_WINDOW,
                                  env={k: v for k, v in os.environ.items() if not k.upper().startswith("NODE_")}).stdout
        except subprocess.SubprocessError as err:
            raise Hold("compressed_unknown") from err
        need(data.endswith(b"\n") and not path.with_suffix("").exists(), "compressed_changed")
        # The first line of the bounded suffix may be incomplete.
        lines = data.split(b"\n")
        yield from reversed(lines[1:] if len(data) >= 8 << 20 else lines)
        return
    with path.open("rb") as stream:
        pos = stream.seek(0, os.SEEK_END)
        need(pos > 0, "empty_rollout")
        stream.seek(-1, os.SEEK_END)
        need(stream.read(1) == b"\n", "incomplete_tail")
        floor, rest = max(0, pos - (8 << 20)), b""
        while pos > floor:
            step = min(65536, pos - floor)
            pos -= step
            stream.seek(pos)
            lines = (stream.read(step) + rest).split(b"\n")
            rest = lines[0]
            yield from reversed(lines[1:])
        if not floor:
            yield rest


def finished(path, placed):
    for raw in tail(path):
        if not raw:
            continue
        row = json.loads(raw)
        if row["type"] != "event_msg":
            continue
        kind = row["payload"]["type"]
        need(kind not in ("task_started", "turn_aborted", "turn_started", "turn_interrupted"),
             "active_or_interrupted")
        if kind == "task_complete":
            need(epoch(row["timestamp"]) <= placed, "newer_turn")
            return
    raise Hold("turn_unknown")


def inspect(event, diagnostics=None):
    need(ID.fullmatch(event.thread) and ID.fullmatch(event.item), "bad_id")
    client, created = exact_item(event, diagnostics)
    path = rollout(event.thread)
    sig = fingerprint(path)
    finished(path, created / 1000)
    need(sig and fingerprint(path) == sig, "rollout_changed")
    return client, created, path, sig


def idle_ms():
    from ctypes import wintypes as w

    class LastInput(ctypes.Structure):
        _fields_ = [("size", w.UINT), ("tick", w.DWORD)]

    data = LastInput(ctypes.sizeof(LastInput), 0)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(data)):
        raise ctypes.WinError()
    delta = (ctypes.windll.kernel32.GetTickCount() - data.tick) & 0xFFFFFFFF
    return delta if delta < 0x80000000 else 0


def record(root, status, event=None, **extra):
    row = {"time": utc(), "status": status, **extra}
    if event:
        row.update(thread=event.thread, item=event.item, attempt=event.letter)
    log = root / "events.jsonl"
    data = (json.dumps(row) + "\n").encode("utf-8")
    try:
        try:
            if log.stat().st_size + len(data) > LOG_LIMIT:
                log.replace(root / "events.jsonl.1")
        except FileNotFoundError:
            pass
        with log.open("ab") as f:
            f.write(data)
    except OSError:
        # Diagnostics must not interrupt another delivery or change a claim.
        if sys.stderr is not None:
            print("Chick could not write the wake log", file=sys.stderr)


def last_scan_issue(root):
    for name in ("events.jsonl", "events.jsonl.1"):
        try:
            with (root / name).open("rb") as f:
                offset = max(0, f.seek(0, os.SEEK_END) - LOG_LIMIT)
                f.seek(offset)
                if offset:
                    f.readline(LOG_LIMIT)
                lines = f.read(LOG_LIMIT).splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(row, dict) and row.get("status") in ("scan_deferred", "scan_failed"):
                return {k: row[k] for k in ("time", "status", "error") if isinstance(row.get(k), str)}
    return None


def available(root):
    need(fingerprint(root / "STOP") is None, "stopped")


def shell_open(uri):
    """Bound the shell wait. The original claim survives any uncertain handoff."""
    done = Future()

    def request():
        try:
            done.set_result(os.startfile(uri))
        except Exception as error:
            done.set_exception(error)

    Thread(target=request, daemon=True).start()
    try:
        done.result(timeout=15)
    except FutureTimeout as error:
        raise Hold("open_unknown") from error


def publish_claim(claim, client, event):
    """Expose the no-retry marker only after a complete, flushed write."""
    if fingerprint(claim) is not None:
        raise Hold("already_attempted")
    temp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=claim.parent,
                                       suffix=".tmp", delete=False)
    try:
        with temp as f:
            json.dump(dict(time=utc(), client=client, thread=event.thread, owner=secrets.token_hex(16)), f)
            f.flush()
            os.fsync(f.fileno())
        expected = Path(temp.name).read_bytes()
        try:
            os.link(temp.name, claim)
            return expected
        except FileExistsError:
            raise Hold("already_attempted") from None
    finally:
        try:
            Path(temp.name).unlink(missing_ok=True)
        except OSError:
            record(claim.parent, "temporary_cleanup_failed", event)


def release_claim(claim, expected, event):
    """Only before handoff. On Windows compare and delete under one exclusive handle."""
    try:
        if os.name == "nt":
            _delete_verified(claim, expected)
        elif claim.read_bytes() == expected:  # Portable offline fixtures only.
            claim.unlink()
        else:
            raise ValueError("The claim changed")
    except (OSError, ValueError):
        record(claim.parent, "claim_cleanup_failed", event)


def activate(courier, root, event, *, idle=idle_ms, launch=None, profile=None, senders=None):
    """Persist one claim. A lost shell reply cannot authorize a second call."""
    available(root)
    need(senders is None or event.sender in senders, "sender_filtered")
    details = {}
    try:
        client, created, path, sig = inspect(event, details)
    finally:
        if abs(details.get("queue_journal_delta_ms", 0)) >= 90000:
            record(root, "clock_delta", event, **details)
    need(idle() >= IDLE_MS, "user_busy")
    handler = handler_status()
    need(handler == "registered", handler)
    with recheck(courier, event):
        claim = root / (event.item + ".once")
        expected = publish_claim(claim, client, event)
        try:
            need(rollout(event.thread) == path and fingerprint(path) == sig, "rollout_changed")
            if path.suffix == ".zst":
                need(fingerprint(path.with_suffix("")) is None, "compressed_changed")
            need(exact_item(event) == (client, created), "client_changed")
        except Exception:
            release_claim(claim, expected, event)
            raise
    # Shell handlers must never hold up deliveries to other recipients.
    try:
        if profile:
            profile()
        need(claim.read_bytes() == expected, "claim_changed")
        available(root)
        need(idle() >= IDLE_MS, "user_busy")
    except Exception:
        release_claim(claim, expected, event)
        raise
    try:
        (launch or shell_open)("codex://threads/" + event.thread)
    except OSError as err:
        raise Hold("open_failed") from err
    record(root, "open_requested", event, client=client)
    return client


def evidence(event, client):
    """Report only a matching native message and a fresh queue observation."""
    path = rollout(event.thread)
    for raw in tail(path):
        if client.encode("ascii") not in raw or b'"item_completed"' not in raw:
            continue
        row = json.loads(raw)
        payload = row.get("payload", {})
        message = payload.get("item", {})
        if (row["type"] == "event_msg" and payload.get("thread_id") == event.thread
                and payload.get("type") == "item_completed" and message.get("type") == "UserMessage"
                and message.get("client_id") == client):
            return dict(message_seen=True, pending=(event.item, event.thread) in pending())
    return dict(message_seen=False, pending=(event.item, event.thread) in pending())


@contextmanager
def changes(paths):
    """Arm before first scan and re-arm before reading. No timeout when idle."""
    from ctypes import wintypes as w
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    first = k.FindFirstChangeNotificationW
    first.argtypes = w.LPCWSTR, w.BOOL, w.DWORD
    first.restype = w.HANDLE
    wait = k.WaitForMultipleObjects
    wait.argtypes = w.DWORD, ctypes.POINTER(w.HANDLE), w.BOOL, w.DWORD
    wait.restype = w.DWORD
    again = k.FindNextChangeNotification
    close = k.FindCloseChangeNotification
    again.argtypes = close.argtypes = [w.HANDLE]
    handles = []
    try:
        for path in paths:
            h = first(str(path), False, 0x01 | 0x08 | 0x10)  # name, size, last write
            if h == w.HANDLE(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            handles.append(h)
        array = (w.HANDLE * len(handles))(*handles)

        def until(delay=None):
            ms = 0xFFFFFFFF if delay is None else max(1, min(0xFFFFFFFE, int(delay * 1000)))
            ix = wait(len(handles), array, False, ms)
            if ix == 258:
                return None
            if ix >= len(handles) or not again(handles[ix]):
                raise ctypes.WinError(ctypes.get_last_error())
            return ix

        yield until
    finally:
        for h in handles:
            close(h)


def fingerprint(path):
    try:
        s = path.stat()
        return s.st_ino, s.st_size, s.st_mtime_ns
    except FileNotFoundError:
        return None


class Listener:
    def __init__(self, courier, root, idle=idle_ms, launch=None, profile=None, senders=None):
        self.senders = senders
        self.deadlines = {}
        self.profile = profile
        self.courier, self.root, self.idle, self.launch = courier, root, idle, launch
        self.todo, self.observe = {}, {}
        self.changed = object()
        self.rescan = None
        self.next_open = 0

    def scan(self, now):
        try:
            sig = fingerprint(self.courier.state / "journal.jsonl")
            if self.changed == sig and (self.rescan is None or now < self.rescan):
                return
            self.changed = sig
            events = placements(self.courier)
        except JournalBusy as error:
            # A write notification may arrive just before the sender unlocks.
            # The unlock itself does not change the journal's fingerprint.
            if self.rescan is None:
                record(self.root, "scan_deferred", error=type(error).__name__)
            self.rescan = now + 1
            return
        except UNKNOWN as error:
            record(self.root, "scan_failed", error=type(error).__name__)
            self.rescan = now + 60
            return
        self.rescan = None
        keep = set()
        for event in events:
            key = event.item
            if fingerprint(self.root / (key + ".once")) is not None:
                continue
            if self.senders is not None and event.sender not in self.senders:
                continue
            keep.add(key)
            if key not in self.todo or self.todo[key][0] != event:
                self.deadlines.pop(key, None)
                self.todo[key] = (event, now + GRACE)
                record(self.root, "observed", event)
        self.todo = {k: v for k, v in self.todo.items() if k in keep}
        self.deadlines = {k: v for k, v in self.deadlines.items() if k in keep}

    def defer(self, event, now, reason, interval=RETRY_INTERVAL):
        key = event.item
        deadline = self.deadlines.setdefault(key, now + RETRY_WINDOW)
        try:
            if now >= deadline or fingerprint(self.root / (key + ".once")) is not None:
                return False
        except OSError:
            return False
        self.todo[key] = event, min(now + interval, deadline)
        record(self.root, "deferred", event, reason=reason)
        return True

    def tick(self):
        now = time.monotonic()
        self.scan(now)
        for key, (event, client, start, due) in list(self.observe.items()):
            if now < due:
                continue
            try:
                result = evidence(event, client)
            except (Hold,) + UNKNOWN as error:
                result = dict(error=type(error).__name__)
            age = now - start
            record(self.root, "readback", event, **result)
            if (result.get("message_seen") and result.get("pending") is False) or age >= 600:
                del self.observe[key]
            else:
                self.observe[key] = event, client, start, now + (45 if age < 60 else 150)
        for key, (event, due) in list(self.todo.items()):
            if now < max(due, self.next_open):
                continue
            if key in self.deadlines and now >= self.deadlines[key]:
                del self.deadlines[key], self.todo[key]
                record(self.root, "retry_expired", event)
                continue
            try:
                remaining = IDLE_MS - self.idle()
                if remaining > 0:
                    self.todo[key] = event, now + max(1, remaining / 1000)
                    continue
                client = activate(self.courier, self.root, event, idle=self.idle,
                                  launch=self.launch, profile=self.profile, senders=self.senders)
                self.next_open = time.monotonic() + COOLDOWN
                self.observe[key] = event, client, now, now + 20
            except JournalBusy:
                if self.defer(event, now, "journal_busy", interval=5):
                    continue
                record(self.root, "held", event, reason="journal_busy")
            except Hold as why:
                if str(why) == "user_busy":
                    self.todo[key] = event, now + 2
                    continue
                if str(why) in TEMPORARY and self.defer(event, now, str(why)):
                    continue
                if str(why) in ("open_failed", "open_unknown"):
                    self.next_open = time.monotonic() + COOLDOWN
                record(self.root, "held", event, reason=str(why))
            except UNKNOWN as err:
                if isinstance(err, (sqlite3.OperationalError, OSError)) and self.defer(event, now, type(err).__name__):
                    continue
                record(self.root, "unknown", event, error=type(err).__name__)
            self.deadlines.pop(key, None)
            del self.todo[key]
        timers = [max(due, self.next_open) for _, due in self.todo.values()]
        timers += [r[-1] for r in self.observe.values()]
        if self.rescan is not None:
            timers.append(self.rescan)
        return max(.05, min(timers) - time.monotonic()) if timers else None


def watch(courier, root, config, profile, *, senders=None):
    with try_file_lock(root / "instance") as acquired:
        if not acquired:
            raise ValueError("Wake listener is already running")
        with changes(list(dict.fromkeys([courier.state, root, config.parent]))) as wait:
            listener = Listener(courier, root, profile=profile, senders=senders)
            record(root, "listening", pid=os.getpid())
            while fingerprint(root / "STOP") is None:
                profile()
                delay = listener.tick()
                wait(delay)
            record(root, "stopped")


def check(courier, root, *, senders=None):
    rows = []
    handler = handler_status()
    scan = "ok"
    try:
        events = placements(courier)
    except JournalBusy:
        scan, events = "journal_busy", []
    except UNKNOWN:
        scan, events = "scan_failed", []
    for event in events:
        row = dict(thread=event.thread, item=event.item)
        try:
            available(root)
            need(senders is None or event.sender in senders, "sender_filtered")
            row["client"] = inspect(event, row)[0]
            claimed = fingerprint(root / (event.item + ".once")) is not None
            if claimed:
                row["status"] = "already_attempted"
            else:
                row["status"] = "eligible" if handler == "registered" else handler
        except Hold as error:
            row["status"] = str(error)
        except UNKNOWN as error:
            row["status"] = "unknown:" + type(error).__name__
        rows.append(row)
    return dict(idle_ms=idle_ms(), stopped=fingerprint(root / "STOP") is not None, items=rows,
                handler=handler, scan=scan, last_scan_issue=last_scan_issue(root))


def sender_filter(config):
    path = config.with_name(config.name + ".wake.json")
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        if path.is_symlink():
            raise ValueError("Broken wake settings link") from None
        return None
    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_object)
    if not isinstance(data, dict) or set(data) != {"wake_senders"}:
        raise ValueError("Expected only wake_senders in the wake settings")
    names = data["wake_senders"]
    if (not isinstance(names, list) or not names
            or not all(isinstance(s, str) and s.strip() and len(s) <= 100 and "\x00" not in s for s in names)
            or len(set(names)) != len(names)):
        raise ValueError("Expected a nonempty list of unique wake sender names")
    return frozenset(names)


def run(config, action):
    if sys.platform != "win32":
        raise ValueError("Desktop wake requires Windows")
    if action == "uninstall":
        from chick_startup import uninstall
        return uninstall(config)
    original = sha256(config.read_bytes()).digest()

    senders = None if action == "stop" else sender_filter(config)

    def profile():
        if (sha256(config.read_bytes()).digest() != original
                or (action != "stop" and sender_filter(config) != senders)):
            raise ValueError("Wake profile changed. Restart the listener")

    courier = Courier.from_config(config)
    profile()
    root = courier.state / "chick-wake"
    stop = root / "STOP"
    if action == "stop":
        root.mkdir(parents=True, exist_ok=True)
        stop.touch()
        return dict(status="stop_requested")
    if courier.codex_mailbox or not courier.queue:
        raise ValueError("Wake requires the direct Codex queue route")
    if "CODEX_HOME" in os.environ and Path(os.environ["CODEX_HOME"]).resolve() != home().resolve():
        raise ValueError("Wake requires the default Codex Desktop profile")
    if action == "check":
        return check(courier, root, senders=senders)
    if action == "install":
        from chick_startup import install
        return install(config)
    if action == "resume":
        stop.unlink(missing_ok=True)
        return dict(status="enabled")
    if action != "watch":
        raise ValueError("Unknown wake action")
    root.mkdir(parents=True, exist_ok=True)
    if fingerprint(stop) is not None:
        raise ValueError("Wake is stopped. Run wake resume before starting")
    try:
        watch(courier, root, config, profile, senders=senders)
    except Exception as error:
        record(root, "watch_failed", error=type(error).__name__)
        raise
    return dict(status="stopped")
