import hashlib
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import whatsmac
from whatsmac import db

from fake_whatsapp import ALICE, BOB, BOOK_CLUB, FakeWhatsApp


def digest(folder: Path) -> dict:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.iterdir())}


class ReaderTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="whatsmac-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.tmp = self.root / "tmp"
        self.tmp.mkdir()
        patcher = mock.patch.object(tempfile, "tempdir", str(self.tmp))  # snapshots land here
        patcher.start()
        self.addCleanup(patcher.stop)
        self.wa = FakeWhatsApp(self.root)
        self.addCleanup(self.wa.close)
        self.wa.add_chat(ALICE, "Alice Example", unread=2)
        self.wa.add_chat(BOB, "Bob Example")
        self.wa.add_chat(BOOK_CLUB, "Book Club", group=True)
        self.wa.add_chat("15550000003@s.whatsapp.net", "Old Project", archived=True)
        self.wa.add_chat("15550000004@s.whatsapp.net", "Gone", removed=True)
        self.wa.add_chat("status@broadcast", None, session_type=3)

    def snapshot(self):
        return whatsmac.snapshot(self.wa.path)


class SnapshotTest(ReaderTest):
    def test_reads_newest_messages_from_the_wal(self):
        self.wa.add_message(ALICE, "hi")
        self.assertGreater((self.wa.dir / "ChatStorage.sqlite-wal").stat().st_size, 0)
        with self.snapshot() as snap:
            chat = whatsmac.find_chat(snap, "Alice")
            self.assertEqual([m.text for m in whatsmac.read_messages(snap, chat)], ["hi"])

    def test_never_touches_the_original_and_cleans_up(self):
        self.wa.add_message(ALICE, "hi")
        before = digest(self.wa.dir)
        with self.snapshot() as snap:
            whatsmac.list_chats(snap)
        with self.assertRaises(RuntimeError):
            with self.snapshot():
                raise RuntimeError("boom")
        self.assertEqual(digest(self.wa.dir), before)
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_missing_database(self):
        with self.assertRaises(whatsmac.DatabaseNotFound):
            with whatsmac.snapshot(self.root / "nope" / "ChatStorage.sqlite"):
                pass
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_permission_denied_explains_full_disk_access(self):
        with mock.patch("shutil.copyfile", side_effect=PermissionError("Operation not permitted")):
            with self.assertRaises(whatsmac.AccessDenied) as ctx:
                with self.snapshot():
                    pass
        self.assertIn("Full Disk Access", str(ctx.exception))
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_schema_change_is_reported(self):
        self.wa.con.execute("ALTER TABLE ZWAMESSAGE RENAME COLUMN ZTEXT TO ZBODY")
        self.wa.con.commit()
        with self.assertRaises(whatsmac.SchemaChanged) as ctx:
            with self.snapshot():
                pass
        self.assertIn("ZWAMESSAGE lacks ZTEXT", str(ctx.exception))
        self.assertEqual(ctx.exception.exit_code, 2)

    def test_retries_a_torn_copy(self):
        real_connect = sqlite3.connect
        calls = []

        def flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise sqlite3.DatabaseError("database disk image is malformed")
            return real_connect(*args, **kwargs)

        with mock.patch.object(db.sqlite3, "connect", side_effect=flaky), mock.patch.object(db.time, "sleep"):
            with self.snapshot() as snap:
                self.assertEqual(len(whatsmac.list_chats(snap)), 3)
        self.assertEqual(list(self.tmp.iterdir()), [])


class ChatsTest(ReaderTest):
    def test_lists_real_chats_most_recent_first(self):
        self.wa.add_message(BOB, "old", ago_s=3600)
        self.wa.add_message(ALICE, "new", ago_s=60)
        with self.snapshot() as snap:
            chats = whatsmac.list_chats(snap)
            everything = whatsmac.list_chats(snap, include_archived=True)
        self.assertEqual([c.name for c in chats], ["Alice Example", "Bob Example", "Book Club"])
        self.assertEqual(chats[0].unread, 2)
        self.assertTrue(chats[2].is_group)
        self.assertIn("Old Project", [c.name for c in everything])
        self.assertNotIn("Gone", [c.name for c in everything])

    def test_find_chat(self):
        self.wa.add_chat("15550000005@s.whatsapp.net", "José Pérez")
        self.wa.add_chat("15550000006@s.whatsapp.net", "Book Club Admins")
        with self.snapshot() as snap:
            self.assertEqual(whatsmac.find_chat(snap, "jose perez").name, "José Pérez")
            self.assertEqual(whatsmac.find_chat(snap, "book club").jid, BOOK_CLUB)  # exact name wins
            self.assertEqual(whatsmac.find_chat(snap, "15550000002").name, "Bob Example")
            self.assertEqual(whatsmac.find_chat(snap, BOB).name, "Bob Example")
            self.assertEqual(whatsmac.find_chat(snap, "old proj").name, "Old Project")  # archived too
            with self.assertRaises(whatsmac.ChatNotFound) as ctx:
                whatsmac.find_chat(snap, "example")
            self.assertIn("matches 2 chats", str(ctx.exception))
            with self.assertRaises(whatsmac.ChatNotFound):
                whatsmac.find_chat(snap, "nobody")

    def test_invisible_direction_marks_are_removed(self):
        self.wa.add_chat("15550000008@s.whatsapp.net", "‎You")
        with self.snapshot() as snap:
            self.assertEqual(whatsmac.find_chat(snap, "15550000008").name, "You")

    def test_unnamed_chat_uses_the_address_book(self):
        self.wa.add_chat("15550000007@s.whatsapp.net", None)
        self.wa.add_contact("Carol Example", whatsapp_id="15550000007@s.whatsapp.net")
        with self.snapshot() as snap:
            self.assertEqual(whatsmac.find_chat(snap, "carol").jid, "15550000007@s.whatsapp.net")


class MessagesTest(ReaderTest):
    def test_kinds_senders_and_skipped_rows(self):
        self.wa.add_message(ALICE, "hello", ago_s=50)
        self.wa.add_message(ALICE, "hey!", ago_s=40, from_me=True)
        self.wa.add_message(ALICE, None, ago_s=30, type=1, caption="the view")
        self.wa.add_message(ALICE, None, ago_s=25, type=3)
        self.wa.add_message(ALICE, "Messages are end-to-end encrypted", ago_s=20, type=10)
        self.wa.add_message(ALICE, "", ago_s=15)
        self.wa.add_message(ALICE, "?", ago_s=10, type=99)
        self.wa.add_message(ALICE, "see https://example.com", ago_s=5, type=7, caption="Example Domain")
        with self.snapshot() as snap:
            msgs = whatsmac.read_messages(snap, whatsmac.find_chat(snap, "Alice"))
        self.assertEqual([(m.sender, m.kind, m.text) for m in msgs], [
            ("Alice Example", "text", "hello"),
            ("me", "text", "hey!"),
            ("Alice Example", "image", "the view"),
            ("Alice Example", "audio", ""),
            ("Alice Example", "type-99", "?"),
            ("Alice Example", "link", "see https://example.com"),
        ])
        self.assertTrue(msgs[1].from_me)
        self.assertEqual(msgs[0].sender_jid, ALICE)

    def test_group_member_names(self):
        named = self.wa.add_member(BOOK_CLUB, "15550000010@s.whatsapp.net", contact_name="Dana Saved")
        lid = self.wa.add_member(BOOK_CLUB, "987654321@lid")
        pushed = self.wa.add_member(BOOK_CLUB, "15550000012@s.whatsapp.net")
        unknown = self.wa.add_member(BOOK_CLUB, "15550000013@s.whatsapp.net")
        self.wa.add_contact("Eve From Contacts", lid="987654321@lid")
        self.wa.add_push_name("15550000012@s.whatsapp.net", "Frank ~")
        for i, member in enumerate((named, lid, pushed, unknown)):
            self.wa.add_message(BOOK_CLUB, f"m{i}", ago_s=100 - i, member=member)
        with self.snapshot() as snap:
            msgs = whatsmac.read_messages(snap, whatsmac.find_chat(snap, "Book Club"))
        self.assertEqual([m.sender for m in msgs], ["Dana Saved", "Eve From Contacts", "Frank ~", "15550000013"])
        self.assertEqual(msgs[1].sender_jid, "987654321@lid")

    def test_since_and_limit(self):
        for i in range(5):
            self.wa.add_message(BOB, f"m{i}", ago_s=(5 - i) * 3600)
        with self.snapshot() as snap:
            bob = whatsmac.find_chat(snap, "Bob")
            recent = whatsmac.read_messages(snap, bob, since=time.time() - 2.5 * 3600)
            newest = whatsmac.read_messages(snap, bob, limit=2)
        self.assertEqual([m.text for m in recent], ["m3", "m4"])
        self.assertEqual([m.text for m in newest], ["m3", "m4"])

    def test_dict_has_local_iso_time(self):
        self.wa.add_message(BOB, "hi")
        with self.snapshot() as snap:
            msg = whatsmac.read_messages(snap, whatsmac.find_chat(snap, "Bob"))[0]
        data = msg.to_dict()
        self.assertEqual(data["text"], "hi")
        self.assertRegex(data["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$")
        self.assertAlmostEqual(data["ts"], time.time() - 60, delta=5)


class ReadNewTest(ReaderTest):
    def read_new(self, state, *names):
        with self.snapshot() as snap:
            chats = [whatsmac.find_chat(snap, n) for n in names]
            return whatsmac.read_new(snap, chats, state)

    def test_first_run_then_only_new(self):
        self.wa.add_message(ALICE, "too old", ago_s=30 * 3600)
        self.wa.add_message(ALICE, "recent", ago_s=3600)
        msgs, state = self.read_new({}, "Alice")
        self.assertEqual([m.text for m in msgs], ["recent"])

        msgs, state = self.read_new(state, "Alice")
        self.assertEqual(msgs, [])

        self.wa.add_message(ALICE, "fresh", ago_s=5)
        self.wa.add_message(BOB, "other chat", ago_s=5)
        msgs, state = self.read_new(state, "Alice")
        self.assertEqual([m.text for m in msgs], ["fresh"])

    def test_resynced_history_is_ignored(self):
        self.wa.add_message(ALICE, "recent", ago_s=3600)
        _, state = self.read_new({}, "Alice")
        self.wa.add_message(ALICE, "re-synced from last month", ago_s=30 * 86400)  # new id, old date
        self.wa.add_message(ALICE, "arrived late but recent", ago_s=7200)
        msgs, _ = self.read_new(state, "Alice")
        self.assertEqual([m.text for m in msgs], ["arrived late but recent"])

    def test_rebuilt_database_restarts_from_last_date(self):
        self.wa.add_message(ALICE, "before", ago_s=3600)
        self.wa.add_message(ALICE, "after", ago_s=60)
        state = {ALICE: {"last_id": 10_000, "last_ts": time.time() - 1800}}
        msgs, new_state = self.read_new(state, "Alice")
        self.assertEqual([m.text for m in msgs], ["after"])
        self.assertLess(new_state[ALICE]["last_id"], 10_000)

    def test_state_round_trip(self):
        path = self.root / "state" / "state.json"
        self.assertEqual(whatsmac.load_state(path), {})
        whatsmac.save_state(path, {ALICE: {"last_id": 3, "last_ts": 1.5}})
        self.assertEqual(whatsmac.load_state(path), {ALICE: {"last_id": 3, "last_ts": 1.5}})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        path.write_text("{not json")
        with self.assertRaises(whatsmac.WhatsMacError):
            whatsmac.load_state(path)


if __name__ == "__main__":
    unittest.main()
