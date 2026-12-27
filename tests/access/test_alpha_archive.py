"""Synthetic loopback protocol only. No connection to a WeChat instance."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir
from wxbot_studio.access import alpha_archive
from wxbot_studio.access.alpha_archive import AlphaArchive, login_hint
from wxbot_studio.access.tail import Discontinuity, Mark

BASE = "http://127.0.0.1:12345"
GROUP = "demo-only@chatroom"
SUBJECT = "demo-owner"
BINDING = "demo-account"


def msg(i):
    return dict(id=f"message-{i}", sender_id="demo-member", sender_name="成员",
                conversation_id=GROUP, sent_at_unix_ms=1700000000000 + i,
                direction=1, text=f"示例 {i}", kind="text", server_id=1000 + i)


class FakeAlpha:
    def __init__(self, count=7):
        self.accounts = {"selected_account_id": BINDING, "accounts": [
            dict(id=BINDING, subject_id=SUBJECT, display_name="演练账号"),
            dict(id="other-account", subject_id="other-owner"),
        ]}
        self.sessions = [dict(id="contact", kind=1), dict(id=GROUP, kind=2, display_name="样本群")]
        self.messages = [msg(i) for i in range(count)]
        self.calls = []
        self.mutate = lambda path, data: None
        self.source = AlphaArchive(BASE, "demo", transport=httpx.MockTransport(self.respond))

    def respond(self, req):
        assert req.method == "GET" and req.headers["Authorization"] == "Bearer demo"
        path = req.url.path
        self.calls.append(path)
        if path == "/api/v1/accounts":
            data = self.accounts
        else:
            params = req.url.params
            n, offset = int(params["limit"]), int(params["offset"])
            if path == "/api/v1/sessions":
                field, rows = "items", self.sessions
                n = min(n, 1)
            else:
                assert path == "/api/v1/messages"
                assert params["session_id"] == GROUP and params["order"] == "asc"
                field, rows = "messages", self.messages
            data = {field: rows[offset:offset + n], "hasMore": offset + n < len(rows)}
            if field == "items":
                data["account_id"] = BINDING
            if data["hasMore"]:
                data["nextOffset"] = offset + n
        self.mutate(path, data)
        return httpx.Response(200, json=data)

    def tail(self):
        return self.source.tail(self.source.discover()[0], 5)


class TestSource(unittest.TestCase):
    def test_origin(self):
        for url in ("http://localhost:10", "http://192.0.2.1:80", "https://example.invalid:443",
                    "http://a@127.0.0.1:80", BASE + "/api", BASE + "?q=hidden", BASE + "#test",
                    "file:///tmp", "http://127.0.0.1", "http://[::1%25zone]:80", None):
            with self.subTest(url=url), self.assertRaises(ValueError):
                AlphaArchive(url)
        AlphaArchive("https://[::1]:12345/")
        with self.assertRaises(ValueError):
            AlphaArchive(BASE, "demo\nheader")

    def test_fails_closed_without_leaking_response(self):
        requests = []
        for response in (httpx.Response(302, headers={"Location": "http://example.invalid"}),
                         httpx.Response(403, text="hidden"), httpx.Response(200, text="hidden"),
                         httpx.Response(200, content=b"\xff"),
                         httpx.Response(200, text='{"accounts":[],"accounts":[]}')):
            def handle(req):
                requests.append(req.url.path)
                return response
            with self.assertRaises(Discontinuity) as error:
                AlphaArchive(BASE, "secret-demo", transport=httpx.MockTransport(handle)).discover()
            self.assertNotIn("hidden", str(error.exception))
            self.assertNotIn("secret-demo", str(error.exception))
        self.assertEqual(requests, ["/api/v1/accounts"] * 5)
        with patch.object(alpha_archive, "_MAX_BYTES", 5), self.assertRaises(Discontinuity):
            FakeAlpha().source.discover()

    def test_discover_accounts_and_groups_only(self):
        service = FakeAlpha()
        service.sessions += [dict(id="other@chatroom", kind="group"), dict(id="not-group", kind=2)]
        result = service.source.discover()
        self.assertEqual(result[0], dict(group_key=GROUP, group_name="样本群", binding=BINDING,
                                         subject=SUBJECT, account_name="演练账号"))
        self.assertEqual([item["group_key"] for item in result], [GROUP, "other@chatroom"])
        self.assertNotIn("/api/v1/messages", service.calls)
        service.accounts = [dict(id=BINDING, subject_id=SUBJECT, selected=True,
                                 display_name="演练账号")]
        self.assertEqual(service.source.discover(), result)

    def test_directory_suffix_is_exact_and_unambiguous(self):
        service = FakeAlpha()
        first, second = service.accounts["accounts"]
        first["subject_id"] = "wxid_DemoOnly_ab09"
        self.assertEqual(service.source.discover()[0]["subject"], "wxid_DemoOnly")
        service.messages[0].update(sender_id="wxid_DemoOnly", direction=2)
        self.assertEqual(service.tail().page(Mark(), Mark()).rows[0].message["is_own"], 1)
        second["subject_id"] = "wxid_DemoOnly"
        with self.assertRaises(Discontinuity):
            service.source.discover()
        for distinct in ("wxid_DemoOnly_zzzz", "wxid_DemoOnly_123", "demo_1234"):
            first["subject_id"] = distinct
            self.assertEqual(service.source.discover()[0]["subject"], distinct)

    def test_session_envelope_is_required_when_row_omits_group(self):
        service = FakeAlpha()
        del service.messages[0]["conversation_id"]
        tail = service.tail()
        with self.assertRaises(Discontinuity):
            tail.page(Mark(), Mark())
        service.mutate = lambda path, data: data.update(session_id=GROUP) if "messages" in data else None
        self.assertEqual(tail.page(Mark(), Mark()).head.seq, 7)
        service.messages[0]["conversation_id"] = "other@chatroom"
        with self.assertRaises(Discontinuity):
            tail.page(Mark(), Mark())

    def test_bad_account_selection(self):
        for case in ("none", "two", "conflict", "missing", "same", "disabled", "duplicate"):
            service = FakeAlpha()
            data = service.accounts
            first, second = data["accounts"]
            if case == "none":
                del data["selected_account_id"]
            if case == "two":
                first["selected"] = second["selected"] = True
            if case == "conflict":
                second["selected"] = True
            if case == "missing":
                del first["subject_id"]
            if case == "same":
                second["subject_id"] = SUBJECT
            if case == "disabled":
                first["enabled"] = False
            if case == "duplicate":
                second["id"] = BINDING
            with self.subTest(case=case), self.assertRaises(Discontinuity):
                service.source.discover()

    def test_bad_session_page(self):
        for field, value in (("hasMore", "true"), ("nextOffset", 0), ("nextOffset", 2),
                             ("success", False), ("offset", 9),
                             ("items", []), ("account_id", "other-account")):
            service = FakeAlpha()
            service.mutate = lambda path, data: data.update({field: value}) if "items" in data else None
            with self.subTest(field=field), self.assertRaises(Discontinuity):
                service.source.discover()

    def test_page_resume_and_append(self):
        service = FakeAlpha()
        service.messages[1].update(direction=2, sender_id=SUBJECT, kind="image", text="")
        tail = service.tail()
        first = tail.page(Mark(), Mark(), limit=3)
        self.assertEqual(first.head, tail.head())
        self.assertEqual(first.head.seq, 7)
        self.assertEqual([r.mark.seq for r in first.rows], [1, 2, 3])
        own = first.rows[1].message
        self.assertEqual((own["msg_uid"], own["is_own"], own["msg_type"]), ("svr:1001", 1, "image"))
        self.assertEqual(json.loads(own["raw_payload"])["stream"], tail.stream_id)
        self.assertNotIn("text", json.loads(own["raw_payload"]))
        service.messages[2]["sender_name"] = "新显示名"
        service.messages.append(msg(7))
        second = service.tail().page(first.rows[-1].mark, first.head, limit=2)
        self.assertEqual(second.head.seq, 8)
        self.assertEqual([r.mark.seq for r in second.rows], [4, 5])
        third = tail.page(second.rows[-1].mark, second.head)
        self.assertEqual(third.head, third.rows[-1].mark)
        self.assertFalse(tail.page(third.head, third.head).rows)
        service.messages.append(msg(8))
        delta = tail.page(third.head, third.head)
        self.assertEqual([r.mark.seq for r in delta.rows], [9])

    def test_head_without_total(self):
        for count in (*range(14), 256, 1023):
            service = FakeAlpha(count)
            tail = service.tail()
            self.assertEqual(tail.head().seq, count)
            self.assertLess(service.calls.count("/api/v1/messages"), 24)
            self.assertEqual(tail.page(Mark(), Mark(), limit=1).head.seq, count)

    def test_import_to_scratch_archive_then_resume(self):
        from wxbot_studio.runtime.archive_sync import describe, sync_page
        from wxbot_studio.storage import db, schema_index, schema_world

        folder = scratch_dir()
        world, index = folder / "world.db", folder / "index.db"
        with closing(db.connect(world)) as dst, closing(db.connect(index)) as ix:
            schema_world.init(dst)
            schema_world.ensure_global_scope(dst)
            schema_index.init(ix)
        service = FakeAlpha(3)
        entry = service.source.discover()[0]

        def pull():
            return sync_page(world, index, entry, service.source, kind="alpha", limit=2)

        first = pull()
        self.assertEqual((first["added"], first["more"], first["index_pending"]), (2, True, False))
        service.messages[1]["text"] = "变更"
        with self.assertRaises(Discontinuity):
            pull()
        self.assertEqual(describe(world, entry, kind="alpha")["cursor"], 2)
        service.messages[1] = msg(1)
        self.assertEqual(pull()["added"], 1)
        self.assertEqual(pull()["added"], 0)
        service.messages.append(msg(3))
        self.assertEqual(pull()["added"], 1)
        with closing(db.connect(world, readonly=True)) as dst:
            self.assertEqual(dst.execute("SELECT count(*) FROM messages").fetchone()[0], 4)
            self.assertEqual(dst.execute("SELECT count(*) FROM outbox_events").fetchone()[0], 4)

    def test_reject_ambiguous_message(self):
        for changes in (dict(conversation_id="other@chatroom"), dict(account_id="other"),
                        dict(session_id="other@chatroom"),
                        dict(direction=False), dict(direction=0), dict(direction=2),
                        dict(sender_id=SUBJECT), dict(id=None, server_id=None),
                        dict(sent_at_unix_ms=0), dict(sender_id=""), dict(text=17)):
            service = FakeAlpha()
            service.messages[0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(Discontinuity):
                service.tail().page(Mark(), Mark())

    def test_revoke_or_switch_during_read(self):
        for mode in ("session", "subject", "account", "order", "offset"):
            service = FakeAlpha()
            tail = service.tail()

            def during(path, data):
                if "messages" in data:
                    if mode == "session":
                        service.sessions = []
                    elif mode == "subject":
                        service.accounts["accounts"][0]["subject_id"] = "another-owner"
                    elif mode == "account":
                        service.accounts["selected_account_id"] = "other-account"
                    elif mode == "order":
                        data["order"] = "desc"
                    elif mode == "offset":
                        data["nextOffset"] = 30

            service.mutate = during
            with self.subTest(mode=mode), self.assertRaises(Discontinuity):
                tail.page(Mark(), Mark(), limit=2)

    def test_reject_moved_anchor_or_inconsistent_page(self):
        for mode in ("removed", "edited", "head", "duplicate", "reordered", "wrong-identity"):
            service = FakeAlpha()
            tail = service.tail()
            first = tail.page(Mark(), Mark(), limit=1)
            if mode == "removed":
                del service.messages[0]
            elif mode == "edited":
                service.messages[0]["text"] = "被修改"
            elif mode == "head":
                service.messages[-1]["text"] = "被修改"
            elif mode == "duplicate":
                service.messages[1] = service.messages[0]
            elif mode == "wrong-identity":
                tail = service.source.tail(service.source.discover()[0], 6)
            else:
                service.messages[1:3] = service.messages[1:3][::-1]
            with self.subTest(mode=mode), self.assertRaises(Discontinuity):
                tail.page(first.rows[-1].mark, first.head, limit=2)

    def test_hint_only_marker_metadata_and_ambiguous_dates(self):
        home = scratch_dir()
        login = home / "xwechat_files" / "all_users" / "login"
        self.assertEqual(login_hint(home), "")
        for label in ("demo-one", "demo-two"):
            folder = login / label
            folder.mkdir(parents=True)
            marker = folder / "key_info.db"
            marker.touch()
            os.utime(marker, (1700000000, 1700000000))
        self.assertEqual(login_hint(home), "")
        os.utime(marker, (1700000001, 1700000001))
        with patch.object(Path, "open", side_effect=AssertionError):
            self.assertEqual(login_hint(home), "demo-two")


if __name__ == "__main__":
    unittest.main()
