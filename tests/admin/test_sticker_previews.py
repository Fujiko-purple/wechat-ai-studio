"""Only synthetic archives and generated, plainly readable images."""
from dataclasses import replace
from io import BytesIO
import json
from pathlib import Path
import sys
import unittest

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from runtime_fixture import Fixture
from wxbot_studio.admin import data_rooms, sticker_previews
from wxbot_studio.ontology import media_assets


def image(color):
    target = BytesIO()
    Image.new("RGB", (3, 3), color).save(target, "PNG")
    return target.getvalue()


class StickerPreview(unittest.TestCase):
    def setUp(self):
        f = self.f = Fixture(self)
        self.root = f.path.parent / "sample-archive"
        self.private = self.root / "data/accounts/acct-1/stickers"
        self.label = "a" * 32 + ".png"
        self.marker = "[表情:鼓掌] " + self.label
        self.file(self.private, image("red"))
        account = dict(id="acct-1", subject_id="wxid_bot", display_name="示例助手",
                       enabled=True, groups=[dict(id="101@chatroom", label="合成班级")])
        (self.root / "data/accounts.json").write_text(json.dumps({"accounts": {"acct-1":account}}), encoding="utf8")
        self.cfg = replace(f.cfg, raw=dict(f.cfg.raw, archive_sync=dict(
            kind="archive", enabled=True, sticker_previews=True, archive_root=str(self.root))))
        self.asset = media_assets.add(f.world, f.target.account, image("red"), dict(
            name="掌声", kind="sticker", block="self", enabled=True, tags=[], description="",
        ), origin="v3")["id"]
        for i, (sender, own, content) in enumerate((
                ("wxid_bot", 1, self.marker), ("wxid_bot", 0, self.marker),
                ("wxid_other", 1, self.marker), ("wxid_bot", 1, self.marker + " 其他内容"),
                ("wxid_bot", 1, "[表情:鼓掌] ../" + self.label))):
            f.add(f"bot:{f.target.group_key}:{f.clock}:{i}", content, sender=sender, own=own)
        f.add("user-text", self.marker, sender="wxid_bot", own=1)
        f.begin()
        f.poll()

    def file(self, folder, data):
        (folder / "whale").mkdir(parents=True)
        (folder / "whale" / self.label).write_bytes(data)
        (folder / "whale.json").write_text(json.dumps([dict(file=self.label)]), encoding="utf8")

    def read(self):
        target = self.f.target
        rows = data_rooms.dispatch(self.cfg, "messages", dict(
            account=target.account, room=target.room, source="archive"))["rows"]
        return [row["image_url"] for row in rows if row["image_url"]]

    def test_matching_original_and_scope_without_writes_to_world(self):
        f = self.f
        self.assertFalse(self.read())
        before = f.world.total_changes
        self.assertEqual(sticker_previews.build(self.cfg), dict(verified=1, omitted=0))
        self.assertEqual(self.read(), [f"/api/media/{f.target.account}/{self.asset}/image"])
        text = (f.path.parent / "sticker-previews.json").read_text(encoding="utf8")
        for value in (self.label, self.asset, "wxid_bot", "鼓掌"):
            self.assertNotIn(value, text)
        self.assertEqual(f.world.total_changes, before)
        self.assertFalse(f.world.execute("SELECT 1 FROM media_message_refs").fetchone())
        f.world.execute("UPDATE media_assets SET enabled=0")
        self.assertFalse(self.read())
        f.world.execute("UPDATE media_assets SET enabled=1,block='group'")
        self.assertFalse(self.read())

    def test_explicit_binding_wins_even_if_it_was_disabled(self):
        f = self.f
        owner, room = f.target.account, f.target.room
        sticker_previews.build(self.cfg)
        self.assertEqual(len(self.read()), 1)
        uid = f.world.execute(
            "SELECT msg_uid FROM messages WHERE source_local_id LIKE 'bot:%:0'"
        ).fetchone()[0]
        manual = media_assets.add(f.world, owner, image("blue"), dict(
            name="核对后的素材", kind="image", block="group", enabled=True, tags=[], description="",
        ))["id"]
        media_assets.bind_message(f.world, owner, room, uid, manual)
        self.assertEqual(self.read(), [f"/api/media/{owner}/{manual}/image"])
        f.world.execute("UPDATE media_assets SET enabled=0 WHERE id=?", (manual,))
        self.assertFalse(self.read())

    def test_mismatch_collision_and_bad_catalog_never_override_text(self):
        self.file(self.root / "stickers", image("blue"))
        self.assertEqual(sticker_previews.build(self.cfg), dict(verified=0, omitted=1))
        self.assertFalse(self.read())
        path = self.f.path.parent / "sticker-previews.json"
        path.write_text("unrelated", encoding="utf8")
        self.assertFalse(self.read())
        with self.assertRaises(ValueError):
            sticker_previews.build(self.cfg)
        self.assertEqual(path.read_text(encoding="utf8"), "unrelated")

    def test_previews_require_opt_in_and_registered_subject(self):
        self.cfg.raw["archive_sync"]["sticker_previews"] = False
        with self.assertRaises(ValueError):
            sticker_previews.build(self.cfg)
        self.cfg.raw["archive_sync"]["sticker_previews"] = True
        self.f.world.execute("UPDATE accounts SET subject_wxid='wxid_other'")
        self.assertEqual(sticker_previews.build(self.cfg)["verified"], 0)


if __name__ == "__main__":
    unittest.main()
