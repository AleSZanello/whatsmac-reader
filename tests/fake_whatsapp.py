"""A synthetic WhatsApp Desktop database for the tests: the same tables and columns, invented data.

Like the real one, it runs in WAL mode and keeps a writer connection open with auto-checkpoints off,
so the newest messages live only in the -wal file."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Optional

from whatsmac.db import CORE_DATA_EPOCH

SCHEMA = """
CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZARCHIVED INTEGER, ZHIDDEN INTEGER,
  ZREMOVED INTEGER, ZSESSIONTYPE INTEGER, ZUNREADCOUNT INTEGER, ZGROUPINFO INTEGER, ZLASTMESSAGEDATE TIMESTAMP,
  ZCONTACTJID VARCHAR, ZPARTNERNAME VARCHAR, ZLASTMESSAGETEXT VARCHAR);
CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZISFROMME INTEGER, ZMESSAGETYPE INTEGER,
  ZGROUPEVENTTYPE INTEGER, ZCHATSESSION INTEGER, ZGROUPMEMBER INTEGER, ZMEDIAITEM INTEGER,
  ZMESSAGEDATE TIMESTAMP, ZFROMJID VARCHAR, ZTOJID VARCHAR, ZPUSHNAME VARCHAR, ZTEXT VARCHAR);
CREATE TABLE ZWAGROUPMEMBER (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZISACTIVE INTEGER, ZCHATSESSION INTEGER,
  ZCONTACTNAME VARCHAR, ZFIRSTNAME VARCHAR, ZMEMBERJID VARCHAR);
CREATE TABLE ZWAGROUPINFO (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZCHATSESSION INTEGER, ZCREATORJID VARCHAR);
CREATE TABLE ZWAPROFILEPUSHNAME (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZJID VARCHAR, ZPUSHNAME VARCHAR);
CREATE TABLE ZWAMEDIAITEM (Z_PK INTEGER PRIMARY KEY, Z_ENT INTEGER, ZMESSAGE INTEGER, ZMOVIEDURATION INTEGER,
  ZMEDIALOCALPATH VARCHAR, ZTITLE VARCHAR);
"""

CONTACTS_SCHEMA = """
CREATE TABLE ZWAADDRESSBOOKCONTACT (Z_PK INTEGER PRIMARY KEY, ZLID VARCHAR, ZWHATSAPPID VARCHAR,
  ZFULLNAME VARCHAR, ZGIVENNAME VARCHAR, ZBUSINESSNAME VARCHAR);
"""

ALICE = "15550000001@s.whatsapp.net"
BOB = "15550000002@s.whatsapp.net"
BOOK_CLUB = "120363000000000001@g.us"


class FakeWhatsApp:
    def __init__(self, root: Path, contacts: bool = True):
        self.dir = root / "group.net.whatsapp.WhatsApp.shared"
        self.dir.mkdir(parents=True)
        self.path = self.dir / "ChatStorage.sqlite"
        self.con = sqlite3.connect(str(self.path))
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA wal_autocheckpoint=0")
        self.con.executescript(SCHEMA)
        self.chats = {}
        if contacts:
            book = sqlite3.connect(str(self.dir / "ContactsV2.sqlite"))
            book.executescript(CONTACTS_SCHEMA)
            book.close()

    # -- builders

    def add_chat(self, jid: str, name: Optional[str], group: bool = False, archived: bool = False,
                 hidden: bool = False, removed: bool = False, session_type: Optional[int] = None,
                 unread: int = 0) -> int:
        kind = session_type if session_type is not None else (1 if group else 0)
        cur = self.con.execute(
            "INSERT INTO ZWACHATSESSION (ZCONTACTJID, ZPARTNERNAME, ZSESSIONTYPE, ZARCHIVED, ZHIDDEN, ZREMOVED, "
            "ZUNREADCOUNT) VALUES (?, ?, ?, ?, ?, ?, ?)", (jid, name, kind, int(archived), int(hidden), int(removed), unread))
        self.con.commit()
        self.chats[jid] = cur.lastrowid
        return cur.lastrowid

    def add_member(self, group_jid: str, jid: str, contact_name: Optional[str] = None,
                   first_name: Optional[str] = None) -> int:
        cur = self.con.execute(
            "INSERT INTO ZWAGROUPMEMBER (ZCHATSESSION, ZMEMBERJID, ZCONTACTNAME, ZFIRSTNAME) VALUES (?, ?, ?, ?)",
            (self.chats[group_jid], jid, contact_name, first_name))
        self.con.commit()
        return cur.lastrowid

    def add_push_name(self, jid: str, name: str) -> None:
        self.con.execute("INSERT INTO ZWAPROFILEPUSHNAME (ZJID, ZPUSHNAME) VALUES (?, ?)", (jid, name))
        self.con.commit()

    def add_contact(self, name: str, lid: Optional[str] = None, whatsapp_id: Optional[str] = None) -> None:
        book = sqlite3.connect(str(self.dir / "ContactsV2.sqlite"))
        book.execute("INSERT INTO ZWAADDRESSBOOKCONTACT (ZLID, ZWHATSAPPID, ZFULLNAME) VALUES (?, ?, ?)",
                     (lid, whatsapp_id, name))
        book.commit()
        book.close()

    def add_lid_account(self, lid: str, phone: str) -> None:
        """A row of LID.sqlite's ZWAZACCOUNT (created on first use)."""
        book = sqlite3.connect(str(self.dir / "LID.sqlite"))
        book.execute("CREATE TABLE IF NOT EXISTS ZWAZACCOUNT (Z_PK INTEGER PRIMARY KEY, ZIDENTIFIER VARCHAR, "
                     "ZPHONENUMBER VARCHAR, ZCOUNTRYCODE VARCHAR, ZDISPLAYNAME VARCHAR)")
        book.execute("INSERT INTO ZWAZACCOUNT (ZIDENTIFIER, ZPHONENUMBER) VALUES (?, ?)", (lid, phone))
        book.commit()
        book.close()

    def add_message(self, chat_jid: str, text: Optional[str] = None, ago_s: float = 60, from_me: bool = False,
                    member: Optional[int] = None, type: int = 0, caption: Optional[str] = None) -> int:
        date = time.time() - ago_s - CORE_DATA_EPOCH
        media = None
        if caption is not None:
            media = self.con.execute("INSERT INTO ZWAMEDIAITEM (ZTITLE) VALUES (?)", (caption,)).lastrowid
        cur = self.con.execute(
            "INSERT INTO ZWAMESSAGE (ZCHATSESSION, ZTEXT, ZMESSAGEDATE, ZISFROMME, ZGROUPMEMBER, ZMESSAGETYPE, "
            "ZMEDIAITEM) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (self.chats[chat_jid], text, date, int(from_me), member, type, media))
        self.con.execute("UPDATE ZWACHATSESSION SET ZLASTMESSAGEDATE = MAX(COALESCE(ZLASTMESSAGEDATE, 0), ?) "
                         "WHERE Z_PK = ?", (date, self.chats[chat_jid]))
        self.con.commit()
        return cur.lastrowid

    def close(self) -> None:
        self.con.close()
