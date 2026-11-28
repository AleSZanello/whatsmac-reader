import contextlib
import io
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from whatsmac import cli

from fake_whatsapp import ALICE, BOB, BOOK_CLUB, FakeWhatsApp


class CliTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="whatsmac-cli-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.wa = FakeWhatsApp(self.root)
        self.addCleanup(self.wa.close)
        self.wa.add_chat(ALICE, "Alice Example")
        self.wa.add_chat(BOB, "Bob Example")
        self.wa.add_chat(BOOK_CLUB, "Book Club", group=True)
        self.state = self.root / "state.json"

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--db", str(self.wa.path), *args])
        return code, out.getvalue(), err.getvalue()

    def test_doctor(self):
        self.wa.add_message(ALICE, "hi", ago_s=120)
        code, out, _ = self.run_cli("doctor")
        self.assertEqual(code, 0)
        self.assertIn("Schema:    OK", out)
        self.assertIn("2 one-to-one, 1 groups, 0 archived", out)
        self.assertIn("2 min ago", out)
        self.assertNotIn("Alice", out)  # no names or texts

    def test_doctor_warns_when_whatsapp_is_not_syncing(self):
        self.wa.add_message(ALICE, "hi", ago_s=3 * 86400)
        _, out, _ = self.run_cli("doctor")
        self.assertIn("Warning:", out)

    def test_db_option_after_the_command(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["chats", "--db", str(self.wa.path)])
        self.assertEqual(code, 0)
        self.assertIn("Book Club", out.getvalue())

    def test_chats_json_and_search(self):
        code, out, _ = self.run_cli("chats", "--search", "EXAMPLE", "--json")
        self.assertEqual(code, 0)
        rows = [json.loads(line) for line in out.splitlines()]
        self.assertEqual(sorted(r["name"] for r in rows), ["Alice Example", "Bob Example"])

    def test_read(self):
        self.wa.add_message(ALICE, "hello", ago_s=7200)
        self.wa.add_message(ALICE, None, ago_s=60, type=1, caption="look")
        code, out, _ = self.run_cli("read", "alice")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"\d{4}-\d\d-\d\d \d\d:\d\d  Alice Example: hello\n")
        self.assertIn("Alice Example: [image] look", out)
        _, out, _ = self.run_cli("read", "alice", "--since", "1h", "--json")
        self.assertEqual([json.loads(line)["text"] for line in out.splitlines()], ["look"])

    def test_read_unknown_chat_fails_cleanly(self):
        code, out, err = self.run_cli("read", "nobody")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn('No chat matches "nobody"', err)

    def test_schema_change_exits_2(self):
        self.wa.con.execute("DROP TABLE ZWAMEDIAITEM")
        self.wa.con.commit()
        code, _, err = self.run_cli("doctor")
        self.assertEqual(code, 2)
        self.assertIn("schema changed", err)

    def test_new_peek_and_state(self):
        self.wa.add_message(ALICE, "one", ago_s=60)
        self.wa.add_message(BOB, "two", ago_s=30)
        code, out, _ = self.run_cli("new", "--state", str(self.state), "--peek")
        self.assertEqual(code, 0)
        self.assertIn("[Alice Example]", out)
        self.assertFalse(self.state.exists())

        _, out, _ = self.run_cli("new", "--state", str(self.state), "--json")
        self.assertEqual([json.loads(line)["text"] for line in out.splitlines()], ["one", "two"])
        _, out, _ = self.run_cli("new", "--state", str(self.state))
        self.assertEqual(out, "")

        self.wa.add_message(BOB, "three", ago_s=1)
        _, out, _ = self.run_cli("new", "--state", str(self.state), "--chat", "alice")
        self.assertEqual(out, "")
        _, out, _ = self.run_cli("new", "--state", str(self.state), "--chat", "bob", "--json")
        self.assertEqual([json.loads(line)["text"] for line in out.splitlines()], ["three"])

    def test_parse_since(self):
        now = time.time()
        self.assertAlmostEqual(cli.parse_since("2h"), now - 7200, delta=5)
        self.assertAlmostEqual(cli.parse_since("3d"), now - 3 * 86400, delta=5)
        self.assertGreater(cli.parse_since("2026-01-31T09:00"), cli.parse_since("2026-01-31"))
        with self.assertRaises(Exception):
            cli.parse_since("yesterday")


if __name__ == "__main__":
    unittest.main()
