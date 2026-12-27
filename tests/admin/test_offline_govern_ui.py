"""The manual-only UI must expose archive and review, never live controls."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(Path(__file__).parent)]
from fastapi.testclient import TestClient
from test_admin_app import _config, _seed_index, _seed_world
from wxbot_studio.admin.app import create_app


class OfflineWorkspaceUI(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="studio-offline-ui-")
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        _seed_world(root / "world.db")
        _seed_index(root / "index.db", synced_seq=0)
        self.cfg = _config(root)
        self.client = self.open_client(offline=True)

    def open_client(self, *, offline):
        client = TestClient(create_app(self.cfg, offline_govern=offline), base_url="http://127.0.0.1:8889")
        self.addCleanup(client.close)
        return client

    def test_archive_switch_and_manual_handoff_remain_accessible(self):
        html = self.client.get("/rooms?source=recent").text
        for entry in ('id="scope"', 'data-rooms="messages"', 'data-rooms="members"',
                      'id="ro-origin" value="archive"', 'id="ro-govern"', 'href="/govern"'):
            self.assertIn(entry, html)
        for entry in ('value="recent"', 'id="ro-policy"', 'id="ro-delta"', 'href="/channels"',
                      'href="/rehearsal"', 'href="/rooms/daily"', 'href="/rooms/memo"',
                      'href="/rooms/games"'):
            self.assertNotIn(entry, html)
        self.assertIn('id="gov-model"', self.client.get("/govern").text)

    def test_offline_branding_and_actions_are_consistent_across_pages(self):
        for path in ("/studio", "/rooms", "/govern", "/views", "/views/map", "/ops", "/unlock"):
            with self.subTest(path=path):
                page = self.client.get(path)
                self.assertEqual(page.status_code, 200)
                self.assertIn("离线治理", page.text)
                self.assertNotIn("示例助手 Studio", page.text)
                for link in ('href="/assistant', 'href="/media', 'href="/internal',
                             'href="/rehearsal', 'href="/channels', 'src="/static/topic-turn.js'):
                    self.assertNotIn(link, page.text)
        self.assertIn('src="/static/discussions.js', self.client.get("/studio").text)

    def test_interactive_console_keeps_its_controls(self):
        client = self.open_client(offline=False)
        html = client.get("/rooms").text
        for entry in ('id="ro-policy"', 'value="recent"', 'href="/channels"', 'href="/rehearsal"'):
            self.assertIn(entry, html)
        self.assertNotIn('data-offline-govern="true"', html)
        self.assertIn('src="/static/topic-turn.js', client.get("/studio").text)


if __name__ == "__main__":
    unittest.main()
