"""Plain legacy assets: private descriptions win and interrupted imports resume safely."""

from io import BytesIO
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from PIL import Image

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"runtime"))
from runtime_fixture import Fixture
from wxbot_studio.core.config import Config
from wxbot_studio.admin import media_archive as imp
from wxbot_studio.admin import data_media
from wxbot_studio.ontology.media_assets import MediaError, MAX_BYTES


def image(color):
    output=BytesIO()
    Image.new("RGB",(2,2),color).save(output,format="PNG")
    return output.getvalue()


class MediaArchive(unittest.TestCase):
    def setUp(self):
        self.f=Fixture(self)
        self.cfg=Config(raw=self.f.cfg.raw,base_dir=self.f.path.parent/"studio")
        self.root=self.f.path.parent/"wechat-ai-bot-v3"
        self.private=self.root/"data/accounts/acct-1/stickers"
        self.shared=self.root/"stickers"
        for folder in (self.private,self.shared):
            (folder/"whale").mkdir(parents=True)
        self.put(self.private,"same.png",image("red"))
        self.put(self.shared,"copy.png",image("red"))
        self.put(self.shared,"extra.png",image("blue"))
        self.manifest(self.private,[dict(file="same.png",name="私有说明",count=7)])
        self.manifest(self.shared,[dict(file="copy.png",name="共享说明",count=1),dict(file="extra.png",name="额外素材")])

    def put(self,folder,name,data): (folder/"whale"/name).write_bytes(data)
    def manifest(self,folder,rows): (folder/"whale.json").write_text(json.dumps(rows),encoding="utf-8")
    def plan(self): return imp.inspect(self.cfg,self.f.scope["account"])
    def apply(self): return imp.apply(self.cfg,self.f.scope["account"],self.plan().expected)

    def test_dry_private_priority_dedup_and_repeat_preserve_metadata(self):
        plan=self.plan()
        self.assertEqual(plan.report["new"],2)
        self.assertEqual(plan.report["sources"][2]["repeated"],1)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM media_assets").fetchone()[0],0)
        result=self.apply()
        self.assertEqual(result["imported"],2)
        self.assertEqual(result["failed"],0)
        private=self.f.world.execute("SELECT name,legacy_count FROM media_assets WHERE name='私有说明'").fetchone()
        self.assertEqual(tuple(private),("私有说明",7))
        self.assertEqual(self.plan().report["already_imported"],2)
        self.assertEqual(self.apply()["duplicates"],2)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM media_assets").fetchone()[0],2)

    def test_changed_bytes_require_new_review_even_if_filename_unchanged(self):
        plan=self.plan()
        self.put(self.private,"same.png",image("green"))
        with self.assertRaises(MediaError):
            imp.apply(self.cfg,self.f.scope["account"],plan.expected)
        self.assertEqual(self.f.world.execute("SELECT count(*) FROM media_assets").fetchone()[0],0)

    def test_broken_and_missing_images_report_partial_import_without_claiming_complete(self):
        self.put(self.private,"broken.png",b"not a valid image")
        self.manifest(self.private,[dict(file="same.png",name="私有说明"),dict(file="broken.png"),dict(file="missing.png")])
        result=self.apply()
        self.assertEqual(result["failed"],1)
        self.assertEqual(result["missing"],1)
        self.assertEqual(result["imported"],2)
        self.assertFalse(result["complete"])
        self.assertEqual(result["exclusions"]["counts"]["not_found"],1)
        self.assertEqual(len(result["failures"]),1)
        self.assertIn("损坏",result["failures"][0]["error"])

    def test_oversized_files_have_a_distinct_reason_and_are_not_read(self):
        for folder in (self.private,self.shared):
            with (folder/"whale"/"large.gif").open("wb") as stream:
                stream.truncate(MAX_BYTES+1)
        self.manifest(self.private,[dict(file="same.png"),dict(file="large.gif"),dict(file="missing.png")])
        self.manifest(self.shared,[dict(file="extra.png"),dict(file="large.gif")])
        original=Path.read_bytes
        def read(path):
            if path.name=="large.gif":
                raise AssertionError("oversized file must be excluded using metadata only")
            return original(path)
        with patch.object(Path,"read_bytes",read):
            plan=self.plan()
            self.assertEqual(plan.report["missing"],3)  # Backward-compatible excluded total.
            self.assertEqual(plan.report["exclusions"]["counts"]["too_large"],2)
            self.assertEqual(plan.report["exclusions"]["counts"]["not_found"],1)
            self.assertEqual(plan.report["exclusions"]["counting"],"source_entries")
            owner=self.f.scope["account"]
            self.assertEqual(data_media.legacy(self.cfg,self.f.world,owner,"account")[1],2)
            preview=data_media.dispatch(self.cfg,"legacy",dict(account=owner,source="account"))
            self.assertEqual(preview["exclusions"]["counts"]["too_large"],1)
            self.assertIn("超过 8 MiB",next(r["message"] for r in preview["exclusions"]["items"] if r["reason"]=="too_large"))
            applied=imp.apply(self.cfg,owner,plan.expected)
            self.assertEqual(applied["imported"],2)
            self.assertEqual(applied["failed"],0)
            self.assertFalse(applied["complete"])

    def test_later_read_failure_keeps_source_specific_diagnostics(self):
        original=Path.read_bytes
        def read(path):
            if path==self.private/"whale"/"same.png":
                raise PermissionError("private filesystem message")
            return original(path)
        with patch.object(Path,"read_bytes",read):
            report=self.plan().report
        self.assertEqual(report["missing"],1)
        self.assertEqual(report["exclusions"]["counts"]["unreadable"],1)
        self.assertEqual(report["exclusions"]["items"][0]["source"],"account")
        self.assertNotIn("private filesystem message",str(report))

    def test_unknown_account_refuses_before_read_or_import(self):
        with self.assertRaises(ValueError): imp.inspect(self.cfg,99999)


if __name__ == "__main__":
    unittest.main()
