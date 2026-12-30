"""Show unread mail and offer notices for a configured Coura mailbox."""

import argparse
import json
from pathlib import Path
import sys

from coura_attention import run_cli
from courier import Courier, Inbox, Refused, failure_detail


def main(argv=None, *, owner=None):
    parser = argparse.ArgumentParser(prog="chick", description=__doc__)
    parser.add_argument("--config", required=True, help="Coura profile JSON")
    commands = parser.add_subparsers(dest="command", required=True)
    attention = commands.add_parser("attention", help="Show unread mail or offer a notice")
    attention.add_argument("recipient")
    attention.add_argument("--reader", help="JSON configuration for the existing mailbox reader")
    surface = attention.add_mutually_exclusive_group()
    surface.add_argument("--hook", action="store_true", help="Read one PostToolUse event from stdin")
    surface.add_argument("--window", action="store_true", help="Show live unread count and age in a local window")
    surface.add_argument("--shown", metavar="TOKEN", help="Confirm an expected-reply notice was visible")
    ack = commands.add_parser("ack", help="Acknowledge exact Codex inbox IDs and check their native notice")
    ack.add_argument("recipient")
    ack.add_argument("--read", nargs="+", required=True, metavar="ID")
    wake = commands.add_parser("wake", help="Open a queued Codex conversation after a minute of Windows idle time")
    wake.add_argument("action", choices=("check", "watch", "stop", "resume", "install", "uninstall"))
    args = parser.parse_args(argv)

    try:
        if not callable(getattr(Inbox, "attention_snapshot", None)):
            raise Refused("Chick needs the Coura file-inbox attention API")
        if args.command == "wake":
            from chick_wake import run
            result = run(Path(args.config).absolute(), args.action)
            if sys.stdout is not None:
                print(json.dumps(result, ensure_ascii=True), flush=True)
            return 0
        courier = Courier.from_config(args.config)
        target = courier.resolve(args.recipient)
        if args.command == "ack":
            from chick_retire import acknowledge
            result = acknowledge(courier, target, args.read, owner=owner)
            print(json.dumps(result, ensure_ascii=True), flush=True)
            return 0 if all(row["status"] in {"removed", "no_linked_notice", "unread_remainder",
                                              "already_absent", "started"} for row in result["items"]) else 2
        return run_cli(courier, target, args, sys.stdin.buffer, sys.stdout, sys.stderr)
    except (Refused, OSError, ValueError, TypeError) as error:
        report = {"status": "REFUSED", "detail": failure_detail(error)}
        if sys.stderr is not None:
            print(json.dumps(report, ensure_ascii=True), file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
