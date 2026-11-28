"""WhatsMac Reader: read-only access to your WhatsApp Desktop chats on macOS."""

__version__ = "0.2.0"

from .db import (AccessDenied, Chat, ChatNotFound, DatabaseNotFound, Message, SchemaChanged, Snapshot,
                 WhatsMacError, chat_phone, default_db_path, find_chat, list_chats, phone_digits, read_messages,
                 read_new, snapshot, stats)
from .reply import ReplyPlan, find_target, open_reply, plan_reply, send_url
from .state import default_state_path, load_state, save_state

__all__ = [
    "AccessDenied", "Chat", "ChatNotFound", "DatabaseNotFound", "Message", "ReplyPlan", "SchemaChanged",
    "Snapshot", "WhatsMacError", "chat_phone", "default_db_path", "default_state_path", "find_chat",
    "find_target", "list_chats", "load_state", "open_reply", "phone_digits", "plan_reply", "read_messages",
    "read_new", "save_state", "send_url", "snapshot", "stats",
]
