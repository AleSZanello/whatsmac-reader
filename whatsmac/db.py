"""Read-only access to the WhatsApp Desktop database on macOS.

WhatsApp Desktop keeps your chats in a Core Data SQLite file inside its group container. This
module never opens that file: every snapshot copies it (together with its -wal/-shm journal,
where the newest messages usually live) into a private temporary directory, reads the copy and
deletes it on exit, even if something fails.
"""
from __future__ import annotations

import datetime as dt
import os
import re
import shutil
import sqlite3
import tempfile
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

CONTAINER = Path("~/Library/Group Containers/group.net.whatsapp.WhatsApp.shared")
DB_NAME = "ChatStorage.sqlite"
CONTACTS_NAME = "ContactsV2.sqlite"
LID_NAME = "LID.sqlite"
ENV_DB = "WHATSMAC_DB"
TMP_PREFIX = "whatsmac-"

CORE_DATA_EPOCH = 978307200  # Core Data dates are seconds since 2001-01-01 UTC, not 1970
INDIVIDUAL, GROUP = 0, 1      # ZWACHATSESSION.ZSESSIONTYPE (others: broadcast lists, status...)
RESYNC_GRACE_S = 24 * 3600    # see read_new()

# ZWAMESSAGE.ZMESSAGETYPE values observed in the wild (not documented by WhatsApp).
KINDS = {0: "text", 1: "image", 2: "video", 3: "audio", 4: "contact", 5: "location", 7: "link",
         8: "document", 11: "gif", 15: "sticker", 46: "poll"}  # anything else comes out as "type-N"
SYSTEM_TYPES = (6, 10, 14)  # group events, system notices (encryption, calls...), deleted messages

# Everything this module reads. If any of it is missing, the schema changed and we stop.
REQUIRED: Dict[str, set] = {
    "ZWACHATSESSION": {"Z_PK", "ZCONTACTJID", "ZPARTNERNAME", "ZSESSIONTYPE", "ZARCHIVED", "ZHIDDEN",
                       "ZREMOVED", "ZUNREADCOUNT", "ZLASTMESSAGEDATE"},
    "ZWAMESSAGE": {"Z_PK", "ZCHATSESSION", "ZISFROMME", "ZMESSAGEDATE", "ZTEXT", "ZGROUPMEMBER",
                   "ZMESSAGETYPE", "ZMEDIAITEM"},
    "ZWAGROUPMEMBER": {"Z_PK", "ZMEMBERJID", "ZCONTACTNAME", "ZFIRSTNAME"},
    "ZWAPROFILEPUSHNAME": {"ZJID", "ZPUSHNAME"},
    "ZWAMEDIAITEM": {"Z_PK", "ZTITLE"},
}

ACCESS_HINT = ("macOS blocked access to WhatsApp's data. Give Full Disk Access to the app that runs this "
               "command (your terminal, or the scheduler for unattended runs): System Settings > "
               "Privacy & Security > Full Disk Access.")


class WhatsMacError(Exception):
    """Base error. `exit_code` is what the CLI exits with."""
    exit_code = 1


class DatabaseNotFound(WhatsMacError):
    pass


class AccessDenied(WhatsMacError):
    pass


class SchemaChanged(WhatsMacError):
    exit_code = 2


class ChatNotFound(WhatsMacError):
    pass


# ------------------------------------------------------------------ data

@dataclass(frozen=True)
class Chat:
    id: int                        # ZWACHATSESSION.Z_PK
    jid: str                       # 15550000001@s.whatsapp.net, 1203...@g.us, ...@lid
    name: str
    is_group: bool
    archived: bool                 # archived or hidden in WhatsApp
    unread: int
    last_message: Optional[float]  # unix time

    def to_dict(self) -> dict:
        return {"id": self.id, "jid": self.jid, "name": self.name, "is_group": self.is_group,
                "archived": self.archived, "unread": self.unread, "last_message_at": iso(self.last_message)}


@dataclass(frozen=True)
class Message:
    id: int                        # ZWAMESSAGE.Z_PK: grows with every message WhatsApp stores
    chat_jid: str
    chat_name: str
    is_group: bool
    ts: float                      # unix time
    from_me: bool
    sender: str                    # "me", the contact's name, or a number as a last resort
    sender_jid: Optional[str]
    kind: str                      # text, image, audio, ... (see KINDS)
    text: str                      # message text, or the media caption

    def to_dict(self) -> dict:
        return {"id": self.id, "chat_jid": self.chat_jid, "chat_name": self.chat_name, "is_group": self.is_group,
                "at": iso(self.ts), "ts": int(self.ts), "from_me": self.from_me, "sender": self.sender,
                "sender_jid": self.sender_jid, "kind": self.kind, "text": self.text}


@dataclass
class Snapshot:
    con: sqlite3.Connection
    names: Dict[str, str]          # jid user part -> name, from WhatsApp's own address book
    path: Path                     # the original database (never opened)
    phones: Dict[str, str] = field(default_factory=dict)  # LID -> phone number, from the address book


# ------------------------------------------------------------------ helpers

def to_unix(core_data: Optional[float]) -> Optional[float]:
    return None if core_data is None else float(core_data) + CORE_DATA_EPOCH


def to_core_data(unix: float) -> float:
    return unix - CORE_DATA_EPOCH


def iso(ts: Optional[float]) -> Optional[str]:
    """Local time with UTC offset, e.g. 2026-01-31T09:15:00-03:00."""
    if ts is None:
        return None
    return dt.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def jid_user(jid: Optional[str]) -> str:
    return (jid or "").split("@")[0]


def fold(text: Optional[str]) -> str:
    """Lowercase without accents, for forgiving name matching."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


_INVISIBLE = re.compile("[​-‏‪-‮⁦-⁩﻿]")


def clean_name(text: Optional[str]) -> Optional[str]:
    """WhatsApp prefixes some names with invisible direction marks (e.g. U+200E before "You")."""
    if text is None:
        return None
    return _INVISIBLE.sub("", str(text)).strip() or None


def phone_digits(text: Optional[str]) -> Optional[str]:
    """'+1 (555) 000-0001' -> '15550000001'; None if it isn't a phone number."""
    digits = re.sub(r"[\s().+-]", "", text or "")
    return digits if digits.isdigit() and 7 <= len(digits) <= 15 else None


def default_db_path() -> Path:
    return Path(os.environ.get(ENV_DB) or CONTAINER / DB_NAME).expanduser()


# ------------------------------------------------------------------ snapshot

def check_schema(con: sqlite3.Connection) -> None:
    problems = []
    for table, cols in REQUIRED.items():
        have = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
        if not have:
            problems.append(f"table {table} is missing")
        elif cols - have:
            problems.append(f"{table} lacks {', '.join(sorted(cols - have))}")
    if problems:
        raise SchemaChanged("WhatsApp's database schema changed: " + "; ".join(problems))


def _private_dir() -> Path:
    path = Path(tempfile.mkdtemp(prefix=TMP_PREFIX))
    os.chmod(path, 0o700)
    return path


def _cleanup(con: Optional[sqlite3.Connection], tmp: Optional[Path]) -> None:
    if con is not None:
        con.close()
    if tmp is not None:
        shutil.rmtree(tmp, ignore_errors=True)


def _copy(src: Path, dst_dir: Path) -> Path:
    """Copy a SQLite file and its journal. Only ever reads `src`."""
    for suffix in ("", "-wal", "-shm"):
        source = src.with_name(src.name + suffix)
        target = dst_dir / source.name
        try:
            shutil.copyfile(source, target)
        except FileNotFoundError:
            if suffix:  # no journal right now, or WhatsApp checkpointed it while we copied
                continue
            raise DatabaseNotFound(f"No WhatsApp database at {src}. Is WhatsApp Desktop installed and "
                                   "signed in on this Mac?") from None
        except PermissionError:
            raise AccessDenied(ACCESS_HINT) from None
        os.chmod(target, 0o600)
    return dst_dir / src.name


def _address_book(src: Path, tmp: Path) -> Tuple[Dict[str, str], Dict[str, str]]:
    """From WhatsApp's copy of your contacts: (names keyed by jid user part, phone numbers keyed by
    LID). Best effort: without it, group members show up by push name or number, and contacts that
    WhatsApp only knows by LID can't be opened by `reply`."""
    names: Dict[str, str] = {}
    phones: Dict[str, str] = {}
    try:
        copy = _copy(src, tmp)
    except WhatsMacError:
        return names, phones
    try:
        con = sqlite3.connect(str(copy))
        try:
            cols = {row[1] for row in con.execute("PRAGMA table_info(ZWAADDRESSBOOKCONTACT)")}
            keys = [c for c in ("ZLID", "ZWHATSAPPID") if c in cols]
            labels = [c for c in ("ZFULLNAME", "ZGIVENNAME", "ZBUSINESSNAME") if c in cols]
            if keys:
                for row in con.execute(f"SELECT {', '.join(keys + labels)} FROM ZWAADDRESSBOOKCONTACT"):
                    ids = dict(zip(keys, row[:len(keys)]))
                    lid, wid = jid_user(ids.get("ZLID")), str(ids.get("ZWHATSAPPID") or "")
                    if lid and wid.endswith("@s.whatsapp.net") and jid_user(wid).isdigit():
                        phones.setdefault(lid, jid_user(wid))
                    name = next((clean_name(v) for v in row[len(keys):] if clean_name(v)), None)
                    if name:
                        for key in row[:len(keys)]:
                            if key:
                                names.setdefault(jid_user(str(key)), name)
        finally:
            con.close()
    except sqlite3.Error:
        pass
    return names, phones


def _lid_phones(src: Path, tmp: Path) -> Dict[str, str]:
    """LID -> phone number from WhatsApp's LID.sqlite (ZWAZACCOUNT), which covers far more contacts
    than the address book. Best effort, like _address_book."""
    phones: Dict[str, str] = {}
    try:
        copy = _copy(src, tmp)
    except WhatsMacError:
        return phones
    try:
        con = sqlite3.connect(str(copy))
        try:
            cols = {row[1] for row in con.execute("PRAGMA table_info(ZWAZACCOUNT)")}
            if {"ZIDENTIFIER", "ZPHONENUMBER"} <= cols:
                for ident, phone in con.execute("SELECT ZIDENTIFIER, ZPHONENUMBER FROM ZWAZACCOUNT "
                                                "WHERE ZIDENTIFIER LIKE '%@lid' AND ZPHONENUMBER IS NOT NULL"):
                    if str(phone).isdigit():
                        phones.setdefault(jid_user(ident), str(phone))
        finally:
            con.close()
    except sqlite3.Error:
        pass
    return phones


@contextmanager
def snapshot(db_path: Optional[os.PathLike] = None, tries: int = 3) -> Iterator[Snapshot]:
    """Copy WhatsApp's database to a private temp dir (0700), open the copy and delete it on exit.

        with snapshot() as snap:
            for chat in list_chats(snap):
                ...
    """
    src = Path(db_path).expanduser() if db_path else default_db_path()
    con: Optional[sqlite3.Connection] = None
    tmp: Optional[Path] = None
    last_error: Optional[Exception] = None
    for _ in range(tries):
        tmp = _private_dir()
        try:
            copy = _copy(src, tmp)
            con = sqlite3.connect(str(copy))  # the copy is ours: SQLite may replay the WAL into it
            con.row_factory = sqlite3.Row
            check_schema(con)
            break
        except sqlite3.DatabaseError as e:  # WhatsApp was writing while we copied: take a fresh copy
            last_error = e
            _cleanup(con, tmp)
            con = tmp = None
            time.sleep(0.5)
        except BaseException:
            _cleanup(con, tmp)
            raise
    if con is None:
        raise WhatsMacError(f"Could not get a consistent copy of the database after {tries} tries ({last_error}).")
    try:
        names, phones = _address_book(src.parent / CONTACTS_NAME, tmp)
        for lid, phone in _lid_phones(src.parent / LID_NAME, tmp).items():
            phones.setdefault(lid, phone)
        yield Snapshot(con=con, names=names, path=src, phones=phones)
    finally:
        _cleanup(con, tmp)


# ------------------------------------------------------------------ chats

_CHAT_COLUMNS = ("Z_PK, ZCONTACTJID, ZPARTNERNAME, ZSESSIONTYPE, ZARCHIVED, ZHIDDEN, ZUNREADCOUNT, "
                 "ZLASTMESSAGEDATE")
_REAL_CHATS = "ZSESSIONTYPE IN (0, 1) AND COALESCE(ZREMOVED, 0) = 0 AND ZCONTACTJID IS NOT NULL"


def _chat(snap: Snapshot, row: sqlite3.Row) -> Chat:
    jid = row["ZCONTACTJID"]
    name = clean_name(row["ZPARTNERNAME"]) or snap.names.get(jid_user(jid)) or jid_user(jid)
    return Chat(id=row["Z_PK"], jid=jid, name=name, is_group=row["ZSESSIONTYPE"] == GROUP,
                archived=bool(row["ZARCHIVED"] or row["ZHIDDEN"]), unread=row["ZUNREADCOUNT"] or 0,
                last_message=to_unix(row["ZLASTMESSAGEDATE"]))


def list_chats(snap: Snapshot, include_archived: bool = False) -> List[Chat]:
    """One-to-one chats and groups, most recent first. Broadcast lists, status updates and deleted
    chats never show up; archived and hidden ones only with include_archived."""
    rows = snap.con.execute(f"""
        SELECT {_CHAT_COLUMNS} FROM ZWACHATSESSION WHERE {_REAL_CHATS}
        ORDER BY ZLASTMESSAGEDATE IS NULL, ZLASTMESSAGEDATE DESC, Z_PK DESC""").fetchall()
    chats = [_chat(snap, row) for row in rows]
    return chats if include_archived else [c for c in chats if not c.archived]


def find_chat(snap: Snapshot, query: str) -> Chat:
    """A chat by jid, phone number (any format: +1 555 000-0001) or name. Names match without case or
    accents, whole name first, then as a substring; more than one match is an error that lists them."""
    chats = list_chats(snap, include_archived=True)
    q = query.strip()
    by_id = [c for c in chats if q in (c.jid, jid_user(c.jid))]
    if by_id:
        return by_id[0]
    digits = phone_digits(q)
    if digits:  # also finds chats WhatsApp keeps under a LID, through the known numbers
        by_phone = [c for c in chats if not c.is_group
                    and digits in (jid_user(c.jid), snap.phones.get(jid_user(c.jid)))]
        if by_phone:
            return by_phone[0]
    fq = fold(q)
    exact = [c for c in chats if fold(c.name) == fq]
    if len(exact) == 1:
        return exact[0]
    matches = exact or [c for c in chats if fq and fq in fold(c.name)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ChatNotFound(f'No chat matches "{query}". List them with: whatsmac chats --search "{query}" --all')
    shown = ", ".join(f'"{c.name}"' for c in matches[:8]) + (" ..." if len(matches) > 8 else "")
    raise ChatNotFound(f'"{query}" matches {len(matches)} chats ({shown}). Use the full name or the jid.')


def chat_phone(snap: Snapshot, chat: Chat) -> Optional[str]:
    """The phone number of a one-to-one chat (digits only), or None: groups have none, and a contact
    WhatsApp knows only by LID has one only if LID.sqlite or the address book maps it."""
    if chat.is_group:
        return None
    user = jid_user(chat.jid)
    if chat.jid.endswith("@s.whatsapp.net") and user.isdigit():
        return user
    return snap.phones.get(user)


# ------------------------------------------------------------------ messages

def read_messages(snap: Snapshot, chat: Chat, since: Optional[float] = None, after_id: int = 0,
                  upto_id: Optional[int] = None, limit: Optional[int] = None) -> List[Message]:
    """Messages of a chat in chronological order: id > after_id, id <= upto_id, sent at or after
    `since` (unix time). With `limit`, the newest `limit` of them. System notices and empty
    messages are skipped."""
    where = ["m.ZCHATSESSION = ?", "m.Z_PK > ?",
             f"COALESCE(m.ZMESSAGETYPE, 0) NOT IN ({', '.join(map(str, SYSTEM_TYPES))})",
             "NOT (COALESCE(m.ZMESSAGETYPE, 0) = 0 AND COALESCE(m.ZTEXT, '') = '')"]
    args: list = [chat.id, after_id]
    if upto_id is not None:
        where.append("m.Z_PK <= ?")
        args.append(upto_id)
    if since is not None:
        where.append("m.ZMESSAGEDATE >= ?")
        args.append(to_core_data(since))
    sql = f"""
        SELECT m.Z_PK AS id, COALESCE(m.ZISFROMME, 0) AS from_me, m.ZMESSAGEDATE AS date, m.ZTEXT AS text,
               COALESCE(m.ZMESSAGETYPE, 0) AS type, mi.ZTITLE AS caption,
               gm.ZMEMBERJID AS member_jid, gm.ZCONTACTNAME AS member_contact, gm.ZFIRSTNAME AS member_first,
               (SELECT p.ZPUSHNAME FROM ZWAPROFILEPUSHNAME p
                 WHERE p.ZJID = gm.ZMEMBERJID AND COALESCE(p.ZPUSHNAME, '') <> '' LIMIT 1) AS member_push
        FROM ZWAMESSAGE m
        LEFT JOIN ZWAGROUPMEMBER gm ON gm.Z_PK = m.ZGROUPMEMBER
        LEFT JOIN ZWAMEDIAITEM mi ON mi.Z_PK = m.ZMEDIAITEM
        WHERE {' AND '.join(where)}
        ORDER BY m.ZMESSAGEDATE DESC, m.Z_PK DESC"""
    if limit:
        sql += " LIMIT ?"
        args.append(limit)
    rows = snap.con.execute(sql, args).fetchall()
    return [_message(snap, chat, row) for row in reversed(rows)]


def _message(snap: Snapshot, chat: Chat, row: sqlite3.Row) -> Message:
    kind = KINDS.get(row["type"], f"type-{row['type']}")
    text = row["text"] or row["caption"]  # the message's own text first: for links, ZTITLE is the page title
    if row["from_me"]:
        sender, sender_jid = "me", None
    elif chat.is_group:
        sender_jid = row["member_jid"]
        sender = (clean_name(row["member_contact"]) or snap.names.get(jid_user(sender_jid))
                  or clean_name(row["member_first"]) or clean_name(row["member_push"]) or jid_user(sender_jid)
                  or "unknown")
    else:
        sender, sender_jid = chat.name, chat.jid
    return Message(id=row["id"], chat_jid=chat.jid, chat_name=chat.name, is_group=chat.is_group,
                   ts=to_unix(row["date"]) or 0.0, from_me=bool(row["from_me"]), sender=sender,
                   sender_jid=sender_jid, kind=kind, text=(text or "").strip())


def last_message_id(snap: Snapshot, chat: Chat) -> int:
    return snap.con.execute("SELECT COALESCE(MAX(Z_PK), 0) FROM ZWAMESSAGE WHERE ZCHATSESSION = ?",
                            (chat.id,)).fetchone()[0]


def read_new(snap: Snapshot, chats: Iterable[Chat], state: Dict[str, dict], first_hours: float = 24,
             now: Optional[float] = None) -> Tuple[List[Message], Dict[str, dict]]:
    """What arrived since the last call, for a bot that polls. Returns (messages, new_state); save
    new_state once you have handled the messages (see whatsmac.state).

    state maps chat jid -> {"last_id": int, "last_ts": float}. A chat seen for the first time
    returns its last `first_hours`. Two WhatsApp quirks are handled:
    - it re-syncs old history under new ids, so messages dated more than a day before the last
      one we saw are ignored;
    - after a reinstall ids start over, so a chat whose ids went backwards restarts from the last
      date we saw.
    """
    now = time.time() if now is None else now
    messages: List[Message] = []
    new_state = dict(state)
    for chat in chats:
        seen = state.get(chat.jid)
        top = last_message_id(snap, chat)
        if seen and top >= seen["last_id"]:
            after, since = seen["last_id"], seen["last_ts"] - RESYNC_GRACE_S
        elif seen:  # ids went backwards: the database was rebuilt
            after, since = 0, seen["last_ts"]
        else:
            after, since = 0, now - first_hours * 3600
        batch = read_messages(snap, chat, since=since, after_id=after, upto_id=top)
        if seen and top < seen["last_id"]:
            batch = [m for m in batch if m.ts > seen["last_ts"]]
        messages.extend(batch)
        floor = seen["last_ts"] if seen else since
        new_state[chat.jid] = {"last_id": top, "last_ts": max([floor] + [m.ts for m in batch])}
    messages.sort(key=lambda m: (m.ts, m.id))
    return messages, new_state


def stats(snap: Snapshot) -> dict:
    chats = list_chats(snap, include_archived=True)
    newest = snap.con.execute("SELECT MAX(ZMESSAGEDATE) FROM ZWAMESSAGE").fetchone()[0]
    return {"individual": sum(1 for c in chats if not c.is_group and not c.archived),
            "groups": sum(1 for c in chats if c.is_group and not c.archived),
            "archived": sum(1 for c in chats if c.archived),
            "newest_message": to_unix(newest),
            "contacts": len(snap.names)}
