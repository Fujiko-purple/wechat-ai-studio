"""tests.admin · 通用视图中的作品、旧书签与长文阅读。

覆盖母文档 §14.1 第一行「书架 = 作品、作者、章节树、全文查看」：
- 内置作品视图使用通用数据接口；带 q/type/section 的旧书签使用全库检索
- 0 章作品必须如实显示（历史数据现状，W9 才修）：不隐藏、不报错
- 详情页：头信息 + 章节树 + `?chapter=` 原地展开正文，按 2000 字分页并显示「第 N/M 页」
- 不存在 / 不是 work 的对象一律 404
- 列表页章节数与总字数由**一条**聚合 SQL 给出（禁 N+1）
- 只读：请求前后 world.db 字节不变

可直接运行：python tests/admin/test_bookshelf.py
"""
from __future__ import annotations

import hashlib
import re
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from wxbot_studio.admin import data_bookshelf  # noqa: E402
from wxbot_studio.admin.app import create_app  # noqa: E402
from wxbot_studio.admin.security import AdminSecurityPolicy, CSRF_COOKIE, CSRF_HEADER  # noqa: E402
from wxbot_studio.core.config import Config  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

NOW = "2026-12-10T00:00:00Z"


# ── 夹具 ──────────────────────────────────────────────────────────────────
def _config(tmp: Path, *, port: int = 8889) -> Config:
    """只指向临时目录的 Config；不依赖仓库里的 config.local.yaml。"""
    raw = {
        "app": {"name": "wxbot-studio-test", "environment": "test", "timezone": "Asia/Shanghai"},
        "paths": {
            "world_db": str(tmp / "world.db"),
            "index_db": str(tmp / "index.db"),
        },
        "admin": {
            "host": "127.0.0.1",
            "port": port,
            "access_token": "",
            "allowed_origins": ["http://127.0.0.1:" + str(port)],
        },
    }
    return Config(raw=raw, sources=(), base_dir=tmp)


def _add_object(conn, object_type: str, scope_id: int, status: str = "active") -> int:
    conn.execute(
        "INSERT INTO objects(object_type, scope_id, status, created_at, updated_at)"
        " VALUES(?, ?, ?, ?, ?)",
        (object_type, scope_id, status, NOW, NOW),
    )
    return int(conn.execute("SELECT MAX(id) FROM objects").fetchone()[0])


def _add_member(conn, scope_id: int, name: str) -> int:
    member_id = _add_object(conn, "member", scope_id)
    conn.execute(
        "INSERT INTO members(object_id, scope_id, scope_type, display_name)"
        " VALUES(?, ?, 'global', ?)",
        (member_id, scope_id, name),
    )
    return member_id


def _add_work(
    conn,
    scope_id: int,
    title: str,
    *,
    work_type: str = "other",
    author_id: int | None = None,
    status: str = "active",
    overview: str = "",
    worldview: str = "",
) -> int:
    work_id = _add_object(conn, "work", scope_id, status)
    conn.execute(
        "INSERT INTO works(object_id, scope_id, title, work_type, author_object_id,"
        " overview, worldview_summary) VALUES(?, ?, ?, ?, ?, ?, ?)",
        (work_id, scope_id, title, work_type, author_id, overview, worldview),
    )
    return work_id


def _add_chapter(conn, scope_id: int, work_id: int, order_no: float, title: str, content: str) -> int:
    chapter_id = _add_object(conn, "chapter", scope_id)
    conn.execute(
        "INSERT INTO chapters(object_id, scope_id, work_object_id, order_no, title, content, char_count)"
        " VALUES(?, ?, ?, ?, ?, ?, ?)",
        (chapter_id, scope_id, work_id, order_no, title, content, len(content)),
    )
    return chapter_id


def _seed_world(path: Path) -> dict:
    """真实数据形状的最小世界库：4 部作品（含 0 章 / archived / 作者为空）+ 2 章。"""
    conn = db.connect(path)
    try:
        schema_world.init(conn)
        scope_id = schema_world.ensure_global_scope(conn)
        for category, key in (("account","bot"), ("group","g1"), ("group","g2")):
            conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)", (category,key,NOW))
        conn.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,created_at,updated_at) "
                     "VALUES(2,'bot','wx_bot','测试账号',?,?)", (NOW,NOW))
        for group in (3,4):
            conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,created_at,updated_at) VALUES(?,?,?,?,?)",
                         (group, "wx" + str(group), "测试群", NOW, NOW))
        conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,updated_at) VALUES(2,3,?)", (NOW,))
        author_id = _add_member(conn, scope_id, "云帆真人")

        novel_id = _add_work(
            conn,
            scope_id,
            "《测试长篇》",
            work_type="novel",
            author_id=author_id,
            overview="第一段概览。\n第二段概览。",
            worldview="世界观：九州大陆，灵气复苏。",
        )
        chapter_one = _add_chapter(conn, scope_id, novel_id, 1, "第一章 起", "甲" * 2500)
        chapter_two = _add_chapter(conn, scope_id, novel_id, 2, "第二章 承", "乙" * 4500)

        empty_id = _add_work(conn, scope_id, "《无章节之书》", work_type="poem")
        archived_id = _add_work(conn, scope_id, "《归档旧作》", work_type="novel", status="archived")
        percent_id = _add_work(conn, scope_id, "《百分百%符号》", work_type="other")
        entity_id = _add_object(conn, "entity", scope_id)
        return {
            "scope_id": scope_id,
            "author_id": author_id,
            "novel_id": novel_id,
            "chapter_one": chapter_one,
            "chapter_two": chapter_two,
            "empty_id": empty_id,
            "archived_id": archived_id,
            "percent_id": percent_id,
            "entity_id": entity_id,
        }
    finally:
        conn.close()


def _fixture():
    """临时目录 + 世界库 + 一个 TestClient（不占端口，不起 uvicorn）。"""
    tmp = scratch_dir(prefix="wxbot-studio-bookshelf-")
    ids = _seed_world(tmp / "world.db")
    cfg = _config(tmp)
    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    client = TestClient(app, base_url="http://127.0.0.1:" + str(policy.port))
    return tmp, cfg, ids, client


def _row_containing(body: str, needle: str) -> str:
    """取包含作品或章名的链接，检查同一条目的信息。"""
    start = body.find(needle)
    assert start >= 0, "页面上找不到 " + needle
    row_start = body.rfind("<a ", 0, start)
    row_end = body.find("</a>", start)
    assert row_start >= 0 and row_end > 0, "找不到 " + needle + " 所在的链接"
    return body[row_start:row_end]


def _work_links(body: str) -> list[str]:
    """全库检索由知识条目进入详情，原文阅读在详情内打开。"""
    return re.findall(r'href="/wiki/(\d+)"', body)


def _view(client, **params):
    page = client.get("/views?view=works")
    assert page.status_code == 200
    headers = {"origin":"http://127.0.0.1:8889", CSRF_HEADER:client.cookies[CSRF_COOKIE]}
    return client.post("/api/views/read", headers=headers,
                       json={"account":2, "room":3, "key":"works", **params})


def _rows(client, **params):
    response = _view(client, **params)
    assert response.status_code == 200, response.text[:300]
    data = response.json()
    assert data["key"] == "works" and data["definition"]["match"]["kinds"] == ["work"]
    rows = [row for group in data["groups"] for row in group["rows"]]
    assert data["total"] == len(rows)
    return rows


def test_list_renders_one_row_per_visible_work():
    """旧入口只跳转。原始配置仍可通过通用 API 显示每部可见作品和阅读链接。"""
    tmp, cfg, ids, client = _fixture()
    old = client.get("/bookshelf", follow_redirects=False)
    assert old.status_code == 303 and old.headers["location"] == "/views?view=works"
    page = client.get("/bookshelf")
    assert page.status_code == 200 and "《测试长篇》" not in page.text
    assert 'id="v-key"' in page.text
    data = data_bookshelf.bookshelf(cfg)
    assert data["count"] == data["overview"]["works"] == 4
    assert {r["title"] for r in data["rows"]} == {"《测试长篇》", "《无章节之书》", "《归档旧作》", "《百分百%符号》"}
    rows = _rows(client)
    assert len(rows) == 3 and {r["id"] for r in rows} == {ids["novel_id"], ids["empty_id"], ids["percent_id"]}
    for row in rows:
        assert row["href"] == "/bookshelf/" + str(row["id"])
        assert row["title"] in client.get(row["href"]).text
    assert not (tmp / "world.db.govern.db").exists()


def test_dynamic_works_view_requires_authorized_group():
    tmp, _, ids, client = _fixture()
    conn = db.connect(tmp / "world.db")
    try:
        allowed = _add_work(conn, 3, "本群作品")
        _add_work(conn, 4, "别群作品")
    finally:
        conn.close()
    index = {r["id"]:r for r in _rows(client)}
    assert len(index) == 4 and index[allowed]["title"] == "本群作品"
    assert ids["archived_id"] not in index
    assert _view(client, room=4).status_code == 403
    assert client.post("/api/views/read", json={"account":2, "room":3, "key":"works"}).status_code == 403


def test_list_shows_type_author_chapter_and_char_totals():
    """作品视图中的作者、章节数和字数，与独立聚合一致。"""
    _tmp, cfg, ids, client = _fixture()
    data = data_bookshelf.bookshelf(cfg)
    novel = next(r for r in data["rows"] if r["object_id"] == ids["novel_id"])
    assert novel["work_type"] == "novel" and novel["status"] == "active"
    assert novel["author_name"] == "云帆真人" and novel["chapter_count"] == 2 and novel["char_total"] == 7000
    rows = _rows(client)
    assert rows[0]["id"] == ids["novel_id"]
    assert rows[0]["values"] == {"author":"云帆真人", "items":"2", "size":"7000"}
    assert next(r for r in rows if r["id"] == ids["empty_id"])["values"]["author"] == "—"


def test_zero_chapter_work_is_shown_as_zero_not_hidden():
    _tmp, cfg, ids, client = _fixture()
    empty = next(r for r in _rows(client) if r["id"] == ids["empty_id"])
    assert empty["values"]["items"] == "0" and empty["values"]["size"] == "0"
    singles = data_bookshelf.bookshelf(cfg, section="single")
    assert singles["count"] == singles["overview"]["zero_chapter"] == 3
    old = client.get("/bookshelf?section=single")
    assert old.status_code == 200
    assert set(_work_links(old.text)) == {str(ids[k]) for k in ("empty_id", "archived_id", "percent_id")}
    assert _work_links(client.get("/bookshelf?section=chapters").text) == [str(ids["novel_id"])]


def test_search_filters_by_title():
    """旧搜索书签保留作品过滤，视图也可检索所在章节的文本。"""
    _tmp, _, ids, client = _fixture()
    hit = client.get("/bookshelf", params={"q":"测试"})
    assert hit.status_code == 200 and "《测试长篇》" in hit.text
    assert _work_links(hit.text) == [str(ids["novel_id"])]
    assert "《无章节之书》" not in hit.text and "命中 1 条" in hit.text
    assert _rows(client, query="乙乙乙")[0]["id"] == ids["novel_id"]
    miss = client.get("/bookshelf", params={"q":"根本不存在的书名"})
    assert miss.status_code == 200 and "没有匹配的知识" in miss.text
    assert _rows(client, query="根本不存在的书名") == []


def test_search_treats_wildcards_as_literal():
    """旧书签、通用视图与原数据层三条路径都应按字面匹配。"""
    _tmp, cfg, ids, client = _fixture()
    for query in ("%", "_", "' OR 1=1 --"):
        expected = [ids["percent_id"]] if query == "%" else []
        old = client.get("/bookshelf", params={"q":query})
        assert old.status_code == 200
        assert _work_links(old.text) == [str(i) for i in expected]
        if not expected:
            assert "没有匹配的知识" in old.text
        assert [r["object_id"] for r in data_bookshelf.bookshelf(cfg, q=query)["rows"]] == expected
        assert [r["id"] for r in _rows(client, query=query)] == expected


def test_type_filter_uses_values_from_database():
    """旧 type 不限于预设类型，也支持和 section 组合使用。"""
    tmp, cfg, ids, client = _fixture()
    conn = db.connect(tmp / "world.db")
    try:
        oid = _add_work(conn, 3, "《合写台本》", work_type="群内独有体裁")
    finally:
        conn.close()
    data = data_bookshelf.bookshelf(cfg, work_type="poem")
    assert {item["work_type"] for item in data["types"]} == {"novel", "poem", "other", "群内独有体裁"}
    assert [r["object_id"] for r in data["rows"]] == [ids["empty_id"]]
    for kind, expected in [("poem", ids["empty_id"]), ("群内独有体裁",oid)]:
        result = client.get("/bookshelf", params={"type":kind})
        assert result.status_code == 200 and _work_links(result.text) == [str(expected)]
    assert _work_links(client.get("/bookshelf?type=novel&section=active").text) == [str(ids["novel_id"])]


def test_default_order_active_first_then_title():
    """默认排序：active 优先，其次按标题；archived 排在最后。"""
    tmp, _cfg, ids, _client = _fixture()
    conn = db.connect(tmp / "world.db", readonly=True)
    try:
        rows = data_bookshelf.list_works(conn)
    finally:
        conn.close()
    assert len(rows) == 4
    statuses = [row["status"] for row in rows]
    assert statuses == sorted(statuses, key=lambda s: 0 if s == "active" else 1), (
        "active 必须全部排在 archived 之前：" + str(statuses)
    )
    assert rows[-1]["object_id"] == ids["archived_id"]
    active_titles = [row["title"] for row in rows if row["status"] == "active"]
    assert active_titles == sorted(active_titles), "同状态内按标题升序：" + str(active_titles)


def test_archived_rows_are_labelled_in_full_library_and_not_in_live_view():
    _tmp, cfg, ids, client = _fixture()
    archived = client.get("/bookshelf?section=archived")
    assert _work_links(archived.text) == [str(ids["archived_id"])]
    assert "已归档" in _row_containing(archived.text, "《归档旧作》")
    assert "已归档" in client.get(f"/bookshelf/{ids['archived_id']}").text
    assert data_bookshelf.bookshelf(cfg)["overview"]["archived"] == 1
    assert not _rows(client, query="归档旧作")


def test_list_query_is_a_single_aggregate():
    """禁 N+1：列表页的章节数与总字数由一条聚合 SQL 算完（作品数不影响查询条数）。"""
    tmp, _cfg, _ids, _client = _fixture()
    conn = db.connect(tmp / "world.db", readonly=True)
    statements: list[str] = []
    try:
        conn.set_trace_callback(statements.append)
        rows = data_bookshelf.list_works(conn)
        conn.set_trace_callback(None)
    finally:
        conn.close()
    selects = [sql for sql in statements if sql.strip().lower().startswith("select")]
    assert len(selects) == 1, "列表页必须一条 SQL 出全部列，实际 " + str(len(selects)) + " 条：" + str(selects)
    assert "GROUP BY work_object_id" in selects[0], "章节数/字数要由派生表聚合而来"
    novel_row = [row for row in rows if row["chapter_count"] == 2][0]
    assert novel_row["char_total"] == 7000, "聚合字数应为 7000，实际：" + str(novel_row)
    assert novel_row["author_name"] == "云帆真人"


# ── 详情页 ────────────────────────────────────────────────────────────────
def test_detail_renders_header_overview_and_chapter_tree():
    """详情页：头信息 + overview + worldview + 章节树（序号/标题/字数）。"""
    _tmp, _cfg, ids, client = _fixture()
    response = client.get("/bookshelf/" + str(ids["novel_id"]))
    assert response.status_code == 200, response.text[:300]
    body = response.text
    assert "《测试长篇》" in body
    assert "novel" in body
    assert "云帆真人" in body
    assert "第一段概览。" in body and "第二段概览。" in body, "overview 应按段落展开"
    assert "九州大陆" in body, "worldview_summary 要显示"
    assert "第一章 起" in body and "第二章 承" in body, "章节树要列出章节"
    assert "2,500" in body and "4,500" in body, "章节树要显示字数"
    assert "这部作品还没有章节对象" not in body


def test_detail_chapter_tree_is_ordered_by_order_no():
    """章节树按 order_no 升序，序号显示为整数（REAL 1.0 -> 1）。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/bookshelf/" + str(ids["novel_id"])).text
    first = body.find("第一章 起")
    second = body.find("第二章 承")
    assert 0 < first < second, "order_no 小的章节要排在前面"
    row = _row_containing(body, "第一章 起")
    assert ">1<" in row, "序号列应显示 1 而不是 1.0：" + row


def test_detail_without_chapters_has_explicit_empty_state():
    """没有章节时如实说明，避免提供无效阅读入口。"""
    _tmp, _cfg, ids, client = _fixture()
    response = client.get("/bookshelf/" + str(ids["empty_id"]))
    assert response.status_code == 200
    assert "这部作品还没有章节" in response.text
    assert "开始阅读" not in response.text
    assert "0 章" in response.text


def test_chapter_content_is_paginated_at_2000_chars():
    """单章正文按 2000 字分段：4500 字 -> 3 页，页面显示「第 N/M 页」。"""
    tmp, cfg, ids, client = _fixture()
    conn = db.connect(tmp / "world.db", readonly=True)
    try:
        first = data_bookshelf.chapter_slice(conn, ids["novel_id"], ids["chapter_two"], 1)
        last = data_bookshelf.chapter_slice(conn, ids["novel_id"], ids["chapter_two"], 3)
    finally:
        conn.close()
    assert first is not None and last is not None
    assert first["total_chars"] == 4500
    assert first["pages"] == 3, "4500 字 / 2000 应分成 3 页"
    assert len(first["body"]) == 2000, "第 1 页正好 2000 字"
    assert len(last["body"]) == 500, "第 3 页剩 500 字"

    page_one = client.get(
        "/bookshelf/" + str(ids["novel_id"]), params={"chapter": ids["chapter_two"]}
    )
    assert page_one.status_code == 200
    assert "第 1/3 页" in page_one.text, "页面要显示「第 N/M 页」"
    assert "下一页 →" in page_one.text
    assert "上一页" not in page_one.text, "第一页不该有上一页"
    expected_next = (
        'href="/bookshelf/'
        + str(ids["novel_id"])
        + "?chapter="
        + str(ids["chapter_two"])
        + '&amp;page=2"'
    )
    assert expected_next in page_one.text, "下一页链接应带上 chapter 与 page：" + expected_next

    page_three = client.get(
        "/bookshelf/" + str(ids["novel_id"]),
        params={"chapter": ids["chapter_two"], "page": 3},
    )
    assert "第 3/3 页" in page_three.text
    assert "上一页" in page_three.text
    assert "下一页 →" not in page_three.text, "最后一页不该有下一页"
    assert "乙" * 500 in page_three.text


def test_chapter_page_out_of_range_is_clamped():
    """?page= 越界贴到最后一页，不报错也不空白。"""
    _tmp, _cfg, ids, client = _fixture()
    response = client.get(
        "/bookshelf/" + str(ids["novel_id"]),
        params={"chapter": ids["chapter_two"], "page": 99},
    )
    assert response.status_code == 200
    assert "第 3/3 页" in response.text, "越界页码应贴到最后一页"


def test_detail_404_for_missing_and_non_work_objects():
    """object_id 不存在或不是 work -> 404（统一错误页，不是 500）。"""
    _tmp, _cfg, ids, client = _fixture()
    missing = client.get("/bookshelf/999999")
    assert missing.status_code == 404, missing.text[:200]
    assert "作品不存在" in missing.text

    entity = client.get("/bookshelf/" + str(ids["entity_id"]))
    assert entity.status_code == 404, "entity 对象不该被当成作品打开"

    bad = client.get("/bookshelf/not-a-number")
    assert bad.status_code == 404, "非数字 object_id 也要 404，而不是 422 白屏"


def test_chapter_of_another_work_is_404():
    """章节不属于这部作品时 404（不能把别处的正文塞进来）。"""
    _tmp, _cfg, ids, client = _fixture()
    response = client.get(
        "/bookshelf/" + str(ids["empty_id"]), params={"chapter": ids["chapter_one"]}
    )
    assert response.status_code == 404, response.text[:200]
    assert "不属于作品" in response.text


def test_missing_database_shows_error_instead_of_500():
    """库还没建时页面照开，把原因写清楚。"""
    tmp = scratch_dir(prefix="wxbot-studio-bookshelf-empty-")
    cfg = _config(tmp)
    policy = AdminSecurityPolicy.from_config(cfg)
    client = TestClient(create_app(cfg, policy=policy), base_url="http://127.0.0.1:" + str(policy.port))
    for path in ("/bookshelf/1", "/bookshelf?q=测试"):
        response = client.get(path)
        assert response.status_code == 200, response.text[:300]
        assert "库文件不存在" in response.text and "读取失败" in response.text
    assert _view(client).status_code == 503


def test_page_is_csp_safe_and_nav_links_the_page():
    """视图入口与阅读页均只加载预期脚本，不再出现独立的书架导航。"""
    _tmp, _cfg, ids, client = _fixture()
    for path, script in (("/bookshelf","views"), ("/views","views"), ("/bookshelf/" + str(ids["novel_id"]), "library")):
        response = client.get(path)
        assert response.status_code == 200
        body = response.text
        assert 'style="' not in body and " onclick=" not in body and " onload=" not in body
        expected = ["admin.js", script + ".js"]
        if script == "views":
            expected[1:1] = ["knowledge-watch.js", "view-checks.js", "topic-run.js", "topic-flow.js",
                             "suggestions.js", "knowledge-relations.js", "knowledge-library.js"]
            expected.append("classifications.js")
            assert "/static/suggestions.css" in body and 'id="v-ideas"' in body
            assert "/static/knowledge-library.css" in body and "/static/library.css" not in body
            assert "/static/knowledge-relations.css" in body
        else:
            assert "/static/knowledge-library.css" not in body
            assert "/static/knowledge-relations.css" not in body
        assert re.findall(r'<script src="/static/([^"?]+)[?]v=[a-f0-9]{12}"', body) == expected
        assert body.count("<script") == len(expected) and f"/static/{script}.css" in body
        assert 'class="nav-link is-active" href="/views" aria-current="page"' in body
        assert 'href="/bookshelf"' not in body.split("</nav>")[0]


def test_author_search_reader_neighbors_and_retrieval_links():
    _, _, ids, client = _fixture()
    result = client.get("/bookshelf", params={"q": "云帆真人", "section": "chapters"})
    assert _work_links(result.text) == [str(ids["novel_id"])]
    assert [r["id"] for r in _rows(client, query="云帆真人")] == [ids["novel_id"]]
    path = "/bookshelf/" + str(ids["novel_id"])
    first, second = ids["chapter_one"], ids["chapter_two"]
    body = client.get(path, params={"chapter": second}).text
    assert f'rel="prev" href="{path}?chapter={first}&amp;page=2"' in body
    assert f'href="/govern?intent=probe&amp;object={second}"' in body
    assert f'href="/studio#lab/object/{second}"' in body and f'href="/lineage/{second}"' in body
    body = client.get(path, params={"chapter": first, "page": 2}).text
    assert f'rel="next" href="{path}?chapter={second}"' in body


def test_chapter_plain_text_search_exact_position_and_version():
    """知识库正文搜索只传数字位置。跨页、换行、表情和 HTML 仍按原文位置定位。"""
    from html import unescape
    tmp, _, ids, client = _fixture()
    raw = "🌙\r\n" + "甲" * 1995 + "原话<开头>\n下一段。"
    chapter_id = ids["chapter_one"]
    conn = db.connect(tmp / "world.db")
    try:
        conn.execute("UPDATE chapters SET content=? WHERE object_id=?", (raw, chapter_id))
        page = client.get("/wiki", params={"q": "原话<开头>"}).text
        path = unescape(re.search(r'href="(/bookshelf/[^"]+#passage)"', page)[1])
        assert "position=1999" in path and "length=6" in path and "version=1" in path
        assert "原话" not in path
        hit = client.get(path).text
        assert '<mark id="passage">原话</mark>' in hit
        next_page = unescape(re.search(r'rel="next" href="([^"]+)"', hit)[1])
        assert '<mark id="passage">&lt;开头&gt;</mark>' in client.get(next_page).text
        other = path.replace("/bookshelf/" + str(ids["novel_id"]), "/bookshelf/" + str(ids["empty_id"]))
        assert client.get(other).status_code == 404
        conn.execute("UPDATE objects SET version=version+1 WHERE id=?", (chapter_id,))
        stale = client.get(path).text
        assert "命中位置已失效" in stale and "<mark" not in stale
    finally:
        conn.close()


def test_requests_do_not_modify_world_db():
    """只读页面：一串请求前后 world.db 字节完全一致。"""
    tmp, _cfg, ids, client = _fixture()
    path = tmp / "world.db"
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    client.get("/bookshelf")
    assert _view(client).status_code == 200
    client.get("/bookshelf", params={"q": "测试"})
    client.get("/bookshelf/" + str(ids["novel_id"]))
    client.get("/bookshelf/" + str(ids["novel_id"]), params={"chapter": ids["chapter_one"]})
    client.get("/bookshelf/999999")
    after = hashlib.sha256(path.read_bytes()).hexdigest()
    assert before == after, "书架页不得写 world.db"
    # WAL 模式下只读连接会建出空的 -wal/-shm 边车文件，0 字节即「没有写入任何页」。
    wal = tmp / "world.db-wal"
    assert (wal.stat().st_size if wal.exists() else 0) == 0, "只读访问不该向 WAL 写入任何页"


def main() -> int:
    tests = [
        (name, obj)
        for name, obj in sorted(globals().items())
        if name.startswith("test_") and callable(obj)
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
    print("")
    print(str(len(tests) - failed) + " passed, " + str(failed) + " failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
