import contextlib
import io
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import whatsmac
from whatsmac import cli, reply

from fake_whatsapp import ALICE, BOOK_CLUB, FakeWhatsApp

LID_KNOWN = "111111111111111@lid"
LID_UNKNOWN = "222222222222222@lid"


class FakeRun:
    """Stands in for subprocess.run: records commands, never opens anything."""

    def __init__(self, returncode=0, stderr=""):
        self.calls = []
        self.returncode, self.stderr = returncode, stderr

    def __call__(self, cmd, input=None, **kwargs):
        self.calls.append((cmd, input))
        return subprocess.CompletedProcess(cmd, self.returncode, "", self.stderr)


class ReplyTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="whatsmac-reply-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.wa = FakeWhatsApp(self.root)
        self.addCleanup(self.wa.close)
        self.wa.add_chat(ALICE, "Alice Example")
        self.wa.add_chat(BOOK_CLUB, "Book Club", group=True)
        self.wa.add_chat(LID_KNOWN, "Carol Lid")
        self.wa.add_chat(LID_UNKNOWN, "Dan Lid")
        self.wa.add_contact("Carol Lid", lid=LID_KNOWN, whatsapp_id="15550000020@s.whatsapp.net")
        platform = mock.patch.object(reply.sys, "platform", "darwin")
        platform.start()
        self.addCleanup(platform.stop)

    def plan(self, chat, text=""):
        with whatsmac.snapshot(self.wa.path) as snap:
            return whatsmac.plan_reply(snap, whatsmac.find_chat(snap, chat), text)

    def run_cli(self, *args, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(cli.sys, "stdin", io.StringIO(stdin)):
            code = cli.main(["--db", str(self.wa.path), "reply", *args])
        return code, out.getvalue(), err.getvalue()

    def test_one_to_one_opens_the_chat_with_the_text(self):
        plan = self.plan("alice", "See you at 8? / ok & bye")
        self.assertEqual(plan.url, "whatsapp://send?phone=15550000001&text=See%20you%20at%208%3F%20%2F%20ok%20%26%20bye")
        self.assertEqual(plan.commands(), [["open", plan.url]])
        self.assertEqual(self.plan("alice").url, "whatsapp://send?phone=15550000001")

    def test_lid_contact_number_comes_from_address_book_or_lid_db(self):
        self.assertEqual(self.plan("carol", "hi").url, "whatsapp://send?phone=15550000020&text=hi")
        unknown = self.plan("dan", "hi")
        self.assertIsNone(unknown.url)
        self.assertIn("no phone number", unknown.reason)
        self.wa.add_lid_account(LID_UNKNOWN, "15550000030")
        self.wa.add_lid_account("333@lid", "not-a-number")
        self.assertEqual(self.plan("dan", "hi").url, "whatsapp://send?phone=15550000030&text=hi")

    def test_phone_numbers_in_any_format(self):
        with whatsmac.snapshot(self.wa.path) as snap:
            self.assertEqual(whatsmac.find_chat(snap, "+1 (555) 000-0001").name, "Alice Example")
            self.assertEqual(whatsmac.find_chat(snap, "+15550000020").name, "Carol Lid")  # LID chat, by number
            with self.assertRaises(whatsmac.ChatNotFound):
                whatsmac.find_chat(snap, "+1 555 000 0099")
            stranger = whatsmac.find_target(snap, "+1 555 000 0099")  # no chat yet: the link still opens it
            self.assertEqual(whatsmac.plan_reply(snap, stranger, "hi").url, "whatsapp://send?phone=15550000099&text=hi")
            with self.assertRaises(whatsmac.ChatNotFound):
                whatsmac.find_target(snap, "nobody")
        code, out, _ = self.run_cli("+1 555-000-0099", "hi", "--dry-run")
        self.assertEqual((code, out), (0, "whatsapp://send?phone=15550000099&text=hi\n"))

    def test_group_copies_the_text_and_opens_whatsapp(self):
        plan = self.plan("book club", "count me in")
        self.assertIsNone(plan.url)
        self.assertIn("group", plan.reason)
        run = FakeRun()
        whatsmac.open_reply(plan, run=run)
        self.assertEqual(run.calls, [(["pbcopy"], "count me in"), (["open", "-b", reply.BUNDLE_ID], None)])
        self.assertEqual(self.plan("book club").commands(), [["open", "-b", reply.BUNDLE_ID]])

    def test_errors(self):
        with self.assertRaises(whatsmac.WhatsMacError):
            whatsmac.open_reply(self.plan("alice", "hi"), run=FakeRun(returncode=1, stderr="no app"))
        with mock.patch.object(reply.sys, "platform", "linux"):
            with self.assertRaises(whatsmac.WhatsMacError) as ctx:
                whatsmac.open_reply(self.plan("alice", "hi"), run=FakeRun())
        self.assertIn("macOS", str(ctx.exception))

    def test_cli_dry_run_never_opens_anything(self):
        with mock.patch.object(reply.subprocess, "run", side_effect=AssertionError("must not run")):
            code, out, _ = self.run_cli("alice", "hello there", "--dry-run")
            self.assertEqual((code, out), (0, "whatsapp://send?phone=15550000001&text=hello%20there\n"))
            code, out, _ = self.run_cli("book club", "hi", "--dry-run")
            self.assertEqual(code, 0)
            self.assertIn("would copy your text and open WhatsApp", out)

    def test_cli_opens_and_reads_stdin(self):
        run = FakeRun()
        with mock.patch.object(reply.subprocess, "run", run):
            code, out, _ = self.run_cli("alice", "-", stdin="line one\nline two\n")
            self.assertEqual(code, 0)
            self.assertIn("press Enter to send", out)
            self.assertEqual(run.calls[-1][0], ["open", "whatsapp://send?phone=15550000001&text=line%20one%0Aline%20two"])
            code, out, _ = self.run_cli("book club", "hi")
            self.assertIn('paste with Cmd+V', out)
            self.assertEqual(run.calls[-2], (["pbcopy"], "hi"))

    def test_cli_unknown_chat(self):
        code, out, err = self.run_cli("nobody", "hi")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("No chat matches", err)


if __name__ == "__main__":
    unittest.main()
