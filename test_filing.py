"""Offline filing tests. No live account needed."""
import unittest
from email import policy
from email.parser import BytesParser
from unittest.mock import patch

from pydantic import ValidationError

from netease_email.filing import BatchMove, CreateFolder, expand, wire
from netease_email.mail import Folder, Mailbox, MailError
from test_connector import ENV, FakeIMAP


class FilingServer(FakeIMAP):
    advertised = b"IMAP4rev1 UIDPLUS ID"
    names = []
    copies = b"8 40:41 90:91"
    changed = False
    all_uids = b"40 41"
    unseen = b"41"

    def status(self, folder, items):
        return "OK", [b'"dir" (MESSAGES 2 UNSEEN 1 UIDNEXT 92 UIDVALIDITY 8)']

    def list(self, *args):
        if args:
            return "OK", [b'(\\Noselect) "/" ""']
        return "OK", [b'() "/" ' + wire(n).encode() for n in self.names]

    def create(self, name):
        self.calls.append(("CREATE", name))
        if name == wire("Parent/中文 & tags"):
            self.names.append("Parent/中文 & tags")
        return "OK", [b"created"]

    def select(self, folder, readonly):
        self.current = folder
        return super().select(folder, readonly)

    def response(self, name):
        if name == "COPYUID":
            return name, [self.copies]
        return name, [b"8" if self.current == wire("Target") else b"7"]

    def uid(self, *args):
        if args[0] == "SEARCH" and args[2] == "UID":
            return "OK", [b""]
        if args[0] == "SEARCH" and args[2] in ("ALL", "UNSEEN"):
            return "OK", [self.all_uids if args[2] == "ALL" else self.unseen]
        s, data = super().uid(*args)
        if self.changed and self.current == wire("Target") and args[0] == "FETCH":
            return s, [(meta, raw.replace(b"sender@", b"another@")) for meta, raw in data]
        return s, data


class FilingCheck(unittest.TestCase):
    def setUp(self):
        self.box = Mailbox(ENV)
        imap = patch("netease_email.mail.IMAP4SSL", FilingServer)
        imap.start()
        self.addCleanup(imap.stop)
        FilingServer.names = ["INBOX", "Target", "Parent"]
        FilingServer.instances.clear()
        self.req = BatchMove(folder="INBOX", destination="Target", uidvalidity=7,
                             destination_uidvalidity=8, uids=[41, 40])

    def test_create_child_and_reuse(self):
        req = CreateFolder(parent="Parent", name="中文 & tags")
        self.assertEqual(self.box.create_folder(req)["status"], "created")
        self.assertEqual(self.box.create_folder(req)["status"], "exists")
        self.assertEqual(sum(x[0] == "CREATE" for c in FilingServer.instances for x in c.calls), 1)
        for req in (CreateFolder(parent="unknown", name="child"), CreateFolder(name="hidden/path")):
            with self.assertRaises(MailError):
                self.box.create_folder(req)
        self.assertEqual(self.box.folder_info(Folder(folder="Target"))["uidvalidity"], 8)

    def test_folder_counts_report_server_cache_difference(self):
        with patch.object(FilingServer, "all_uids", b""), patch.object(FilingServer, "unseen", b""):
            counts = self.box.folder_info(Folder(folder="Target"))
        self.assertEqual((counts["messages"], counts["unseen"]), (0, 0))
        self.assertEqual((counts["status_messages"], counts["status_unseen"]), (2, 1))
        self.assertIn(("SELECT", wire("Target"), True), FilingServer.instances[-1].calls)
        with patch.object(FilingServer, "unseen", None), self.assertRaises(MailError):
            self.box.folder_info(Folder(folder="Target"))

    def test_copy_verified_before_scoped_removal(self):
        out = self.box.move_emails(self.req)
        self.assertEqual(out["mapping"][1], {"old_uid": 41, "new_uid": 91})
        ops = FilingServer.instances[-1].calls
        self.assertIn(("EXPUNGE", "40,41"), ops)
        self.assertLess(ops.index(("SELECT", wire("Target"), True)),
                        next(i for i, x in enumerate(ops) if x[0] == "STORE"))
        for response in (None, b"8 40:41 90", b"8 40:41 90:999999999", b"8 40:41 90,90", b"7 40:41 90:91"):
            with patch.object(FilingServer, "copies", response), self.assertRaises(MailError):
                self.box.move_emails(self.req)
            self.assertFalse(any(x[0] in {"STORE", "EXPUNGE"} for x in FilingServer.instances[-1].calls))
        with patch.object(FilingServer, "changed", True), self.assertRaises(MailError):
            self.box.move_emails(self.req)
        self.assertFalse(any(x[0] in {"STORE", "EXPUNGE"} for x in FilingServer.instances[-1].calls))

    def test_bounds_and_read_only(self):
        self.assertEqual(expand(b"45,47:48", 3), [45, 47, 48])
        for uids in ([], [1, 1], [0], list(range(1, 52))):
            with self.assertRaises(ValidationError):
                BatchMove(**{**self.req.model_dump(), "uids": uids})
        self.box.read_only = True
        for op, v in ((self.box.move_emails, self.req),
                      (self.box.create_folder, CreateFolder(name="test"))):
            with self.assertRaises(MailError):
                op(v)
        self.assertFalse(FilingServer.instances)

    def test_late_destination_never_repeats_copy(self):
        fetch = self.box.fetch_headers
        responses = iter([False, True, False, False])
        def late(c, keys):
            return {} if next(responses) else fetch(c, keys)
        with patch.object(self.box, "fetch_headers", late), patch("netease_email.filing.time.sleep"):
            self.box.move_emails(self.req)
        self.assertEqual(sum(x[0] == "COPY" for x in FilingServer.instances[-1].calls), 1)

    def test_missing_source_or_stale_folder_never_copies(self):
        for field in ("uidvalidity", "destination_uidvalidity"):
            with self.assertRaises(MailError):
                self.box.move_emails(self.req.model_copy(update={field: 100}))
        with patch.object(FilingServer, "advertised", b"IMAP4rev1 ID"), self.assertRaises(MailError):
            self.box.move_emails(self.req)
        with patch.object(self.box, "fetch_headers", return_value={}), self.assertRaises(MailError):
            self.box.move_emails(self.req)
        self.assertFalse(any(x[0] in {"COPY", "STORE", "EXPUNGE"}
                             for c in FilingServer.instances for x in c.calls))

    def test_flag_change_after_copy_keeps_source(self):
        fetch = self.box.fetch_headers
        def concurrent_change(c, ids):
            headers = fetch(c, ids)
            if sum(x[0] == "FETCH" for x in c.calls) == 3:
                message, meta, size = headers[40]
                headers[40] = message, meta.replace(b"\\Flagged", b"\\Seen"), size
            return headers
        with patch.object(self.box, "fetch_headers", concurrent_change), self.assertRaisesRegex(MailError, "Source changed"):
            self.box.move_emails(self.req)
        self.assertFalse(any(x[0] in {"STORE", "EXPUNGE"} for x in FilingServer.instances[-1].calls))

    def test_late_or_absent_search_result_never_repeats_writes(self):
        uid = FilingServer.uid
        for final in (b"", None, b"40"):
            hits = iter([b"40 41", b"41"] + [final] * 5)
            def lag(c, *args):
                return ("OK", [next(hits)]) if args[0] == "SEARCH" else uid(c, *args)
            with patch.object(FilingServer, "uid", lag), patch("netease_email.filing.time.sleep"):
                if final == b"":
                    self.assertEqual(self.box.move_emails(self.req)["status"], "moved")
                else:
                    with self.assertRaises(MailError):
                        self.box.move_emails(self.req)
            calls = [x[0] for x in FilingServer.instances[-1].calls]
            for command in ("COPY", "STORE", "EXPUNGE"):
                self.assertEqual(calls.count(command), 1)

    def test_malformed_address_keeps_uid_and_subject(self):
        msg = BytesParser(policy=policy.default).parsebytes(b"From: x@[\r\nSubject: valid\r\n\r\n")
        row = self.box.summary(msg, b"1 (UID 40 FLAGS ())", 45, "INBOX", 40, 7)
        self.assertEqual(row["ref"]["uid"], 40)
        self.assertEqual(row["subject"], "valid")
        self.assertIsInstance(row["from"], str)
