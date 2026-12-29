"""Studio UI1 endpoint tests. Only temporary databases, no external models."""
from __future__ import annotations

import json
import traceback
import re
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin_app import _fixture, NOW, db  # noqa: E402
from wxbot_studio.search.indexer import upsert_message_doc  # noqa: E402


def fixture():
    tmp, _, _, client, base = _fixture()
    with closing(db.connect(tmp / "world.db")) as world:
        world.execute("INSERT INTO account_groups(account_scope_id, group_scope_id, updated_at) VALUES(3,2,?)", (NOW,))
        world.execute("UPDATE turn_traces SET trigger_msg_uid='m:test:1', trace_json=?", (json.dumps({
            "recall": {"count": 4, "top_identities": ["msg:m:test:0", "msg:m:test:2", "chunk:1", "object:work:1"]},
            "packet": {"chars": 80},
        }),))
        for n in range(3):
            world.execute("UPDATE messages SET content=? WHERE msg_uid=?", ("纸飞机记录" + str(n), f"m:test:{n}"))
    with closing(db.connect(tmp / "index.db")) as index:
        for n in range(3):
            upsert_message_doc(index, msg_uid=f"m:test:{n}", group_scope_id=2,
                               ts_ms=1700000000000 + n, content="纸飞机记录" + str(n))
    page = client.get("/studio")
    assert page.status_code == 200 and "/static/studio.js" in page.text
    token = re.search(r'name="csrf-token" content="([^"]+)"', page.text)[1]

    def post(action, **params):
        return client.post("/api/studio/" + action, json={"account": 3, "room": 2, **params},
                           headers={"origin": base, "x-csrf-token": token})

    return tmp, client, post


def test_group_scope_and_csrf():
    tmp, client, post = fixture()
    assert client.post("/api/studio/groups", json={}).status_code == 403
    assert post("groups").json()["groups"][0]["room"] == 2
    assert post("record", id="unknown").status_code == 404
    assert post("overview", room=True).status_code == 400
    assert post("records", page=0).status_code == 400
    assert post("experiment", recent=-1, text="试查").status_code == 400
    assert post("experiment", trace=[], text="试查").status_code == 400
    with closing(db.connect(tmp / "world.db")) as world:
        world.execute("UPDATE account_groups SET state='inactive'")
    assert not post("groups").json()["groups"]
    for action in ("records", "overview", "record", "experiment"):
        assert post(action, id="trace-1", text="试查").status_code == 403


def test_overview_and_historical_gaps():
    _, _, post = fixture()
    overview = post("overview").json()
    assert overview["knowledge"] == 4 and overview["messages"] == 3
    assert sum(day["count"] for day in overview["activity"]) == 3
    assert overview["suggestions"] == ["示例作品05"]
    assert post("records", query="群友").json()["total"] == 1
    assert post("records", query="没发生").json()["total"] == 0
    row = post("record", id="trace-1").json()
    assert not row["reply"] and row["question"] == "纸飞机记录1"
    assert row["size"] == 80 and row["count"] == 4
    first, future, chunk, work = row["sources"]
    assert first["text"] == "纸飞机记录0" and future is None and chunk is None
    assert work["title"] == "示例作品05"


def test_local_catalog_names_and_chapter():
    _, _, post = fixture()
    for question, kind in (("示例作品05", "作品概览"), ("云帆真人", "词条"), ("《示例作品05》第一章", "章节原文节选")):
        result = post("experiment", text=question).json()
        assert any(c["kind"] == kind and c["origin"] == "本群" and c["status"] == "已选入"
                   and c["via"] == "对象匹配" for c in result["cards"])
    # 不把仅仅提到书名的自然语言强制转成查书请求。
    result = post("experiment", text="示例作品05是谁提议写的？").json()
    assert not any(c["via"] == "对象匹配" for c in result["cards"])


def test_local_quote_links_to_its_version_page_and_original_range_only():
    from wxbot_studio.ontology import repo
    from wxbot_studio.search import indexer
    from wxbot_studio.admin.data_bookshelf import passage_href

    tmp, client, post = fixture()
    phrase="灯塔下的帆船忽然调转了方向"
    with closing(db.connect(tmp/"world.db")) as world,closing(db.connect(tmp/"index.db")) as idx:
        book=repo.create_object(world,"work",2,dict(title="归港",overview="旧灯塔"))
        chapter=repo.create_object(world,"chapter",2,dict(work_object_id=book,order_no=1,title="夜航",
                                   content="甲"*2100+phrase+"乙"*300,chapter_summary="一处很长的章节摘要"))
        header,body=indexer.compose_object_text("chapter",repo.get_object(world,chapter))
        indexer.write_object_chunks(idx,object_id=chapter,scope_id=2,header=header,body=body)
        r=post("experiment",text=phrase)
        assert r.status_code==200, r.text[:100]
        result=r.json()
        assert result["literal_kept"] and result["literal_sources"]==1
        link=next(c["reader"] for c in result["cards"] if c["object"]==chapter and c["reader"])
        assert "position=2101" in link and "page=2" in link and phrase not in link
        assert '<mark id="passage">'+phrase+'</mark>' in client.get(link).text
        repo.touch_object(world,chapter)
        assert "命中位置已失效" in client.get(link).text
    for bad in (None,True,0,-1,2**63,"1#heading"):
        assert passage_href(bad,1,0,8,1) is None


def test_common_navigation_and_linked_assets():
    _, client, _ = fixture()
    for path in ("/", "/studio", "/govern", "/views", "/wiki", "/bookshelf", "/lineage", "/curator-runs", "/inbox", "/traces", "/ops", "/assistant", "/logs", "/logs/history", "/usage", "/rehearsal", "/rooms", "/rooms/memo", "/rooms/games", "/media"):
        html = client.get(path).text
        assert "旧版" not in html and 'aria-label="快速查找"' in html
        nav = html.split('<nav aria-label="主导航"', 1)[1].split("</nav>", 1)[0]
        assert nav.count('aria-current="page"') == 1
        assert "作品书架" not in nav and 'href="/bookshelf"' not in nav
        assert re.findall(r'<(?:a|button) [^>]*aria-label="([^"]+)"', nav) == [
            "工作台", "最近消息", "上下文", "群成员", "知识库", "设置", "运行日志", "用量统计"
        ], path
        assert re.findall(r'<a [^>]*href="([^"]+)"', nav) == [
            "/studio#home", "/rooms", "/studio#records", "/rooms#members", "/views", "/logs", "/usage"
        ]
        assert 'aria-controls="console-settings"' in nav
        assert 'href="/govern"' not in nav
        settings = html.split('<dialog id="console-settings"', 1)[1].split("</dialog>", 1)[0]
        directory = html.split('<div id="knowledge-directory" hidden>', 1)[1].split("</div>", 1)[0]
        assert set(re.findall(r'<a [^>]*href="([^"]+)"', settings)) == {
            "/assistant#persona", "/assistant#models", "/media", "/rooms", "/rehearsal", "/channels",
            "/rooms/daily", "/rooms/memo", "/rooms/games", "/", "/traces", "/ops", "/internal"
        }
        assert set(re.findall(r'<a [^>]*href="([^"]+)"', directory)) == {
            "/govern", "/records", "/reorganize", "/wiki", "/studio#lab", "/originals", "/lineage",
            "/inbox", "/curator-runs"
        }
        ids = re.findall(r'(?<![-\w])id="([^"]+)"', html)
        assert len(ids)==len(set(ids)), (path, [name for name in ids if ids.count(name)>1])
        assert html.count('src="/static/admin.js?v=') == 1
        for asset in re.findall(r'(?:src|href)="(/static/[^"]+)"', html):
            assert re.search(r"[?]v=[a-f0-9]{12}$", asset)
            response = client.get(asset)
            assert response.status_code == 200
            shared = asset.split("?")[0] in ("/static/admin.css", "/static/studio.css", "/static/admin.js", "/static/favicon.svg")
            expected = "private, max-age=3600, immutable" if shared else "no-cache"
            assert response.headers["cache-control"] == expected


def test_directory_and_group_prefill_have_separate_scopes():
    tmp, client, post = fixture()

    def directory(**payload):
        return client.post("/api/directory", json=payload, headers={
            "origin": "http://127.0.0.1:8889", "x-csrf-token": client.cookies.get("wxbot_admin_csrf")})

    assert post("lookup", query="云帆").status_code == 200
    assert post("lookup", query="云帆", room=None).status_code == 400
    assert post("lookup", query="%").json()["items"] == []
    assert post("prefill", object=2).json()["text"] == "《示例作品05》第1章"
    assert post("prefill", object=True).status_code == 400
    assert post("prefill", object=999).status_code == 404
    assert directory(query="云帆", room=2).status_code == 400
    assert directory(query="  ").status_code == 400
    with closing(db.connect(tmp / "world.db")) as world:
        world.execute("INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('group','foreign',?)", (NOW,))
        world.execute("INSERT INTO aliases(alias,target_object_id,scope_id,created_at,updated_at)"
                      " VALUES('其他群称呼',4,4,?,?)", (NOW, NOW))
        world.execute("UPDATE objects SET status='archived' WHERE id=1")
    assert directory(query="其他群称呼").json()["items"][0]["id"] == 4
    assert not post("lookup", query="其他群称呼").json()["items"]
    assert post("prefill", object=2).status_code == 404
    assert "/studio#lab/object/" not in client.get("/bookshelf/1?chapter=2").text
    assert "/studio#lab/object/" not in client.get("/wiki/1").text
    assert not post("lookup", query="第 01 章").json()["items"]
    assert not directory(query="示例作品05").json()["items"]


def test_ai_planner_receives_only_the_typed_question():
    from wxbot_studio.context.router import RouteResult
    from wxbot_studio.context.grounding import L0Input
    from wxbot_studio.search.plan import SearchPlan

    _, _, post = fixture()
    plan = SearchPlan(intent="local", standalone_query="纸飞机", need_web=True)
    with patch.dict("os.environ", {"STUDIO_EVAL_KEY": "test-only"}), \
            patch("wxbot_studio.admin.data_studio.OpenAICompatClient"), \
            patch("wxbot_studio.admin.data_studio.route", return_value=RouteResult(plan=plan)) as route:
        data = post("experiment", text="纸飞机", ai=True, recent=100, trace="trace-1").json()
    assert route.call_count == 1 and route.call_args.args == (L0Input(question="纸飞机"),)
    assert data["ai"] and data["web"] and data["recent"] == 1
    assert "纸飞机记录0" in data["context"] and "纸飞机记录2" not in data["context"]
    assert "test-only" not in json.dumps(data)


def test_reused_shell_hides_unavailable_routes_after_asset_update():
    _,client,_=fixture()
    template=client.app.state.templates.get_template("studio.html")
    nav=[dict(key="studio",href="/studio",label="工作台",ready=True,active=True,group="群工作区")]
    html=template.render(nav_items=nav,environment="local")
    assert "data-profile=" not in html and "/examples/context" not in html
    assert "/examples/context" in client.get("/studio").text


def test_reply_status_utc_boundary_and_trace_search():
    tmp, _, post = fixture()
    with closing(db.connect(tmp / "world.db")) as w:
        w.execute("UPDATE turn_traces SET started_at='2026-12-11T16:01:00Z'")
    assert post("records", query="trace-1", status="completed", day="2026-12-12").json()["total"] == 1
    assert post("records", status="failed").json()["total"] == 0
    assert post("records", day="2026-12-11").json()["total"] == 0
    assert post("records", day="12").status_code == 400
    assert post("records", status="invalid").status_code == 400
    assert post("records", page=100).json()["page"] == 1


def test_history_offers_the_recorded_window_and_the_layout_is_static():
    tmp, client, post = fixture()
    assert post("record", id="trace-1").json()["recent_window"] is None
    with closing(db.connect(tmp / "world.db")) as world:
        world.execute("UPDATE turn_traces SET trace_json=json_set(trace_json,'$.packet.notes.recent_configured',150)")
    assert post("record", id="trace-1").json()["recent_window"] == 150
    page = client.get("/studio").text
    for resource in ("reply-layout.css","reply-layout.js","reply-layout.json","answer-study.js","answer-study.json"):
        assert resource in page and client.get("/static/"+resource).status_code == 200
    with patch("wxbot_studio.admin.data_studio.OpenAICompatClient", side_effect=AssertionError):
        study = client.get("/static/answer-study.json").json()
    assert study["format"] == 1 and len(study["cases"]) == 6
    assert "#lab/quality" in client.get("/static/studio.js").text
    assert post("experiment", text="纸飞机", trace="trace-1", recent=150).json()["recent"] == 1


def test_lab_timeline_shares_identity_and_outside_quote_without_revealing_ids():
    tmp, _, post = fixture()
    with closing(db.connect(tmp / "world.db")) as world:
        world.execute("UPDATE messages SET sender_name='阿岚',sender_wxid='wxid_lan' WHERE msg_uid='m:test:0'")
        world.execute("UPDATE messages SET sender_name='阿岚',sender_wxid='wxid_lan',quote_uid='m:test:0' "
                      "WHERE msg_uid='m:test:1'")
        for i in range(10):
            world.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,content,"
                          "ts_ms,created_at) VALUES(?,2,'wxid_guest','群友',?,1700000000000,?)",
                          (f"hidden-{10-i}", f"插话{i}", NOW))
    with patch("wxbot_studio.admin.data_studio.OpenAICompatClient", side_effect=AssertionError):
        data = post("experiment", text="我呢？", trace="trace-1", recent=10, compare_views=True).json()
        user = data["context"]
        assert data["recent"] == 10 and data["outside_quotes"] == 1 and data["quote_status"] == "visible"
        assert user.count("纸飞机记录0") == 1 and user.index("纸飞机记录0") < user.index("【近期对话】")
        assert user.count("插话") == 10 and user.index("插话0") < user.index("插话9")
        assert "wxid_lan" not in user and "hidden-" not in user
        assert "本次引用：窗口外原文" in user and "提问人：阿岚" in user
        small = post("experiment", text="我呢？", trace="trace-1", recent=0).json()
        assert small["recent"] == small["outside_quotes"] == 0
        assert "【当前消息引用】" not in small["context"]
        assert "【近期对话】" not in small["context"]


def test_local_experiment_cutoff_and_no_model():
    tmp, _, post = fixture()
    with patch("wxbot_studio.admin.data_studio.OpenAICompatClient", side_effect=AssertionError):
        result = post("experiment", text="纸飞机", trace="trace-1", recent=10)
        assert result.headers["cache-control"] == "no-store"
        data = result.json()
        assert data["recent"] == 1 and data["selected"] == 0
        assert data["cards"][0]["status"] == "近期已有"
        assert data["context"].count("纸飞机记录0") == 1
        assert "纸飞机记录1" not in data["context"] and "纸飞机记录2" not in data["context"]
        assert post("experiment", text="纸飞机", trace="trace-1").json()["selected"] == 1
        assert post("experiment", text="纸飞机").json()["selected"] == 3
    with patch.dict("os.environ", {"STUDIO_EVAL_KEY": ""}):
        assert post("experiment", text="纸飞机", ai=True).status_code == 400
    with closing(db.connect(tmp / "world.db", readonly=True)) as world:
        assert world.execute("SELECT count(*) FROM turn_traces").fetchone()[0] == 1
        assert world.execute("SELECT count(*) FROM messages").fetchone()[0] == 3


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
