"""whatsmac: read your WhatsApp Desktop chats from the terminal. Read-only; never sends anything."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import List, Optional

from . import __version__
from . import db as wm
from .reply import find_target, open_reply, plan_reply
from .state import default_state_path, load_state, save_state

STALE_HOURS = 12
UNITS = {"m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}


# ------------------------------------------------------------------ formatting

def parse_since(value: str) -> float:
    """30m, 6h, 2d, 1w, or a local date/time: 2026-01-31, 2026-01-31T09:00."""
    raw = value.strip()
    match = re.fullmatch(r"(\d+)\s*([mhdw])", raw.lower())
    if match:
        return time.time() - int(match.group(1)) * UNITS[match.group(2)]
    try:
        when = dt.datetime.fromisoformat(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid time {value!r}: use 30m, 6h, 2d, 1w, 2026-01-31 or "
                                         "2026-01-31T09:00") from None
    if when.tzinfo is None:
        when = when.astimezone()  # naive = local time
    return when.timestamp()


def short_time(ts: Optional[float]) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"


def ago(ts: float) -> str:
    seconds = max(0, time.time() - ts)
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 2 * 86400:
        return f"{seconds / 3600:.0f} h ago"
    return f"{seconds / 86400:.0f} days ago"


def tilde(path: Path) -> str:
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home):] if text.startswith(home + os.sep) else text


def body(msg: wm.Message) -> str:
    if msg.kind == "text":
        return msg.text
    return f"[{msg.kind}] {msg.text}".rstrip()


def emit_json(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False))


def print_messages(messages: List[wm.Message], as_json: bool, with_chat: bool) -> None:
    for msg in messages:
        if as_json:
            emit_json(msg.to_dict())
            continue
        prefix = f"[{msg.chat_name}] " if with_chat else ""
        print(f"{prefix}{short_time(msg.ts)}  {msg.sender}: {body(msg)}")


# ------------------------------------------------------------------ commands

def cmd_doctor(args: argparse.Namespace) -> int:
    path = Path(args.db).expanduser() if args.db else wm.default_db_path()
    print(f"Database:  {tilde(path)}")
    print("           (read from a private temporary copy that is deleted afterwards)")
    with wm.snapshot(path) as snap:
        s = wm.stats(snap)
    columns = sum(len(cols) for cols in wm.REQUIRED.values())
    print(f"Schema:    OK ({len(wm.REQUIRED)} tables and {columns} columns checked)")
    print(f"Chats:     {s['individual']} one-to-one, {s['groups']} groups, {s['archived']} archived or hidden")
    newest = s["newest_message"]
    print(f"Newest:    {ago(newest)} ({short_time(newest)})" if newest else "Newest:    no messages yet")
    print(f"Contacts:  {s['contacts']} names from WhatsApp's address book" if s["contacts"]
          else "Contacts:  address book not found; group members show by push name or number")
    if newest and time.time() - newest > STALE_HOURS * 3600:
        print(f"Warning:   the newest message is over {STALE_HOURS} h old. Open WhatsApp Desktop so it syncs.")
    return 0


def cmd_chats(args: argparse.Namespace) -> int:
    with wm.snapshot(args.db) as snap:
        chats = wm.list_chats(snap, include_archived=args.all)
    if args.search:
        needle = wm.fold(args.search)
        chats = [c for c in chats if needle in wm.fold(c.name) or args.search.strip() in c.jid]
    if args.limit:
        chats = chats[:args.limit]
    for chat in chats:
        if args.json:
            emit_json(chat.to_dict())
        else:
            kind = "group" if chat.is_group else "chat"
            unread = str(chat.unread) if chat.unread else ""
            flag = "  (archived)" if chat.archived else ""
            print(f"{short_time(chat.last_message):16}  {unread:>3}  {kind:5}  {chat.name}  <{chat.jid}>{flag}")
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    with wm.snapshot(args.db) as snap:
        chat = wm.find_chat(snap, args.chat)
        messages = wm.read_messages(snap, chat, since=args.since, limit=args.limit or None)
    print_messages(messages, args.json, with_chat=False)
    return 0


def cmd_new(args: argparse.Namespace) -> int:
    state_path = Path(args.state).expanduser() if args.state else default_state_path()
    state = load_state(state_path)
    with wm.snapshot(args.db) as snap:
        if args.chat:
            chats = [wm.find_chat(snap, query) for query in args.chat]
        else:
            chats = wm.list_chats(snap, include_archived=False)
        messages, new_state = wm.read_new(snap, chats, state, first_hours=args.first_hours)
    print_messages(messages, args.json, with_chat=True)
    sys.stdout.flush()
    if not args.peek:
        save_state(state_path, new_state)
    return 0


def cmd_reply(args: argparse.Namespace) -> int:
    text = (sys.stdin.read() if args.text == "-" else args.text or "").strip()
    with wm.snapshot(args.db) as snap:
        plan = plan_reply(snap, find_target(snap, args.chat), text)
    name = plan.chat.name
    if args.dry_run:
        if plan.url:
            print(plan.url)
        else:
            print(f'"{name}": {plan.reason}. whatsmac would ' +
                  ("copy your text and open WhatsApp." if text else "just open WhatsApp."))
        return 0
    open_reply(plan)
    if plan.url and text:
        print(f'Opened "{name}" in WhatsApp with your reply typed in. Review it and press Enter to send.')
    elif plan.url:
        print(f'Opened "{name}" in WhatsApp.')
    elif text:
        print(f'Copied your reply and opened WhatsApp ({plan.reason}). Open "{name}", paste with Cmd+V '
              "and press Enter to send.")
    else:
        print(f'Opened WhatsApp ({plan.reason}). Open "{name}" from the chat list.')
    return 0


# ------------------------------------------------------------------ parser

def build_parser() -> argparse.ArgumentParser:
    db_help = f"WhatsApp database to read (default: ${wm.ENV_DB} or {wm.CONTAINER / wm.DB_NAME})"
    parser = argparse.ArgumentParser(
        prog="whatsmac",
        description="Read your WhatsApp Desktop chats on macOS from its local database. Read-only: it never "
                    "opens WhatsApp's file (it reads a temporary copy) and never sends anything; `reply` "
                    "only opens a chat with your text typed in.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--db", default=None, help=db_help)
    sub = parser.add_subparsers(title="commands", metavar="COMMAND")

    def command(name: str, help_text: str, func) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text, description=help_text)
        p.add_argument("--db", default=argparse.SUPPRESS, help=db_help)
        p.set_defaults(func=func)
        return p

    command("doctor", "check that the database can be read and the schema is the expected one", cmd_doctor)

    p = command("chats", "list chats, most recent first", cmd_chats)
    p.add_argument("--search", metavar="TEXT", help="only chats whose name or jid contains TEXT")
    p.add_argument("--all", action="store_true", help="include archived and hidden chats")
    p.add_argument("--limit", type=int, default=30, help="how many to show (default 30, 0 = all)")
    p.add_argument("--json", action="store_true", help="one JSON object per line")

    p = command("read", "print the messages of one chat", cmd_read)
    p.add_argument("chat", help="chat name (or part of it), phone number or jid")
    p.add_argument("--since", type=parse_since, metavar="WHEN", help="30m, 6h, 2d, 1w, 2026-01-31 or 2026-01-31T09:00")
    p.add_argument("--limit", type=int, default=50, help="newest N messages (default 50, 0 = no limit)")
    p.add_argument("--json", action="store_true", help="one JSON object per line")

    p = command("new", "print messages that arrived since the last run (for bots and cron jobs)", cmd_new)
    p.add_argument("--chat", action="append", metavar="CHAT",
                   help="only this chat (repeatable). Default: every chat that isn't archived")
    p.add_argument("--state", metavar="FILE", help=f"where to remember what was read (default {tilde(default_state_path())})")
    p.add_argument("--first-hours", type=float, default=24, metavar="N",
                   help="for chats never read before, look back N hours (default 24)")
    p.add_argument("--peek", action="store_true", help="print without updating the state")
    p.add_argument("--json", action="store_true", help="one JSON object per line")

    p = command("reply", "open a chat in WhatsApp with your reply typed in; you review it and press Enter "
                         "(nothing is sent for you)", cmd_reply)
    p.add_argument("chat", help="chat name (or part of it), jid, or any phone number with country code")
    p.add_argument("text", nargs="?", default="", help='the reply ("-" reads it from stdin); omit it to just open the chat')
    p.add_argument("--dry-run", action="store_true", help="print the link (or what would happen) instead of opening WhatsApp")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        parser.print_help()
        return 0
    try:
        return args.func(args)
    except wm.WhatsMacError as e:
        print(f"whatsmac: {e}", file=sys.stderr)
        return e.exit_code
    except BrokenPipeError:  # e.g. `whatsmac read X | head`
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        return 0
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
