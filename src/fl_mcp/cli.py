"""Local command line entry point."""

import argparse
import asyncio
import json
import logging
import math
import sys
import time
from pathlib import Path

from .fl_bridge.device_fl_mcp import PROTOCOL
from .installer import install_bridge, piano_script_path
from .mailbox import MailboxBridge, absolute_path, default_mailbox


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="patternpilot")
    sub = parser.add_subparsers(dest="command", required=True)
    install = sub.add_parser("install-bridge", help="Install the controller in FL's user data folder")
    install.add_argument("--fl-user-data", required=True, type=Path)
    install.add_argument("--replace", action="store_true", help="Replace our installed script")
    serve = sub.add_parser("serve", help="Serve MCP over stdio (read-only unless opted in)")
    chat = sub.add_parser("chat", help="Open the small desktop chat window")
    doctor = sub.add_parser("doctor", help="Check setup and try a live read with no writes")
    doctor.add_argument("--samples", type=int, default=1, help="Take 1–100 live reads to measure latency")
    for command in (install, serve, doctor, chat):
        command.add_argument("--mailbox", type=Path, default=default_mailbox(),
                             help="Dedicated mailbox directory on a local disk")
    for command in (install, serve, chat):
        command.add_argument("--allow-writes", action="store_true")
    for command in (serve, doctor, chat):
        command.add_argument("--timeout", type=float, default=2.0, help="Bridge timeout in seconds")
    return parser


async def _doctor(bridge: MailboxBridge, samples: int) -> int:
    from .tools import status_for

    durations = []
    for _ in range(samples):
        start = time.perf_counter()
        status = await status_for(bridge)
        if not status.bridge_ready:
            break
        durations.append(round((time.perf_counter() - start) * 1000, 1))
    diagnostics = {
        "mailbox": str(bridge.path),
        "expected_protocol": PROTOCOL,
        **status.model_dump(),
    }
    if durations:
        diagnostics["successful_samples"] = len(durations)
        diagnostics["p95_ms"] = sorted(durations)[math.ceil(0.95 * len(durations)) - 1]
    print(json.dumps(diagnostics, indent=2))
    return 0 if status.bridge_ready else 1


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    mailbox = absolute_path(args.mailbox)
    if args.command == "install-bridge":
        try:
            user_data = absolute_path(args.fl_user_data)
            target = install_bridge(
                user_data, mailbox,
                allow_writes=args.allow_writes, replace=args.replace,
            )
        except (OSError, ValueError) as exc:
            print(f"patternpilot: {exc}", file=sys.stderr)
            return 1
        print(f"Installed: {target}\nInstalled: {piano_script_path(user_data)}\nMailbox: {mailbox}")
        print("Enable FL MCP (user) on a dedicated input in FL Studio MIDI settings.")
        return 0

    if args.command == "doctor" and not 1 <= args.samples <= 100:
        parser.error("--samples must be from 1 to 100")
    try:
        bridge = MailboxBridge(
            mailbox, timeout=args.timeout, allow_writes=getattr(args, "allow_writes", False),
        )
    except ValueError as exc:
        parser.error(str(exc))
    try:
        if args.command == "doctor":
            return asyncio.run(_doctor(bridge, args.samples))
        from .tools import create_server

        server = create_server(bridge, mailbox=mailbox, allow_writes=args.allow_writes)
        if args.command == "chat":
            from .chat import open_chat

            return open_chat(server, allow_writes=args.allow_writes)
        server.run(transport="stdio")
        return 0
    finally:
        bridge.close()


if __name__ == "__main__":
    raise SystemExit(main())
