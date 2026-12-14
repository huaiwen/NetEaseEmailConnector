"""Arrival checks with simulated IMAP, a temporary checkpoint and no real mail."""
import asyncio
import io
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import anyio
from fastapi.testclient import TestClient
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import ValidationError

from netease_email.cli import main
from netease_email.mail import Mailbox, MailError
from netease_email.server import create_services
from netease_email.updates import CheckUpdates, check_updates
from test_connector import ENV, TOKEN, FakeIMAP


class Inbox(FakeIMAP):
    def response(self, name):
        return name, [self.validity]

    def select(self, folder, readonly):
        assert readonly
        return super().select(folder, readonly)

    def uid(self, *args):
        if args[0] == "SEARCH":
            self.calls.append(args)
            if self.failure:
                return self.failure
            if args[2:] == ("UID", "*"):
                found = self.uids[-1:]
            else:
                assert args[2:4] == ("UNDELETED", "UID")
                start = int(args[4].split(":")[0])
                # IMAP n:* includes the last message even when n exceeds its UID.
                found = [uid for uid in self.uids if uid >= start] or self.uids[-1:]
            return "OK", [b" ".join(str(uid).encode() for uid in found)]
        assert args[0] == "FETCH" and "BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)]" in args[2]
        return super().uid(*args)


class UpdateCheck(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = {**ENV, "MAIL_STATE_DIR": tmp.name, "MAIL_READ_ONLY": "true", "MAIL_POLL_SECONDS": "300"}
        self.box = Mailbox(self.config)
        self.clock = self.enterContext(patch("netease_email.updates.time")).time
        self.clock.return_value = 1000
        self.enterContext(patch("netease_email.mail.IMAP4SSL", Inbox))
        Inbox.instances = []
        Inbox.validity = b"7"
        Inbox.uids = [39, 42]
        Inbox.failure = None

    def check(self, **args):
        return self.box.check_updates(CheckUpdates(**args))

    def poll(self):
        self.clock.return_value += 300
        check_updates(self.box, CheckUpdates(), background=True)

    def fetches(self):
        return [call for conn in Inbox.instances for call in conn.calls if call[0] == "FETCH"]

    def test_no_content_on_idle_or_background_and_shared_cache(self):
        self.assertEqual(self.check(), {"changed": False, "initialized": True})
        self.assertEqual(self.check(), {"changed": False})
        self.assertEqual(len(Inbox.instances), 1)
        self.poll()
        self.assertEqual(self.check(), {"changed": False})
        self.assertIn(("SEARCH", None, "UID", "*"), Inbox.instances[-1].calls)
        Inbox.uids = [42, 50]  # Count unchanged, a new UID arrived.
        self.poll()
        self.poll()
        self.assertFalse(self.fetches())
        self.box = Mailbox(self.config)
        result = self.check()
        self.assertIn(("SEARCH", None, "UNDELETED", "UID", "43:*"), Inbox.instances[-1].calls)
        self.assertEqual(result["messages"], [{"ref": {"folder": "INBOX", "uidvalidity": 7, "uid": 50},
                                               "from": "sender@example.com", "subject": "中文测试"}])
        self.assertEqual(self.fetches()[0][1], "50")
        self.assertEqual(self.check(ack=result["ack"]), {"changed": False})
        self.assertEqual(self.check(ack=result["ack"]), {"changed": False})
        self.assertEqual(len(Inbox.instances), 5)
        path = Path(self.config["MAIL_STATE_DIR"]) / "updates.sqlite3"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for value in (ENV["NETEASE_EMAIL"], ENV["NETEASE_AUTH_CODE"], "中文测试", "sender@example.com"):
            self.assertNotIn(value.encode(), path.read_bytes())

    def test_interrupt_paging_and_a_racing_arrival(self):
        self.check()
        Inbox.uids += [44, 46, 47, 58, 63, 64, 68]
        first = self.check(refresh=True)
        self.assertTrue(first["more"])
        self.assertEqual([m["ref"]["uid"] for m in first["messages"]], [44, 46, 47, 58, 63])
        Inbox.uids.append(70)
        self.poll()
        self.assertEqual(self.check(), first)
        second = self.check(ack=first["ack"])
        self.assertEqual([m["ref"]["uid"] for m in second["messages"]], [64, 68, 70])
        self.assertFalse(second["more"])
        self.assertEqual(self.check(ack=first["ack"]), second)
        self.assertEqual(self.check(ack=second["ack"]), {"changed": False})
        with self.assertRaises(MailError):
            self.check(ack=first["ack"])

    def test_empty_folder_no_polling_and_no_replay_after_removal(self):
        self.box = Mailbox({**self.config, "MAIL_POLL_SECONDS": "0"})
        Inbox.uids = []
        self.assertTrue(self.check()["initialized"])
        Inbox.uids = [5]
        result = self.check()
        self.assertTrue(result["changed"])
        Inbox.uids.clear()
        self.assertFalse(self.check(ack=result["ack"])["changed"])
        Inbox.uids = [8]
        self.assertEqual(self.check()["messages"][0]["ref"]["uid"], 8)
        self.assertEqual(len(Inbox.instances), 4)

    def test_reset_requires_reconciliation_even_after_multiple_polls(self):
        self.check()
        Inbox.uids.append(43)
        old = self.check(refresh=True)
        Inbox.validity = b"8"
        Inbox.uids = [2, 4]
        self.poll()
        Inbox.uids.append(6)
        self.poll()
        with self.assertRaises(MailError):
            self.check(ack=old["ack"])
        reset = self.check()
        self.assertTrue(reset["changed"] and reset["reset"])
        self.assertNotIn("messages", reset)
        self.assertEqual(self.check(), reset)
        self.assertEqual(self.check(ack=reset["ack"])["messages"][0]["ref"]["uid"], 6)

    def test_failure_never_advances_or_reports_unchanged(self):
        self.check()
        self.clock.return_value += 300
        for failure in [("NO", [b"private"]), ("OK", []), ("OK", [None]), ("OK", [b"0"]),
                        ("OK", [b"not a uid"]), ("OK", [b"4294967296"])]:
            Inbox.failure = failure
            with self.assertRaises(MailError):
                self.check()
        Inbox.failure = None
        Inbox.uids += [50, 60]
        with patch.object(self.box, "fetch_headers", return_value={}), self.assertRaises(MailError):
            self.check()
        self.assertEqual([m["ref"]["uid"] for m in self.check()["messages"]], [50, 60])

    def test_refresh_failure_invalidates_cached_negative(self):
        self.check()
        for value in (None, b"0", b"-2", b"invalid", b"4294967296"):
            Inbox.validity = value
            with self.assertRaises(MailError):
                self.check(refresh=True)
            with self.assertRaises(MailError):
                self.check()
        Inbox.validity = b"7"
        Inbox.uids.append(43)
        self.assertEqual(self.check()["messages"][0]["ref"]["uid"], 43)

    def test_parallel_calls_and_separate_folders_and_accounts(self):
        self.check()
        Inbox.uids.append(49)
        self.clock.return_value += 300
        with ThreadPoolExecutor(3) as pool:
            a, b, c = pool.map(lambda _: self.check(), range(3))
        self.assertEqual(a, b)
        self.assertEqual(a, c)
        self.assertTrue(self.check(folder="其他")["initialized"])
        self.assertEqual(self.check(folder="inbox"), a)
        with self.assertRaises(MailError):
            self.check(folder="其他", ack=a["ack"])
        self.box = Mailbox({**self.config, "NETEASE_EMAIL": "other@163.com"})
        self.assertTrue(self.check()["initialized"])
        with self.assertRaises(MailError):
            self.check(ack=a["ack"])

    def test_cli_and_validation(self):
        for bad in ("-1", "30", "86401", "oops"):
            with self.assertRaises(ValueError):
                Mailbox({**self.config, "MAIL_POLL_SECONDS": bad})
        for bad in ({"ack": "bad"}, {"folder": "INBOX\r\nDELETE"}, {"background": True}):
            with self.assertRaises(ValidationError):
                CheckUpdates(**bad)
        self.check()
        with patch.dict(os.environ, self.config, clear=True), patch("netease_email.cli.load_dotenv"), \
             patch("sys.stdin", io.StringIO("{}")), redirect_stdout(io.StringIO()) as output:
            main(["call", "check_updates"])
        self.assertEqual(json.loads(output.getvalue()), {"changed": False})
        self.assertEqual(len(Inbox.instances), 1)

    def test_http_lifetime_retries_failure_and_only_one_background_loop(self):
        ready, stopped = threading.Event(), threading.Event()
        ticks = []
        Inbox.failure = ("NO", [b"private"])

        async def sleep(seconds):
            ticks.append(seconds)
            if len(ticks) == 1:
                Inbox.failure = None
                return
            if len(ticks) == 2:
                self.clock.return_value += seconds
                Inbox.uids.append(44)
                return
            ready.set()
            try:
                await anyio.sleep_forever()
            finally:
                stopped.set()

        api, _ = create_services(self.box, TOKEN)
        with patch("netease_email.server.sleep", sleep), TestClient(api, base_url="http://localhost") as http:
            self.assertTrue(ready.wait(3))
            self.assertFalse(self.fetches())
            self.assertEqual(http.post("/api/check_updates", json={}).status_code, 401)
            http.headers.update({"Authorization": f"Bearer {TOKEN}", "Accept": "application/json, text/event-stream"})
            result = http.post("/api/check_updates", json={}).json()
            self.assertTrue(result["changed"])
            self.assertEqual(http.post("/api/check_updates", json={"ack": result["ack"]}).json(), {"changed": False})
            call = http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": "check_updates", "arguments": {"request": {}}}}).json()
            self.assertEqual(call["result"]["structuredContent"], {"changed": False})
            self.assertEqual(ticks, [300, 300, 300])
        self.assertTrue(stopped.is_set())

    def test_mcp_lifetime_and_default_off(self):
        async def run():
            _, mcp = create_services(self.box, TOKEN)
            ready = anyio.Event()

            async def sleep(_):
                ready.set()
                await anyio.sleep_forever()

            with patch("netease_email.server.sleep", sleep):
                async with create_connected_server_and_client_session(mcp) as session:
                    with anyio.fail_after(3):
                        await ready.wait()
                    result = await session.call_tool("check_updates", {"request": {}})
                    self.assertEqual(result.structuredContent, {"changed": False})
                    self.assertEqual(len(Inbox.instances), 1)

        asyncio.run(run())
        api, _ = create_services(Mailbox(ENV), TOKEN)
        with TestClient(api, base_url="http://localhost") as http:
            self.assertEqual(http.get("/health").status_code, 200)
        self.assertEqual(len(Inbox.instances), 1)


if __name__ == "__main__":
    unittest.main()
