"""tests.admin · 百科页（Entity / Meme / Alias 总览 + 对象卡）。

覆盖母文档 §14.1「Entity、Meme、Alias、Links 关系卡」：
- `/wiki`：多类型知识目录、来源与状态筛选、别名入口
- `?q=`：在 canonical_name / term / alias 上做参数化 LIKE（% 与 _ 按字面匹配，注入串只是普通文字）
- `/wiki/{object_id}`：主信息 + 别名 + 关系（src 或 dst，含 relation 中文对照）+ 来源（object_sources）
- 关系为空时给「还没有关系」空态；来源为空时如实说「没有来源证据」，不编
- 不存在 / 非数字 object_id 一律 404；只读：请求前后 world.db 字节不变

可直接运行：python tests/admin/test_wiki.py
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

from wxbot_studio.admin import data_wiki  # noqa: E402
from wxbot_studio.admin.app import create_app  # noqa: E402
from wxbot_studio.admin.security import AdminSecurityPolicy  # noqa: E402
from wxbot_studio.core.config import Config  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

NOW = "2026-12-10T00:00:00Z"
TS_MS = 1756179036000          # 2025-08-26T03:30:36Z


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


def _add_group_scope(conn, key: str, name: str) -> int:
    """建一个群作用域（scopes + groups 各一行），页面要能显示群名。"""
    cur = conn.execute(
        "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)",
        ("group", key, NOW),
    )
    scope_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO groups(scope_id, wx_group_id, name, created_at, updated_at)"
        " VALUES(?, ?, ?, ?, ?)",
        (scope_id, key, name, NOW, NOW),
    )
    return scope_id


def _add_entity(
    conn, scope_id: int, name: str, entity_type: str, *,
    domain: str = "", summary: str = "", detail: str = "", status: str = "active",
) -> int:
    object_id = _add_object(conn, "entity", scope_id, status)
    conn.execute(
        "INSERT INTO entities(object_id, scope_id, canonical_name, entity_type, domain,"
        " summary, detail) VALUES(?, ?, ?, ?, ?, ?, ?)",
        (object_id, scope_id, name, entity_type, domain, summary, detail),
    )
    return object_id


def _add_meme(
    conn, scope_id: int, term: str, domain: str, *,
    meaning: str = "", usage: str = "", origin: str = "", status: str = "active",
) -> int:
    object_id = _add_object(conn, "meme", scope_id, status)
    conn.execute(
        "INSERT INTO memes(object_id, scope_id, term, domain, meaning, usage_context,"
        " origin_summary) VALUES(?, ?, ?, ?, ?, ?, ?)",
        (object_id, scope_id, term, domain, meaning, usage, origin),
    )
    return object_id


def _add_work(conn, scope_id: int, title: str, overview: str = "") -> int:
    object_id = _add_object(conn, "work", scope_id)
    conn.execute(
        "INSERT INTO works(object_id, scope_id, title, work_type, overview)"
        " VALUES(?, ?, ?, ?, ?)",
        (object_id, scope_id, title, "novel", overview),
    )
    return object_id


def _add_alias(conn, scope_id: int, alias: str, target_id: int, mode: str = "substring") -> int:
    cur = conn.execute(
        "INSERT INTO aliases(alias, target_object_id, scope_id, match_mode, created_at,"
        " updated_at) VALUES(?, ?, ?, ?, ?, ?)",
        (alias, target_id, scope_id, mode, NOW, NOW),
    )
    return int(cur.lastrowid)


def _add_link(conn, src_id: int, relation: str, dst_id: int, note: str = "") -> int:
    cur = conn.execute(
        "INSERT INTO links(src_object_id, relation, dst_object_id, note, created_at)"
        " VALUES(?, ?, ?, ?, ?)",
        (src_id, relation, dst_id, note, NOW),
    )
    return int(cur.lastrowid)


def _add_message(conn, group_scope_id: int, msg_uid: str, sender: str, content: str) -> str:
    conn.execute(
        "INSERT INTO messages(msg_uid, group_scope_id, sender_name, content, ts_ms, created_at)"
        " VALUES(?, ?, ?, ?, ?, ?)",
        (msg_uid, group_scope_id, sender, content, TS_MS, NOW),
    )
    return msg_uid


def _add_source(conn, object_id: int, msg_uid: str, order_no: int = 0) -> None:
    conn.execute(
        "INSERT INTO object_sources(object_id, msg_uid, source_role, source_order, created_at)"
        " VALUES(?, ?, ?, ?, ?)",
        (object_id, msg_uid, "evidence", order_no, NOW),
    )


def _seed_world(path: Path) -> dict:
    """真实数据形状的最小世界库：5 类实体 / 2 个梗域 / 别名 / 双向关系 / 来源。"""
    conn = db.connect(path)
    try:
        schema_world.init(conn)
        global_id = schema_world.ensure_global_scope(conn)
        group_id = _add_group_scope(conn, "90000001@chatroom", "专业杀猪屠宰场")

        # 12 个同类实体：验证「每类只显示前 10 条」而不是全列
        kpl = [
            _add_entity(conn, group_id, "战队%02d" % i, "KPL资料",
                        domain="KPL资料", summary="战队%02d 的概述" % i)
            for i in range(12)
        ]
        setting_a = _add_entity(conn, group_id, "规则甲", "setting", summary="甲规则",
                               detail="第一行\n第二行")
        setting_b = _add_entity(conn, group_id, "规则乙", "setting")
        percent = _add_entity(conn, global_id, "百分%队", "setting")
        archived = _add_entity(conn, group_id, "旧设定", "setting", status="archived")

        meme_a = _add_meme(conn, global_id, "蚌埠住", "群里的梗", meaning="忍不住笑",
                          usage="看到离谱的东西时", origin="2026-02-03 成员丁")
        meme_b = _add_meme(conn, global_id, "逆天", "群里的梗", meaning="离谱")
        meme_c = _add_meme(conn, global_id, "抽象", "抽象文化", meaning="看不懂")

        work_id = _add_work(conn, group_id, "《测试长篇》", "一部测试作品。")

        _add_alias(conn, group_id, "狼队", kpl[0])
        _add_alias(conn, group_id, "KPL", kpl[1], mode="exact")
        _add_alias(conn, global_id, "蚌", meme_a)

        _add_link(conn, kpl[0], "related_to", kpl[1], note="同赛区")
        _add_link(conn, kpl[2], "appears_in", kpl[0], note="出现于对方条目")

        # kpl[0] 挂 6 条来源：卡片只预览 5 条，并指向血缘页
        for i in range(6):
            uid = _add_message(conn, group_id, "h1:wiki%02d" % i, "成员甲",
                               "第 %d 条证据" % i)
            _add_source(conn, kpl[0], uid, i)

        return {
            "global_id": global_id,
            "group_id": group_id,
            "kpl": kpl,
            "setting_a": setting_a,
            "setting_b": setting_b,
            "percent": percent,
            "archived": archived,
            "meme_a": meme_a,
            "meme_b": meme_b,
            "meme_c": meme_c,
            "work_id": work_id,
            "entities": 12 + 4,
            "memes": 3,
            "aliases": 3,
        }
    finally:
        conn.close()


def _fixture():
    """临时目录 + 世界库 + 一个 TestClient（不占端口，不起 uvicorn）。"""
    tmp = scratch_dir(prefix="wxbot-studio-wiki-")
    ids = _seed_world(tmp / "world.db")
    cfg = _config(tmp)
    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    client = TestClient(app, base_url="http://127.0.0.1:" + str(policy.port))
    return tmp, cfg, ids, client


# ── 断言小工具 ────────────────────────────────────────────────────────────
def _section(body: str, marker: str) -> str:
    """取出包含 marker 的那个 <section class="panel">…</section> 片段。"""
    at = body.find(marker)
    assert at >= 0, "页面上找不到 " + marker
    start = body.rfind("<section", 0, at)
    assert start >= 0, "找不到 " + marker + " 所在的 panel"
    end = body.find("</section>", at)
    assert end > 0, "找不到 " + marker + " 所在 panel 的结尾"
    return body[start:end]


def _count_label(body: str, kind: str) -> str:
    match = re.search(r'data-kind="' + kind + r'"[^>]*>[^<]*<span>([0-9,]+)</span>', body)
    assert match, kind
    return match[1]


def _links_in(text: str, prefix: str) -> list[str]:
    """页面片段里所有 prefix 开头的链接目标（按出现顺序）。"""
    import re

    return re.findall(r'href="' + prefix + r'([0-9]+)"', text)


# ── 总览 ──────────────────────────────────────────────────────────────────
def test_overview_facets_show_real_totals():
    """类型计数按对象去重，别名和来源条数不计入全部知识。"""
    _tmp, _cfg, ids, client = _fixture()
    response = client.get("/wiki")
    assert response.status_code == 200, response.text[:300]
    body = response.text
    assert "全库检索" in body and 'href="/views"' in body
    assert 'href="/bookshelf"' not in body, "不应提供只适用作品的独立目录"
    assert _count_label(body, "entity") == str(ids["entities"])
    assert _count_label(body, "meme") == str(ids["memes"])
    assert _count_label(body, "alias") == str(ids["aliases"])
    assert _count_label(body, "") == str(ids["entities"] + ids["memes"] + 1)
    linked = client.get("/wiki?source=linked").text
    assert _links_in(linked, "/wiki/") == [str(ids["kpl"][0])]
    assert "6 条" in linked


def test_entity_section_filters_on_all_matching_rows():
    """可浏览分类下的所有条目，不能截到前 10 条。"""
    _, _, ids, client = _fixture()
    body = client.get("/wiki", params={"category":"KPL资料", "kind":"entity"}).text
    assert "KPL资料 · 12" in body and "setting · 4" in body
    assert set(_links_in(body, "/wiki/")) == {str(oid) for oid in ids["kpl"]}
    archived = client.get("/wiki?kind=entity&category=setting&status=archived").text
    assert _links_in(archived, "/wiki/") == [str(ids["archived"])]


def test_meme_section_groups_by_domain():
    _, _, ids, client = _fixture()
    body = client.get("/wiki", params={"kind":"meme", "category":"群里的梗"}).text
    assert "群里的梗 · 2" in body and "抽象文化 · 1" in body
    assert "蚌埠住" in body and "逆天" in body and len(_links_in(body, "/wiki/")) == 2
    other = client.get("/wiki", params={"kind":"meme", "category":"抽象文化"}).text
    assert "抽象" in other and _links_in(other, "/wiki/") == [str(ids["meme_c"])]


def test_alias_section_lists_every_row_with_target_and_scope():
    """别名 / 目标对象 / 作用域 / 匹配方式，一条不漏。"""
    _, _, ids, client = _fixture()
    section = client.get("/wiki?kind=alias").text
    for alias in ("狼队", "KPL", "蚌"):
        assert alias in section, "Alias 区缺少别名：" + alias
    assert "专业杀猪屠宰场" in section and "global" in section, "要显示作用域名"
    assert "substring" in section and "exact" in section, "要显示 match_mode"
    assert str(ids["kpl"][0]) in _links_in(section, "/wiki/"), "目标对象要能点进对象卡"


def test_search_matches_name_term_and_alias():
    """?q= 同时匹配 canonical_name、term 与 alias（三处都算命中）。"""
    _tmp, _cfg, ids, client = _fixture()
    by_name = client.get("/wiki", params={"q": "战队03"})
    assert by_name.status_code == 200
    assert "战队03" in by_name.text
    assert "战队04" not in by_name.text, "不匹配的实体不该出现"

    by_term = client.get("/wiki", params={"q": "蚌埠"})
    assert "蚌埠住" in by_term.text

    by_alias = client.get("/wiki", params={"q": "狼队"})
    assert "狼队" in by_alias.text
    assert str(ids["kpl"][0]) in _links_in(by_alias.text, "/wiki/"), "别名命中要能进到目标对象"

    miss = client.get("/wiki", params={"q": "根本没有这个东西"})
    assert miss.status_code == 200
    assert "没有匹配的知识" in miss.text


def test_search_treats_wildcards_as_literal():
    """参数化 LIKE：% 与 _ 按字面匹配；注入串只是普通文字（页面不 500、不乱命中）。"""
    _tmp, _cfg, ids, client = _fixture()
    percent = client.get("/wiki", params={"q": "%"})
    assert percent.status_code == 200
    section = percent.text
    assert len(_links_in(section, "/wiki/")) == 1, "q=% 只该命中名字里真有 % 的那一个"
    assert str(ids["percent"]) in _links_in(section, "/wiki/")

    underscore = client.get("/wiki", params={"q": "_"})
    assert "没有匹配的知识" in underscore.text

    injected = client.get("/wiki", params={"q": "' OR 1=1 --"})
    assert injected.status_code == 200
    assert "没有匹配的知识" in injected.text


def test_search_reports_hit_counts():
    """搜索时三个分区各自给命中条数（不静默截断）。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/wiki", params={"q": "战队"}).text
    assert "命中 12 条" in body, "Entity 命中 12 条要说出来：" + body[body.find(">Entity"):][:200]
    assert 'value="战队"' in body
    assert '<a href="/wiki">清空筛选</a>' in body


# ── 对象卡 ────────────────────────────────────────────────────────────────
def test_detail_shows_identity_scope_status_and_version():
    """对象卡主信息：类型 / 名字 / scope 名 / 状态 / 版本 / 类型专属文本。"""
    _tmp, _cfg, ids, client = _fixture()
    response = client.get("/wiki/" + str(ids["setting_a"]))
    assert response.status_code == 200, response.text[:300]
    body = response.text
    assert "规则甲" in body
    assert "entity" in body and "active" in body
    assert "专业杀猪屠宰场" in body and "scope " + str(ids["group_id"]) in body
    assert "setting" in body, "entity_type 要显示"
    assert "甲规则" in body and "第一行" in body and "第二行" in body, "summary/detail 要按段落展开"
    assert "v1" in body


def test_detail_meme_uses_meme_fields():
    """Meme 走 meaning / usage_context / origin_summary 三个字段。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/wiki/" + str(ids["meme_a"])).text
    assert "蚌埠住" in body
    assert "忍不住笑" in body and "看到离谱的东西时" in body and "成员丁" in body
    assert "群里的梗" in body


def test_detail_lists_aliases_of_the_object():
    """Aliases 区：该对象的别名，每条带 alias / scope / match_mode。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/wiki/" + str(ids["kpl"][0])).text
    section = _section(body, "<h2>别名")
    assert "狼队" in section
    assert "专业杀猪屠宰场" in section
    assert "substring" in section
    assert "KPL" not in section, "别的对象的别名不该出现在这张卡上"


def test_detail_lists_links_in_both_directions():
    """Links 区：对象作为 src 与 dst 的关系都要列，relation 显示中文对照。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/wiki/" + str(ids["kpl"][0])).text
    section = _section(body, "<h2>关系")
    assert "2 条" in section, "出 + 入 两条关系：" + section[:300]
    assert "相关" in section and "related_to" in section, "出向关系要显示中文对照"
    assert "出现于" in section and "appears_in" in section, "入向关系要显示中文对照"
    assert "战队01" in section and "战队02" in section, "对端对象名要显示"
    assert "同赛区" in section, "note 要显示"


def test_detail_links_empty_state():
    """没有关系时给「还没有关系」空态，而不是空白或报错。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/wiki/" + str(ids["setting_b"])).text
    section = _section(body, "<h2>关系")
    assert "还没有关系" in section
    assert "0 条" in section


def test_detail_sources_preview_five_and_links_to_lineage():
    """来源：条数 + 前 5 条（msg_uid / 角色 / 说话人 / 时间），其余指向血缘页。"""
    _tmp, _cfg, ids, client = _fixture()
    obj_id = ids["kpl"][0]
    body = client.get("/wiki/" + str(obj_id)).text
    section = _section(body, "<h2>来源")
    assert "6 条" in section, "总条数要显示 6"
    assert "原话依据" in section
    assert section.count("h1:wiki") == 5, "只预览前 5 条：" + section[:400]
    assert "成员甲" in section, "要显示说话人"
    assert "evidence" in section, "要显示 source_role"
    assert "只显示前 5 条，共 6 条" in section
    assert 'href="/lineage/' + str(obj_id) + '"' in section, "要能跳到血缘页看全量"


def test_detail_without_sources_says_no_evidence():
    """没有来源就如实说「没有来源证据」（这是「有证据」的唯一可视证据）。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/wiki/" + str(ids["setting_b"])).text
    section = _section(body, "<h2>来源")
    assert "没有来源证据" in section
    assert "原话依据" not in section


def test_detail_works_for_non_entity_types_too():
    """作品也能打开（关系卡的对端可能是 work/chapter，不许 404）。"""
    _tmp, _cfg, ids, client = _fixture()
    response = client.get("/wiki/" + str(ids["work_id"]))
    assert response.status_code == 200, response.text[:300]
    assert "《测试长篇》" in response.text
    assert "一部测试作品。" in response.text
    assert f'href="/bookshelf/{ids["work_id"]}"' in response.text
    works = client.get("/wiki?kind=work")
    assert works.status_code == 200 and _links_in(works.text, "/wiki/") == [str(ids["work_id"])]
    assert 'href="/bookshelf"' not in works.text


def test_detail_404_for_missing_and_bad_ids():
    """object_id 不存在或不是数字 -> 404（统一错误页，不是 500/422）。"""
    _tmp, _cfg, ids, client = _fixture()
    missing = client.get("/wiki/999999")
    assert missing.status_code == 404, missing.text[:200]
    assert "对象不存在" in missing.text
    bad = client.get("/wiki/not-a-number")
    assert bad.status_code == 404, "非数字 object_id 也要 404，而不是 422 白屏"


# ── 页面纪律 ──────────────────────────────────────────────────────────────
def test_page_is_csp_safe_and_nav_links_the_page():
    """CSP 只有 style-src self / script-src self：不许内联 style、内联脚本、内联事件。"""
    _tmp, _cfg, ids, client = _fixture()
    for path in ("/wiki", "/wiki/" + str(ids["kpl"][0])):
        body = client.get(path).text
        assert 'style="' not in body, path + " 出现了内联 style（CSP 会拦掉）"
        assert " onclick=" not in body and " onload=" not in body, path + " 出现了内联事件"
        assert set(re.findall(r'<script src="/static/([^"?]+)[?]v=[a-f0-9]{12}"', body)) == {"admin.js", "library.js"}
        assert body.count("<script") == 2 and "/static/library.css" in body
        assert 'class="nav-link is-active" href="/wiki" aria-current="page"' in body


def test_paginate_and_search_without_exposing_query_in_links():
    from wxbot_studio.admin.security import CSRF_COOKIE, CSRF_HEADER
    tmp, _, ids, client = _fixture()
    conn = db.connect(tmp / "world.db")
    try:
        for i in range(28):
            _add_entity(conn, ids["group_id"], "资料" + str(i), "分类一", detail="正文片段")
    finally:
        conn.close()
    page = client.get("/wiki")
    assert len(_links_in(page.text, "/wiki/")) == 24
    headers = {"origin": "http://127.0.0.1:8889", CSRF_HEADER: page.cookies[CSRF_COOKIE]}
    r = client.post("/api/wiki/search", json={"q": "正文片段", "page": "2", "source": "missing"}, headers=headers)
    assert r.status_code == 200 and "第 2/2 页" in r.text and len(_links_in(r.text, "/wiki/")) == 4
    assert not any("正文片段" in url for url in re.findall(r'href="([^"]+)"', r.text))
    assert f'href="/govern?intent=probe&amp;object={ids["work_id"]}"' in client.get("/wiki/" + str(ids["work_id"])).text
    assert f'href="/studio#lab/object/{ids["work_id"]}"' in client.get("/wiki/" + str(ids["work_id"])).text


def test_requests_do_not_modify_world_db():
    """只读页面：一串请求前后 world.db 字节完全一致。"""
    tmp, _cfg, ids, client = _fixture()
    path = tmp / "world.db"
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    client.get("/wiki")
    client.get("/wiki", params={"q": "战队"})
    client.get("/wiki/" + str(ids["kpl"][0]))
    client.get("/wiki/999999")
    after = hashlib.sha256(path.read_bytes()).hexdigest()
    assert before == after, "百科页不得写 world.db"
    wal = tmp / "world.db-wal"
    assert (wal.stat().st_size if wal.exists() else 0) == 0, "只读访问不该向 WAL 写入任何页"


def test_missing_database_shows_error_instead_of_500():
    """库还没建时页面照开，把原因写清楚。"""
    tmp = scratch_dir(prefix="wxbot-studio-wiki-empty-")
    cfg = _config(tmp)
    policy = AdminSecurityPolicy.from_config(cfg)
    client = TestClient(create_app(cfg, policy=policy), base_url="http://127.0.0.1:" + str(policy.port))
    response = client.get("/wiki")
    assert response.status_code == 200, response.text[:300]
    assert "库文件不存在" in response.text
    assert "读取失败" in response.text


def test_data_layer_groups_in_one_query():
    """禁 N+1：分组与前 N 条由一条 SQL 取回（实体数不影响查询条数）。"""
    tmp, _cfg, _ids, _client = _fixture()
    conn = db.connect(tmp / "world.db", readonly=True)
    statements: list[str] = []
    try:
        conn.set_trace_callback(statements.append)
        rows = data_wiki.entity_rows(conn)
        conn.set_trace_callback(None)
    finally:
        conn.close()
    selects = [sql for sql in statements if sql.strip().lower().startswith("select")]
    assert len(selects) == 1, "Entity 列表必须一条 SQL，实际 " + str(len(selects)) + " 条"
    assert len(rows) == 16, "应取回全部实体（分页在 Python 侧做）"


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
