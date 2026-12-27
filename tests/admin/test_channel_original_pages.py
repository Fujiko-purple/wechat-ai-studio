"""Local channel and original-archive pages keep scope and non-sending defaults."""

from contextlib import closing
from dataclasses import replace
from html.parser import HTMLParser
from pathlib import Path
import re
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_studio import fixture
from fastapi.testclient import TestClient
from wxbot_studio.admin.app import create_app
from wxbot_studio.core.config import deep_merge
from wxbot_studio.storage import db


class Elements(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.elements=[]
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


class ConsolePages(unittest.TestCase):
    def setUp(self):
        self.tmp, old, _ = fixture()
        cfg=old.app.state.cfg
        old.close()
        self.base="http://127.0.0.1:"+str(cfg.get("admin.port"))
        cfg=replace(cfg,raw=deep_merge(cfg.raw,dict(admin=dict(show_examples=False))))
        self.client=TestClient(create_app(cfg),base_url=self.base)
        self.addCleanup(self.client.close)

    def test_channel_page_defaults_to_receive_and_requires_scope_confirmation(self):
        page=self.client.get("/channels")
        self.assertEqual(page.status_code,200)
        parsed=Elements(page.text)
        radios=[a for tag,a in parsed.elements if tag=="input" and a.get("name")=="mode"]
        self.assertEqual([a["value"] for a in radios if "checked" in a],["receive"])
        advanced=next(a for tag,a in parsed.elements if a.get("id")=="ch-advanced")
        self.assertNotIn("open",advanced)
        self.assertIn("本地禁发",page.text)
        self.assertIn("不会自动登录微信",page.text)
        self.assertIn('id="scope"',page.text)
        self.assertEqual(self.client.post("/api/channels/start",json={}).status_code,403)
        self.assertEqual(self.client.get("/static/channels.js").status_code,200)

    def test_original_page_opens_current_archive_without_writing_or_showing_samples(self):
        with closing(db.connect(self.tmp/"world.db")) as world:
            before=world.execute("PRAGMA data_version").fetchone()[0]
            response=self.client.get("/originals")
            self.assertEqual(response.status_code,200)
            self.assertIn("核对导入时的原文与分类。正式知识以审核结果为准。",response.text)
            self.assertNotIn("/examples/context",response.text)
            self.assertIn('aria-label="原库分类"',response.text)
            csrf=re.search(r'name="csrf-token" content="([^"]+)"',response.text)[1]
            headers={"origin":self.base,"x-csrf-token":csrf}
            listing=self.client.post("/api/originals/list",json=dict(account=3,room=2,query="",category="",page=1),headers=headers)
            self.assertEqual(listing.status_code,200,listing.text)
            self.assertEqual(listing.json()["rows"],[])
            self.assertEqual(world.execute("PRAGMA data_version").fetchone()[0],before)


if __name__ == "__main__":
    unittest.main()
