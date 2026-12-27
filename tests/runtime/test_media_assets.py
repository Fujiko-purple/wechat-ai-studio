import json
import unittest
from io import BytesIO
from dataclasses import replace
from pathlib import Path
from PIL import Image
from runtime_fixture import Fixture
from wxbot_studio.ontology import media_assets as media
from wxbot_studio.storage import schema_media, worklog
from wxbot_studio.context.media_context import prepare
from wxbot_studio.admin import data_media


def picture(color="blue", format="PNG"):
    buffer=BytesIO()
    Image.new("RGB", (16, 12), color).save(buffer, format=format)
    return buffer.getvalue()


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.f=Fixture(self)
        self.world=self.f.world
        self.owner=self.f.target.account
        if not worklog.exists(self.world,"media_assets"):
            self.world.executescript(schema_media.DDL)
        self.value=dict(name="测试素材", tags=["收到"], description="已收到", enabled=True, kind="sticker", block="self")

    def add(self, color="blue", **changes):
        return media.add(self.world,self.owner,picture(color),dict(self.value,**changes))["id"]

    def test_validate_actual_images_and_preserve_animation_metadata(self):
        for format,mime in [("PNG","image/png"),("JPEG","image/jpeg"),("GIF","image/gif"),("WEBP","image/webp")]:
            self.assertEqual(media.inspect(picture(format=format))["mime"],mime)
        with self.assertRaises(media.MediaError):media.inspect(b"\x89PNG\r\n\x1a\n")
        with self.assertRaises(media.MediaError):media.inspect(b"<svg><script>alert(1)</script></svg>")
        with self.assertRaises(media.MediaError):media.inspect(b"x"*(media.MAX_BYTES+1))

    def test_import_is_idempotent_and_does_not_overwrite_edits(self):
        uid=self.add()
        media.update(self.world,self.owner,uid,1,dict(self.value,name="人工改名",enabled=False))
        result=media.add(self.world,self.owner,picture(),self.value)
        self.assertTrue(result["duplicate"])
        self.assertEqual(media.asset(self.world,self.owner,uid)["name"],"人工改名")
        self.assertEqual(media.asset(self.world,self.owner,uid)["enabled"],0)

    def test_other_account_cannot_read_modify_or_simulate_asset(self):
        uid=self.add()
        other=self.world.execute("SELECT scope_id FROM accounts WHERE scope_id<>? LIMIT 1",(self.owner,)).fetchone()
        if not other:
            self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','other-media','now')")
            other=(self.world.execute("SELECT last_insert_rowid()").fetchone()[0],)
            self.world.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,created_at,updated_at) VALUES(?,'other-media','wxid_media_other','另一个号','now','now')",other)
        with self.assertRaises(media.MediaError):media.asset(self.world,other[0],uid)
        with self.assertRaises(media.MediaError):media.update(self.world,other[0],uid,1,self.value)
        with self.assertRaises(media.MediaError):media.simulate(self.world,other[0],uid,"operation-001")

    def test_bulk_stale_selection_rolls_back_all_and_disabled_can_restore(self):
        first,second=self.add(),self.add("red")
        media.update(self.world,self.owner,second,1,dict(self.value,name="改变"))
        with self.assertRaises(media.MediaError):
            media.bulk(self.world,self.owner,[dict(id=first,version=1),dict(id=second,version=1)],False)
        self.assertTrue(media.asset(self.world,self.owner,first)["enabled"])
        media.bulk(self.world,self.owner,[dict(id=first,version=1)],False)
        media.bulk(self.world,self.owner,[dict(id=first,version=2)],True)
        self.assertTrue(media.asset(self.world,self.owner,first)["enabled"])

    def test_simulation_retry_is_idempotent_and_collection_is_not_sendable(self):
        uid=self.add()
        self.assertFalse(media.simulate(self.world,self.owner,uid,"operation-001")["repeated"])
        self.assertTrue(media.simulate(self.world,self.owner,uid,"operation-001")["repeated"])
        other=self.add("red",block="group")
        with self.assertRaises(media.MediaError):media.simulate(self.world,self.owner,other,"operation-002")
        rows=media.listing(self.world,self.owner)["rows"]
        self.assertEqual(sum(r["simulated"] for r in rows),1)
        self.assertEqual(sum(r["legacy_count"] for r in rows),0)

    def test_picture_window_and_explicit_reference_reject_future_and_other_sender(self):
        f=self.f
        f.begin()
        f.add("older", "[图片]",when=f.clock-10000)
        f.add("other", "[图片]",sender="wxid_bob",when=f.clock-5000)
        f.add("trigger","@示例助手 这张图是什么")
        f.add("future","[图片]")
        f.poll()
        rows={r["content"]:dict(r) for r in self.world.execute("SELECT * FROM messages")}
        allrows=list(self.world.execute("SELECT * FROM messages WHERE group_scope_id=? ORDER BY rowid",(f.target.room,)))
        pics=[dict(r) for r in allrows if r["content"]=="[图片]"]
        current=rows["@示例助手 这张图是什么"]
        for r,color in zip(pics,["red","green","blue"]):
            uid=self.add(color,kind="image")
            media.bind_message(self.world,self.owner,f.target.room,r["msg_uid"],uid)
        media.save_preferences(self.world,self.owner,0,dict(images_enabled=True,window_seconds=180,max_count=3))
        images,note=prepare(self.world,self.owner,f.target.room,current,vision=True)
        self.assertEqual(len(images),1)
        self.assertEqual(images[0]["msg_uid"],pics[0]["msg_uid"])
        self.assertTrue(images[0]["url"].startswith("data:image/jpeg;base64,"))
        import base64
        with Image.open(BytesIO(base64.b64decode(images[0]["url"].split(",", 1)[1]))) as decoded:
            self.assertEqual(decoded.size, (16, 12))
        images,_=prepare(self.world,self.owner,f.target.room,current,vision=True,quoted_uids=[pics[1]["msg_uid"]])
        self.assertEqual(len(images),2)
        self.assertEqual(images[0]["msg_uid"],pics[1]["msg_uid"])
        images,note=prepare(self.world,self.owner,f.target.room,current,vision=False)
        self.assertEqual(images,[])
        self.assertEqual(note["status"],"text_only")
        media.save_preferences(self.world,self.owner,1,dict(images_enabled=True,window_seconds=0,max_count=3))
        self.assertEqual(prepare(self.world,self.owner,f.target.room,current,vision=True)[0],[])

    def test_legacy_import_preserves_counts_skips_paths_and_detects_changed_preview(self):
        root=self.f.path.parent/"legacy-fixture"
        project=root/"wxbot-studio"
        project.mkdir(parents=True)
        legacy=root/"wechat-ai-bot-v3"/"stickers"
        (legacy/"whale").mkdir(parents=True)
        (legacy/"whale"/"a.png").write_bytes(picture())
        index=[dict(file="a.png",name="原来的表情名",tags=["高兴"],count=12),dict(file="../../private.png")]
        (legacy/"whale.json").write_text(json.dumps(index),encoding="utf-8")
        cfg=replace(self.f.cfg,base_dir=project)
        body=dict(account=self.owner,source="shared")
        result=data_media.dispatch(cfg,"legacy",body)
        self.assertEqual((len(result["rows"]),result["missing"]),(1,1))
        self.assertEqual(result["exclusions"]["counts"]["invalid_entry"],1)
        self.assertEqual(result["exclusions"]["counts"]["not_found"],0)
        self.assertEqual(result["rows"][0]["name"],"原来的表情名")
        selected=dict(body,ids=[result["rows"][0]["id"]],ticket=result["ticket"],confirm=True)
        self.assertEqual(data_media.dispatch(cfg,"import_legacy",selected)["imported"],1)
        self.assertEqual(data_media.dispatch(cfg,"import_legacy",selected)["duplicates"],1)
        self.assertEqual(media.listing(self.world,self.owner)["rows"][0]["legacy_count"],12)
        (legacy/"whale"/"a.png").write_bytes(picture("green"))
        with self.assertRaises(worklog.Conflict):data_media.dispatch(cfg,"import_legacy",selected)


    def test_http_upload_edit_preview_and_account_error(self):
        import re
        from fastapi.testclient import TestClient
        from wxbot_studio.admin.app import create_app
        from wxbot_studio.core.config import deep_merge
        cfg=replace(self.f.cfg,raw=deep_merge(self.f.cfg.raw,dict(admin=dict(host="127.0.0.1",port=8897))))
        with TestClient(create_app(cfg),base_url="http://127.0.0.1:8897") as client:
            page=client.get("/media")
            self.assertEqual(page.status_code,200)
            token=re.search(r'name="csrf-token" content="([^"]+)"',page.text)[1]
            headers={"x-csrf-token":token,"origin":"http://127.0.0.1:8897"}
            response=client.post("/api/media-upload",data=dict(account=self.owner,value=json.dumps(self.value)),
                files={"file":("image.svg",picture(),"image/svg+xml")},headers=headers)
            self.assertEqual(response.status_code,200,response.text)
            uid=response.json()["id"]
            image=client.get(f"/api/media/{self.owner}/{uid}/image")
            self.assertEqual(image.headers["content-type"],"image/png")
            self.assertEqual(image.content,picture())
            denied=client.get(f"/api/media/999/{uid}/image")
            self.assertEqual(denied.status_code,404)
            invalid=client.post("/api/media-upload",data=dict(account=self.owner,value=json.dumps(self.value)),
                files={"file":("image.png",b"<svg/>","image/png")},headers=headers)
            self.assertEqual(invalid.status_code,400)
            stale=client.post("/api/media/update",json=dict(account=self.owner,id=uid,version=0,value=self.value),headers=headers)
            self.assertEqual(stale.status_code,409)


if __name__=="__main__":unittest.main()
