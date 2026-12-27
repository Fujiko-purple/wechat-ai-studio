"""Read-only room UI. No shared connection or live account data."""

from dataclasses import replace
import re
import unittest

from fastapi.testclient import TestClient
from runtime_fixture import Fixture
from wxbot_studio.admin.app import create_app
from wxbot_studio.admin import data_discussions
from wxbot_studio.core.config import deep_merge
from wxbot_studio.curator.manifest import authorize
from wxbot_studio.storage import worklog


class Rooms(unittest.TestCase):
    def setUp(self):
        f = self.f = Fixture(self)
        cfg = replace(
            f.cfg,
            raw=deep_merge(
                f.cfg.raw,
                dict(
                    admin=dict(host="127.0.0.1", port=8897),
                    v3=dict(db_path=str(f.source_path)),
                    app=dict(timezone="Asia/Shanghai"),
                ),
            ),
        )
        self.where = dict(account=f.target.account, room=f.target.room)
        base = "http://127.0.0.1:8897"
        self.client = TestClient(create_app(cfg), base_url=base)
        self.addCleanup(self.client.close)
        page = self.client.get("/rooms")
        self.assertEqual(page.status_code, 200)
        self.headers = {
            "x-csrf-token": re.search(
                r'name="csrf-token" content="([^"]+)"', page.text
            )[1],
            "origin": base,
        }
        self.assertIn("群成员", page.text)
        self.assertIn("群聊预演", page.text)

    def api(self, action, source="archive", expect=200, **body):
        args = {} if action == "open" else dict(self.where, source=source)
        response = self.client.post(
            "/api/rooms/" + action, json={**args, **body}, headers=self.headers
        )
        self.assertEqual(response.status_code, expect, response.text[:220])
        self.assertNotIn("wxid_", response.text.lower())
        self.assertNotIn("@chatroom", response.text.lower())
        self.assertNotIn("sk-live", response.text)
        return response.json()

    def seed(self, n=86):
        f = self.f
        for i in range(n):
            f.add(
                "same-" + str(i),
                "准备第" + str(i) + "件" if i % 2 else "其他内容" + str(i),
            )
        f.add("foreign", "邻群机密", group="other@chatroom")
        f.begin()
        f.poll()

    def test_images_require_a_local_binding_for_this_account_and_message(self):
        from io import BytesIO
        from PIL import Image
        from wxbot_studio.ontology import media_assets

        f = self.f
        self.seed(2)
        owner, room = f.target.account, f.target.room
        image = BytesIO()
        Image.new("RGB", (3, 3), "blue").save(image, format="PNG")
        asset = media_assets.add(f.world, owner, image.getvalue(), dict(
            name="演示", kind="image", block="group", tags=[], description="", enabled=True,
        ))["id"]
        uid = f.world.execute("SELECT msg_uid FROM messages WHERE source_local_id='same-0'").fetchone()[0]
        media_assets.bind_message(f.world, owner, room, uid, asset)
        first = self.api("messages", query="其他内容0")["rows"][0]
        second = self.api("messages", query="准备第1件")["rows"][0]
        self.assertEqual(first["image_url"], f"/api/media/{owner}/{asset}/image")
        self.assertEqual(self.api("detail", ref=first["ref"])["image_url"], first["image_url"])
        self.assertFalse(second["image_url"])
        self.assertFalse(self.api("messages", "recent")["rows"][0]["image_url"])
        f.world.execute("UPDATE media_assets SET enabled=0 WHERE id=?", (asset,))
        self.assertFalse(self.api("detail", ref=first["ref"])["image_url"])
        f.world.execute("INSERT INTO scopes VALUES(77,'account','synthetic-other','')")
        f.world.execute("INSERT INTO accounts VALUES(77,'account','synthetic-other','wxid_other','乙',1,'','')")
        f.world.execute("INSERT INTO account_groups VALUES(77,?,'active',1,'')", (room,))
        f.world.execute("UPDATE media_assets SET enabled=1, account_scope_id=77 WHERE id=?", (asset,))
        self.assertFalse(self.api("detail", ref=first["ref"])["image_url"])

    def test_order_is_stable_under_same_second_inserts_and_around(self):
        self.seed()
        for kind in ("archive", "recent"):
            page = self.api("messages", kind)
            self.assertEqual(len(page["rows"]), 36)
            self.assertTrue(page["older"])
            self.assertFalse(page["newer"])
            self.assertEqual(page["rows"][-1]["text"], "准备第85件")
            if kind == "recent":
                self.f.add("new", "新消息")
            older = self.api("messages", kind, anchor=page["rows"][0]["ref"])
            self.assertEqual(older["rows"][-1]["text"], "准备第49件")
            later = self.api(
                "messages", kind, anchor=older["rows"][-1]["ref"], direction="newer"
            )
            self.assertEqual(page["rows"], later["rows"])
            middle = older["rows"][18]
            around = self.api(
                "messages", kind, anchor=middle["ref"], direction="around"
            )
            self.assertEqual(around["rows"][18], middle)
            self.assertTrue(
                all("邻群机密" not in str(v) for v in [older, around, later])
            )
        self.assertEqual(self.api("messages", "recent")["rows"][-1]["text"], "新消息")
        self.assertFalse(worklog.location(self.f.path).exists())

    def test_filter_expansion_and_trial_link_only_for_canonical_spoken_messages(self):
        f = self.f
        f.add("article", "前" * 9191 + "要找的原话" + "后" * 4213)
        f.add("media", "[图片]")
        f.add("own", "已收到", sender=f.target.owner_key, own=1)
        f.begin()
        f.poll()
        for kind in ("archive", "recent"):
            results = self.api("messages", kind, query="要找的原话")["rows"]
            self.assertEqual(len(results), 1)
            found = results[0]
            self.assertIn("要找的原话", found["text"])
            self.assertTrue(found["start"])
            self.assertEqual(bool(found["discussion"]), kind == "archive")
            if found["discussion"]:
                row = data_discussions.original(
                    f.world, authorize(f.world, **self.where), found["discussion"]
                )
                self.assertIsNotNone(row)
            body = ""
            while len(body) < found["size"]:
                more = self.api("detail", kind, ref=found["ref"], offset=len(body))
                body += more["text"]
            self.assertEqual(body, "前" * 9191 + "要找的原话" + "后" * 4213)
            self.assertTrue(
                all(
                    not r["discussion"] for r in self.api("messages", kind)["rows"][-2:]
                )
            )
            self.api("detail", kind, ref=found["ref"], offset=-1, expect=400)
            self.api("messages", kind, day="2001-02-29", expect=400)
            self.assertEqual(self.api("messages", kind, day="2025-01-01")["rows"], [])

    def test_alias_collision_does_not_join_member_profile(self):
        f = self.f
        f.add("real", "本人正在准备签到")
        f.add("other", "同名的另一个人", sender="wxid_alice_2")
        f.add("nick", "只记录了昵称", sender="小禾")
        f.add("absent", "无发言者", sender="")
        f.add("old", "改名前的话")
        f.sql("UPDATE messages SET speaker='以前的昵称' WHERE uid='old'")
        f.world.execute(
            "UPDATE group_members SET group_profile_summary='仅本人可见的归属标记'"
        )
        rows = self.api("members", "recent")["rows"]
        self.assertEqual(len(rows), 4)
        real = next(r for r in rows if r["tag"] == "verified")
        self.assertTrue(real["shared"])
        self.assertEqual(real["count"], 2)
        self.assertEqual(real["name"], "A崽")
        self.assertCountEqual(real["aliases"], ["以前的昵称", "小禾"])
        chosen = self.api("member", "recent", actor=real["actor"])
        self.assertIn("归属标记", chosen["info"]["local"])
        self.assertEqual(
            [m["text"] for m in chosen["messages"]], ["本人正在准备签到", "改名前的话"]
        )
        for row in rows:
            if row["tag"] == "unknown":
                self.assertFalse(row["actor"])
            elif row["tag"] != "verified":
                other = self.api("member", "recent", actor=row["actor"])
                self.assertNotIn("local", other["info"])
                self.assertEqual(
                    len(self.api("messages", "recent", actor=row["actor"])["rows"]), 1
                )
        self.assertNotIn("同名的另一个人", str(chosen))

    def test_ref_bound_to_scope_source_content_and_actor(self):
        f = self.f
        f.add("edit", "内容 test 18612345678")
        row = self.api("messages", "recent")["rows"][0]
        self.assertNotIn("18612345678", str(row))
        self.api("detail", ref=row["ref"], expect=409)
        f.sql("UPDATE messages SET content='已改写' WHERE uid='edit'")
        self.api("detail", "recent", ref=row["ref"], expect=409)
        f.world.execute("UPDATE account_groups SET version=version+1")
        self.api("member", "recent", actor=row["actor"], expect=404)
        f.world.execute("UPDATE account_groups SET state='inactive'")
        self.api("messages", "recent", expect=403)

    def test_filters_and_get_are_read_only(self):
        self.assertTrue(self.api("open")["recent"])
        self.assertEqual(
            self.client.post("/api/rooms/members", json=self.where).status_code, 403
        )
        self.api("messages", "any", expect=400)
        self.api("detail", ref="bad", expect=400)
        self.api("messages", "recent", path="source.db", expect=400)
        self.api("messages", query="too" * 100, expect=400)
        self.api("member", actor="0" * 64, expect=404)
        self.api("messages", direction="newer", expect=400)
        self.assertFalse(worklog.location(self.f.path).exists())


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    raise SystemExit(bool(bad))
