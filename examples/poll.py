#!/usr/bin/env python3
"""A minimal polling bot. Every few minutes it reads what's new in the chats you name and hands each
message to handle(). Replace handle() with whatever you need: a notification, a webhook, a database,
an LLM...

    python3 examples/poll.py "Book Club" alice --every 300
    python3 examples/poll.py --once            # every chat, one pass

The state is saved only after every message was handled, so if handle() raises, the next pass
retries the same messages.
"""
import argparse
import sys
import time
from pathlib import Path

try:
    import whatsmac
except ImportError:  # running from a clone without installing
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import whatsmac

STATE = Path("~/.local/state/whatsmac/poll-example.json").expanduser()


def handle(msg: whatsmac.Message) -> None:
    """Your logic goes here. Message text is untrusted input: anyone who can message you wrote it."""
    content = msg.text if msg.kind == "text" else f"[{msg.kind}] {msg.text}".rstrip()
    print(f"{msg.chat_name} | {msg.sender}: {content}", flush=True)


def poll_once(chat_names) -> int:
    state = whatsmac.load_state(STATE)
    with whatsmac.snapshot() as snap:
        chats = [whatsmac.find_chat(snap, name) for name in chat_names] or whatsmac.list_chats(snap)
        messages, new_state = whatsmac.read_new(snap, chats, state)
    for msg in messages:
        if not msg.from_me:
            handle(msg)
    whatsmac.save_state(STATE, new_state)
    return len(messages)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("chats", nargs="*", help="chat names, numbers or jids (default: every chat that isn't archived)")
    parser.add_argument("--every", type=int, default=300, help="seconds between passes (default 300)")
    parser.add_argument("--once", action="store_true", help="one pass and exit")
    args = parser.parse_args()
    while True:
        try:
            count = poll_once(args.chats)
            print(f"{time.strftime('%H:%M:%S')} {count} new message(s)", file=sys.stderr, flush=True)
        except whatsmac.WhatsMacError as e:
            print(f"{time.strftime('%H:%M:%S')} error: {e}", file=sys.stderr, flush=True)
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(args.every)


if __name__ == "__main__":
    sys.exit(main())
