"""Open a chat in WhatsApp Desktop with a reply typed in. Nothing is sent: you review it and press Enter.

WhatsApp's `whatsapp://send?phone=...&text=...` link opens a one-to-one chat by phone number with
the text in the message box. No link opens a group, so for groups (and contacts whose number is
unknown) the text goes to the clipboard and WhatsApp comes to the front, ready for you to paste.
"""
from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from typing import Callable, List, Optional
from urllib.parse import quote

from .db import Chat, ChatNotFound, Snapshot, WhatsMacError, chat_phone, find_chat, phone_digits

BUNDLE_ID = "net.whatsapp.WhatsApp"


@dataclass(frozen=True)
class ReplyPlan:
    chat: Chat
    text: str
    url: Optional[str]  # set when the chat can be opened directly

    @property
    def reason(self) -> Optional[str]:
        """Why the chat can't be opened directly, or None if it can."""
        if self.url:
            return None
        return ("WhatsApp has no link that opens a group" if self.chat.is_group
                else "WhatsApp's data has no phone number for this contact")

    def commands(self) -> List[List[str]]:
        """What open_reply runs, in order."""
        if self.url:
            return [["open", self.url]]
        return ([["pbcopy"]] if self.text else []) + [["open", "-b", BUNDLE_ID]]


def send_url(phone: str, text: str = "") -> str:
    url = f"whatsapp://send?phone={phone}"
    return f"{url}&text={quote(text, safe='')}" if text else url


def find_target(snap: Snapshot, query: str) -> Chat:
    """Like find_chat, but a phone number with no chat yet is fine too: WhatsApp's link opens any number."""
    try:
        return find_chat(snap, query)
    except ChatNotFound:
        digits = phone_digits(query)
        if not digits:
            raise
        return Chat(id=0, jid=f"{digits}@s.whatsapp.net", name=f"+{digits}", is_group=False, archived=False,
                    unread=0, last_message=None)


def plan_reply(snap: Snapshot, chat: Chat, text: str = "") -> ReplyPlan:
    phone = chat_phone(snap, chat)
    return ReplyPlan(chat=chat, text=text, url=send_url(phone, text) if phone else None)


def open_reply(plan: ReplyPlan, run: Optional[Callable[..., subprocess.CompletedProcess]] = None) -> None:
    """Open WhatsApp as planned. It never presses Enter."""
    if sys.platform != "darwin":
        raise WhatsMacError("reply needs macOS with WhatsApp Desktop installed.")
    run = run or subprocess.run
    for cmd in plan.commands():
        try:
            result = run(cmd, input=plan.text if cmd[0] == "pbcopy" else None, text=True, capture_output=True)
        except FileNotFoundError:
            raise WhatsMacError(f"`{cmd[0]}` not found: reply needs macOS.") from None
        if result.returncode != 0:
            detail = (result.stderr or "").strip() or f"exit code {result.returncode}"
            raise WhatsMacError(f"Couldn't open WhatsApp ({cmd[0]} failed: {detail}). Is WhatsApp Desktop installed?")
