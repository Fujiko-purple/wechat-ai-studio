"""知识可视化原型的只读边界。使用进程内 TestClient 和临时目录，无真实库、服务或模型。"""

from __future__ import annotations

import re
import sqlite3
import sys
import tempfile
import traceback
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_app import (
    CSRF_COOKIE,
    CSRF_HEADER,
    _confined_client,
    _seed_index,
    _seed_world,
    db,
)
from wxbot_studio.llm.providers import OpenAICompatClient

DEMO = "/views/demo"
SCRIPTS = {
    "atlas-data.js",
    "atlas.js",
    "atlas-map.js",
    "atlas-topics.js",
    "atlas-flow.js",
}
STYLES = {"atlas.css", "atlas-topics.css", "atlas-flow.css"}


class Page(HTMLParser):
    """解析页面公开界面，不依赖模板缩进、CSS 类名或 JavaScript 的实现细节。"""

    def __init__(self, response):
        super().__init__()
        assert response.status_code == 200, response.status_code
        assert response.headers["content-type"].startswith("text/html")
        self.links = []
        self.scripts = []
        self.styles = []
        self.labels = []
        self.ids = set()
        self.active_script = False
        self.modes = {}
        self.mode = None
        self.feed(response.text)
        self.close()

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        assert tag != "style" and "style" not in values
        assert not any(name.startswith("on") for name in values)
        if values.get("id") and tag != "use":
            assert values["id"] not in self.ids, "重复的 DOM 标识会使查找或事件绑定失效"
            self.ids.add(values["id"])
        if values.get("aria-label"):
            self.labels.append(values["aria-label"])
        if tag == "a":
            self.links.append(values.get("href", ""))
            self.mode = values.get("data-mode")
            if self.mode:
                assert self.mode not in self.modes
                assert values.get("href") == "#" + self.mode
                self.modes[self.mode] = values.get("aria-label", "")
        if tag == "script":
            assert values.get("src"), "不应在页面中内嵌脚本"
            self.scripts.append(values["src"])
            self.active_script = True
        if tag == "link" and "stylesheet" in values.get("rel", "").split():
            self.styles.append(values["href"])

    def handle_data(self, text):
        if self.active_script:
            assert not text.strip()
        elif text.strip():
            self.labels.append(text.strip())
            if self.mode:
                self.modes[self.mode] += text.strip()

    def handle_endtag(self, tag):
        if tag == "a":
            self.mode = None
        if tag == "script":
            self.active_script = False


def test_demo_is_linked_and_independent_of_datastores_and_models():
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        with (
            patch.object(
                sqlite3, "connect", side_effect=AssertionError("演示不应连接数据库")
            ) as connect,
            patch.object(
                OpenAICompatClient,
                "complete",
                side_effect=AssertionError("演示不应调用模型"),
            ) as llm,
            _confined_client(root) as client,
        ):
            assert DEMO in Page(client.get("/views")).links
            demo = Page(client.get(DEMO))
            assert "/views" in demo.links and "示例数据" in "".join(demo.labels)
            for key, label in (
                ("map", "关系星图"),
                ("topics", "主题分区"),
                ("flow", "整理脉络"),
            ):
                assert label in demo.modes[key], key
            connect.assert_not_called()
            llm.assert_not_called()
        assert not list(root.iterdir()), "预览不应创建世界库、索引、治理日志或视图设置"


def test_demo_assets_are_local_versioned_and_csp_safe():
    with tempfile.TemporaryDirectory() as folder:
        with _confined_client(Path(folder)) as client:
            response = client.get(DEMO)
            page = Page(response)
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["x-frame-options"] == "DENY"
            csp = {
                part.strip()
                for part in response.headers["content-security-policy"].split(";")
            }
            assert {
                "default-src 'self'",
                "script-src 'self'",
                "style-src 'self'",
                "connect-src 'self'",
            } <= csp
            for urls, expected, suffix in (
                (page.scripts, SCRIPTS, ".js"),
                (page.styles, STYLES, ".css"),
            ):
                names = []
                for url in urls:
                    asset = urlsplit(url)
                    assert (
                        not asset.scheme
                        and not asset.netloc
                        and asset.path.startswith("/static/")
                    ), url
                    assert asset.path.endswith(suffix) and re.fullmatch(
                        r"v=[a-f0-9]{12}", asset.query
                    ), url
                    names.append(asset.path.rsplit("/", 1)[-1])
                    result = client.get(url)
                    assert result.status_code == 200 and result.content.strip(), url
                    assert (
                        "javascript" if suffix == ".js" else "text/css"
                    ) in result.headers["content-type"]
                assert expected <= set(names), expected.difference(names)
                assert len(names) == len(set(names)), "同一资源不应重复加载"


def test_seeded_group_is_not_used_as_demo_data():
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        world, index = root / "world.db", root / "index.db"
        _seed_world(world)
        _seed_index(index)
        with closing(db.connect(world)) as conn:
            conn.execute("UPDATE works SET title='仅限本群的临时校验稿'")
            conn.execute("UPDATE messages SET content='隔离样本消息f1523c'")
        before = {path: path.read_bytes() for path in (world, index)}
        with _confined_client(root) as client:
            with patch.object(
                sqlite3,
                "connect",
                side_effect=AssertionError("禁止根据页面参数切换真实数据"),
            ) as op:
                response = client.get(
                    DEMO, params={"account": 3, "room": 2, "view": "works"}
                )
                page = Page(response)
                payloads = [
                    response.text,
                    *(client.get(url).text for url in page.scripts + page.styles),
                ]
                op.assert_not_called()
            for marker in (
                "仅限本群的临时校验稿",
                "隔离样本消息f1523c",
                "90000001@chatroom",
                "wxid_bot",
            ):
                assert not any(marker in text for text in payloads), (
                    "页面或外部资源暴露运行库数据"
                )
        assert not (root / "world.db.govern.db").exists()
        assert all(path.read_bytes() == original for path, original in before.items())


def test_demo_obeys_authentication_and_has_no_write_action():
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        token = "atlas-demo-test-access"
        with _confined_client(root, token=token) as client:
            assert client.get(DEMO).status_code == 401
            assert client.get("/static/atlas-data.js").status_code == 401
            assert client.get(DEMO, params={"access_token": token}).status_code == 400
            auth = client.get(DEMO, headers={"X-Admin-Token": token})
            assert auth.status_code == 200 and token not in auth.text
        with _confined_client(root) as client:
            client.get(DEMO)
            headers = {
                "Origin": str(client.base_url).rstrip("/"),
                CSRF_HEADER: client.cookies[CSRF_COOKIE],
            }
            assert client.post(DEMO, headers=headers, json={}).status_code == 405
        assert not list(root.iterdir())


def main():
    tests = [
        (name, fn)
        for name, fn in sorted(globals().items())
        if name.startswith("test_") and callable(fn)
    ]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS " + name)
        except Exception:
            failed += 1
            print("FAIL " + name)
            traceback.print_exc()
    print(f"{len(tests) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
