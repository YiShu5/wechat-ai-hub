import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.rpa.account import require_account
from src.rpa.vision import DesktopBlocked


class AccountBindingTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.expected = root / "A" / "db_storage"
        self.other = root / "B" / "db_storage"
        self.run_lsof = self.enterContext(patch("src.rpa.account.subprocess.run"))

    @staticmethod
    def file(path, fd=b"11", kind=b"REG"):
        return b"f" + fd + b"\0t" + kind + b"\0n" + os.fsencode(path) + b"\0\n"

    def listing(self, *files, pid=7001):
        self.run_lsof.return_value = subprocess.CompletedProcess(
            [], 0, stdout=f"p{pid}".encode() + b"\0\n" + b"".join(files), stderr=b"",
        )

    def test_matches_exact_process_and_unique_primary_chat_db(self):
        for db in ("session/session.db", "message/message_17.db"):
            with self.subTest(db=db):
                self.listing(
                    self.file(self.expected / db),
                    self.file(self.expected / "message/message_17.db-wal"),
                    self.file("/tmp/fake\np7002", kind=b"unix"),
                )
                require_account(7001, self.expected)
                args, kwargs = self.run_lsof.call_args
                self.assertEqual(args[0], ["/usr/sbin/lsof", "-nP", "-a", "-p", "7001", "-F0pftn"])
                self.assertTrue(0 < kwargs["timeout"] <= 5)

    def test_other_account_or_mixed_accounts_block(self):
        for files in (
            [self.file(self.other / "session/session.db")],
            [self.file(self.expected / "session/session.db"), self.file(self.other / "contact/contact.db")],
            [self.file(self.expected / "message/message_0.db"), self.file(self.other / "session/session.db-wal")],
        ):
            with self.subTest(files=files):
                self.listing(*files)
                with self.assertRaises(DesktopBlocked):
                    require_account(7001, self.expected)

    def test_only_whitelisted_db_held_open_by_a_numeric_fd_proves_account(self):
        for file in (
            self.file(self.expected / "contact/contact.db"),
            self.file(self.expected / "session/session.db-wal"),
            self.file(self.expected / "logs/session/session.db"),
            self.file(self.expected / "message/message_a.db"),
            self.file(self.expected / "message/message_1.db", fd=b"txt"),
            self.file(self.expected / "session/session.db", kind=b"DIR"),
        ):
            with self.subTest(file=file):
                self.listing(file)
                with self.assertRaises(DesktopBlocked):
                    require_account(7001, self.expected)

    def test_partial_output_wrong_pid_and_failures_block_without_disclosing_paths(self):
        self.listing(self.file(self.expected / "session/session.db"))
        good = self.run_lsof.return_value.stdout
        for stdout, stderr, code in (
            (good.replace(b"p7001", b"p7002"), b"", 0),
            (good + b"p7002\0\n", b"", 0),
            (good[:-1], b"", 0),
            (good, b"private file path", 0),
            (good, b"", 1),
        ):
            with self.subTest(code=code):
                self.run_lsof.return_value = subprocess.CompletedProcess([], code, stdout, stderr)
                with self.assertRaises(DesktopBlocked) as caught:
                    require_account(7001, self.expected)
                self.assertNotIn("private", str(caught.exception))
                self.assertNotIn(str(self.expected), str(caught.exception))
        for failure in (FileNotFoundError("private path"), subprocess.TimeoutExpired(["lsof"], 2)):
            self.run_lsof.side_effect = failure
            with self.assertRaises(DesktopBlocked):
                require_account(7001, self.expected)
