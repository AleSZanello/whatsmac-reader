"""WhatsMac Reader: read-only access to your WhatsApp Desktop chats on macOS."""

__version__ = "0.1.0"

from .db import (AccessDenied, Chat, ChatNotFound, DatabaseNotFound, Message, SchemaChanged, Snapshot,
                 WhatsMacError, default_db_path, find_chat, list_chats, read_messages, read_new, snapshot,
                 stats)
from .state import default_state_path, load_state, save_state

__all__ = [
    "AccessDenied", "Chat", "ChatNotFound", "DatabaseNotFound", "Message", "SchemaChanged", "Snapshot",
    "WhatsMacError", "default_db_path", "default_state_path", "find_chat", "list_chats", "load_state",
    "read_messages", "read_new", "save_state", "snapshot", "stats",
]
