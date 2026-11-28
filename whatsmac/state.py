"""Where `whatsmac new` (or your own bot) remembers what it already returned."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Dict, Optional

from .db import WhatsMacError

VERSION = 1


def default_state_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    return Path(base).expanduser() / "whatsmac" / "state.json"


def load_state(path: Optional[os.PathLike] = None) -> Dict[str, dict]:
    p = Path(path).expanduser() if path else default_state_path()
    try:
        data = json.loads(p.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise WhatsMacError(f"Can't read the state file {p}: {e}") from None
    chats = data.get("chats") if isinstance(data, dict) else None
    return chats if isinstance(chats, dict) else {}


def save_state(path: Optional[os.PathLike], chats: Dict[str, dict]) -> None:
    """Atomic write (temp file + rename), readable only by you."""
    p = Path(path).expanduser() if path else default_state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".state-", dir=str(p.parent))  # created 0600
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"version": VERSION, "chats": chats}, f, indent=2, sort_keys=True)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
