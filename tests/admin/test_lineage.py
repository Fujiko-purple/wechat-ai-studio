"""tests.admin · 血缘页（治理台账总览 + 单对象版本时间线）。

覆盖母文档 §14.1「来源消息、提案与版本时间线」：
- `/lineage`：migration_map 按 status 计数 + 按 category 分组（note 里 category:X / manual_review:X）
  + 「有证据 / 无证据」两个数字（object_sources 覆盖了多少对象）
- `/lineage/{object_id}`：audit_logs 时间线（倒序、含 before/after 折叠）+ 指向该对象的 migration_map 行
  + 该对象的 object_sources（指向哪几条群消息）
- 不存在 / 非数字 object_id 一律 404；只读页面不许写 audit_logs（请求前后字节不变）

可直接运行：python tests/admin/test_lineage.py
"""
from __future__ import annotations

import hashlib
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from wxbot_studio.admin import data_lineage  # noqa: E402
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


def _add_entity(conn, scope_id: int, name: str, entity_type: str = "KPL资料") -> int:
    object_id = _add_object(conn, "entity", scope_id)
    conn.execute(
        "INSERT INTO entities(object_id, scope_id, canonical_name, entity_type)"
        " VALUES(?, ?, ?, ?)",
        (object_id, scope_id, name, entity_type),
    )
    return object_id


def _add_meme(conn, scope_id: int, term: str, domain: str = "群里的梗") -> int:
    object_id = _add_object(conn, "meme", scope_id)
    conn.execute(
        "INSERT INTO memes(object_id, scope_id, term, domain) VALUES(?, ?, ?, ?)",
        (object_id, scope_id, term, domain),
    )
    return object_id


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


def _add_proposal(conn, target_id: int) -> int:
    cur = conn.execute(
        "INSERT INTO proposals(action_type, target_object_id, idempotency_key, payload_json,"
        " rationale, created_at) VALUES(?, ?, ?, ?, ?, ?)",
        ("update_object", target_id, "idem-lineage-test", "{}", "测试用提案", NOW),
    )
    return int(cur.lastrowid)


def _add_audit(
    conn, object_id: int, action: str, *, to_version: int, from_version: int | None = None,
    actor_type: str = "migration", actor_id: str = "tools.w9_rescope",
    proposal_id: int | None = None, before: str = "{}", after: str = "{}",
    created_at: str = NOW,
) -> int:
    cur = conn.execute(
        "INSERT INTO audit_logs(proposal_id, actor_type, actor_id, action, target_object_id,"
        " from_version, to_version, before_json, after_json, created_at)"
        " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (proposal_id, actor_type, actor_id, action, object_id, from_version, to_version,
         before, after, created_at),
    )
    return int(cur.lastrowid)


def _add_migration(
    conn, source_pk: str, status: str, note: str, *, target_type: str = "entity",
    target_id: int | None = None, migrated_at: str = NOW,
) -> None:
    conn.execute(
        "INSERT INTO migration_map(source_system, source_table, source_pk, target_type,"
        " target_id, status, note, migrated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        ("wxbot_v3", "knowledge", source_pk, target_type,
         None if target_id is None else str(target_id), status, note, migrated_at),
    )


def _seed_world(path: Path) -> dict:
    """真实数据形状的最小世界库：2 个对象 / 3 条审计 / 4 行迁移台账 / 1 条来源。"""
    conn = db.connect(path)
    try:
        schema_world.init(conn)
        schema_world.ensure_global_scope(conn)
        group_id = _add_group_scope(conn, "90000001@chatroom", "云帆读书演练群")

        entity_id = _add_entity(conn, group_id, "重庆狼队")
        meme_id = _add_meme(conn, group_id, "蚌埠住")

        proposal_id = _add_proposal(conn, entity_id)
        _add_audit(conn, entity_id, "w9_rescope", from_version=1, to_version=2,
                   before='{"scope_id": 1}',
                   after='{"scope_id": 2, "reason": "v3 group_id lost"}',
                   created_at="2026-12-10T15:57:51Z")
        _add_audit(conn, entity_id, "update_object", from_version=2, to_version=3,
                   actor_type="owner", actor_id="owner", proposal_id=proposal_id,
                   before='{"summary": "旧"}', after='{"summary": "新"}',
                   created_at="2026-12-10T16:00:00Z")
        _add_audit(conn, entity_id, "w9_add_sources", to_version=3,
                   actor_id="tools.w9_sources_aliases",
                   created_at="2026-12-10T15:58:30Z")
        _add_audit(conn, meme_id, "w9_meme_convert", from_version=1, to_version=2,
                   actor_id="tools.w9_memes", created_at="2026-12-10T15:50:00Z")

        msg_uid = _add_message(conn, group_id, "h1:lineage01", "成员甲", "狼队今天又赢了")
        _add_source(conn, entity_id, msg_uid)

        _add_migration(conn, "4567", "mapped", "category:KPL资料 → scope2", target_id=entity_id)
        _add_migration(conn, "777", "archived", "category:群里的梗 → scope2",
                       target_type="meme", target_id=meme_id)
        _add_migration(conn, "1138", "skipped",
                       "manual_review:大事记 · skipped：群记录，不建知识对象",
                       target_type="none")
        _add_migration(conn, "9001", "needs_review", "group:90000002@chatroom",
                       target_type="none")

        return {
            "group_id": group_id,
            "entity_id": entity_id,
            "meme_id": meme_id,
            "proposal_id": proposal_id,
            "objects": 2,
            "migration_rows": 4,
            "audit_rows": 4,
        }
    finally:
        conn.close()


def _fixture():
    """临时目录 + 世界库 + 一个 TestClient（不占端口，不起 uvicorn）。"""
    tmp = scratch_dir(prefix="wxbot-studio-lineage-")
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


def _card(body: str, label: str) -> str:
    """取顶部卡片的值（如 有证据 -> 1）。"""
    marker = '<div class="card-label">' + label + "</div>"
    at = body.find(marker)
    assert at >= 0, "找不到卡片：" + label
    start = body.find('<div class="card-value">', at) + len('<div class="card-value">')
    return body[start:body.find("</div>", start)]


def _row_containing(body: str, needle: str) -> str:
    """取出包含 needle 的那个 <tr>…</tr> 片段。"""
    start = body.find(needle)
    assert start >= 0, "页面上找不到 " + needle
    row_start = body.rfind("<tr>", 0, start)
    row_end = body.find("</tr>", start)
    assert row_start >= 0 and row_end > 0, "找不到 " + needle + " 所在的表格行"
    return body[row_start:row_end]


# ── 纯函数 ────────────────────────────────────────────────────────────────
def test_note_category_reads_prefix_and_strips_arrow():
    """note -> (类型, 分类名)：箭头 → 之后是去向、· 之后是补充说明，都不算分类名。"""
    assert data_lineage.note_category("category:KPL资料 → scope2") == ("category", "KPL资料")
    assert data_lineage.note_category("category:番剧 → scope2 → meme:1261") == ("category", "番剧")
    assert data_lineage.note_category(
        "manual_review:大事记 · skipped：群记录，不建知识对象"
    ) == ("manual_review", "大事记")
    assert data_lineage.note_category(
        "category:群里的梗; group:90000002@chatroom"
    ) == ("category", "群里的梗")
    assert data_lineage.note_category("group:90000002@chatroom") == ("", "")
    assert data_lineage.note_category("") == ("", "")
    assert data_lineage.note_category(None) == ("", "")


def test_pretty_json_hides_empty_snapshots():
    """空快照返回空串（模板据此不渲染 details）；坏 JSON 原样显示不吞掉。"""
    assert data_lineage.pretty_json("{}") == ""
    assert data_lineage.pretty_json("") == ""
    assert data_lineage.pretty_json(None) == ""
    assert "\n" in data_lineage.pretty_json('{"a": 1, "b": 2}'), "非空快照要缩进成多行"
    assert "中文" in data_lineage.pretty_json('{"k": "中文"}'), "中文不许转义成 \\uXXXX"
    assert data_lineage.pretty_json("not json") == "not json"


# ── 总览 ──────────────────────────────────────────────────────────────────
def test_overview_cards_show_ledger_numbers():
    """四张卡：迁移台账 / 有证据 / 无证据 / 审计行，全部来自真实计数。"""
    _tmp, _cfg, ids, client = _fixture()
    response = client.get("/lineage")
    assert response.status_code == 200, response.text[:300]
    body = response.text
    assert _card(body, "迁移台账") == str(ids["migration_rows"])
    assert _card(body, "有证据") == "1", "只有 1 个对象挂了来源"
    assert _card(body, "无证据") == "1", "2 个对象里 1 个没有来源"
    assert _card(body, "审计记录") == str(ids["audit_rows"])


def test_coverage_filter_opens_exact_objects():
    """覆盖率旁的入口筛出已关联原话、未关联原话的知识。"""
    _, _, ids, client = _fixture()
    covered = client.get("/lineage?evidence=with#knowledge").text
    uncovered = client.get("/lineage?evidence=without&page=999").text
    assert 'href="/lineage/' + str(ids["entity_id"]) + '?evidence=with&amp;page=1"' in covered
    assert 'href="/lineage/' + str(ids["meme_id"]) + '?evidence=without&amp;page=1"' in uncovered
    assert "重庆狼队" in covered and "蚌埠住" not in covered
    assert "蚌埠住" in uncovered and "重庆狼队" not in uncovered
    detail = client.get("/lineage/" + str(ids["entity_id"]) + "?evidence=with&page=1").text
    assert 'href="/lineage?page=1&amp;evidence=with#knowledge"' in detail
    assert 'href="/inbox/' + str(ids["proposal_id"]) + '"' in detail


def test_overview_migration_status_counts_and_share():
    """migration_map 按 status 计数：mapped / archived / skipped / needs_review 各一行，带占比。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/lineage").text
    section = _section(body, "<h2>迁移状态")
    for status in ("mapped", "archived", "skipped", "needs_review"):
        assert status in section, "状态表缺少 " + status
    assert "25.0%" in section, "4 行里每种 1 行 = 25.0%"
    assert "1,358" not in section, "本夹具只有 4 行，不许出现别的数字"


def test_overview_groups_by_category_from_note():
    """按 note 里的 category:X / manual_review:X 分组；认不出前缀的归「未分类」。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/lineage").text
    section = _section(body, "<h2>迁移前的分类")
    assert "KPL资料" in section and "群里的梗" in section, "category: 前缀要解析出来"
    assert "大事记" in section, "manual_review: 前缀要解析出来"
    assert "skipped：群记录" not in section, "· 之后的补充说明不算分类名"
    assert "（未分类）" in section, "认不出的 note 不许丢，要进未分类桶"
    assert "scope2" not in section, "箭头 → 之后是去向，不是分类名"


def test_overview_evidence_coverage_table():
    """有证据 / 无证据两个大数字 + 一张口径表（含 archived，不挑好看的数）。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/lineage").text
    section = _section(body, "<h2>证据覆盖")
    assert "有证据" in section and "无证据" in section
    assert "2 − 1" in section, "无证据要写成「对象总数 − 有证据」：" + section[:400]


def test_overview_flags_needs_review_rows():
    """有 needs_review 时给一条 callout 说明它们没有 target_id、点不进详情。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/lineage").text
    assert "1 行迁移台账需要人工复核" in body
    assert "没有 target_id" in body


# ── 单对象 ────────────────────────────────────────────────────────────────
def test_detail_timeline_is_newest_first_and_only_this_object():
    """时间线只列该对象的行，按时间倒序（同一时刻按 id 倒序）。"""
    _tmp, _cfg, ids, client = _fixture()
    response = client.get("/lineage/" + str(ids["entity_id"]))
    assert response.status_code == 200, response.text[:300]
    body = response.text
    section = _section(body, "<h2>版本时间线")
    assert "3 条" in section, "该对象有 3 条审计：" + section[:300]
    assert "w9_meme_convert" not in section, "别的对象的审计不许串进来"
    assert section.find("update_object") < section.find("w9_add_sources") < section.find("w9_rescope"), (
        "时间线必须按时间倒序"
    )


def test_detail_timeline_shows_action_actor_version_and_proposal():
    """每条显示 action / actor_type+actor_id / from→to / 时间 / proposal_id。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/lineage/" + str(ids["entity_id"])).text
    section = _section(body, "<h2>版本时间线")
    assert "w9_rescope" in section and "migration" in section
    assert "tools.w9_rescope" in section, "actor_id 要显示"
    assert "1 → 2" in section, "from_version → to_version 要显示"
    assert "owner" in section, "owner 触发的行要能认出来"
    assert "#" + str(ids["proposal_id"]) in section, "有 proposal_id 的要显示"
    row = _row_containing(section, "update_object")
    assert "2 → 3" in row, "该行版本应为 2 → 3：" + row


def test_detail_snapshots_are_collapsed_into_details_pre():
    """before_json / after_json 用 <details> 折叠 + <pre class="mono"> 展示。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/lineage/" + str(ids["entity_id"])).text
    section = _section(body, "<h2>版本时间线")
    assert "<details>" in section and "<summary>对比修订前后</summary>" in section
    assert '<pre class="mono">' in section
    assert "before_json" in section and "after_json" in section
    assert "&#34;scope_id&#34;" in section or '"scope_id"' in section, "快照正文要渲染出来"
    row = _row_containing(section, "w9_add_sources")
    assert "<details>" not in row, "空快照不该造一个空的 details：" + row


def test_detail_lists_migration_rows_of_this_object():
    """migration_map 里 target_id = object_id 的行：source_pk / status / note 全文。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/lineage/" + str(ids["entity_id"])).text
    section = _section(body, "<h2>迁移台账")
    assert "1 行" in section
    assert "4567" in section, "source_pk 要显示"
    assert "mapped" in section
    assert "category:KPL资料 → scope2" in section, "note 要全文显示（里面有血缘箭头）"
    assert "777" not in section, "别的对象的迁移行不许串进来"


def test_detail_lists_sources_of_this_object():
    """来源消息：msg_uid / 角色 / 说话人 / 时间 / 摘要。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/lineage/" + str(ids["entity_id"])).text
    section = _section(body, "<h2>来源消息")
    assert "h1:lineage01" in section, "msg_uid 要显示"
    assert "成员甲" in section, "说话人要显示"
    assert "狼队今天又赢了" in section, "摘要要显示"
    assert "evidence" in section and "有证据" in section


def test_detail_without_history_says_so():
    """没有审计 / 没有迁移 / 没有来源时都给明确空态，而不是空白。"""
    tmp, _cfg, ids, client = _fixture()
    conn = db.connect(tmp / "world.db")
    try:
        quiet_id = _add_entity(conn, ids["group_id"], "没有历史的对象")
        conn.commit()
    finally:
        conn.close()
    response = client.get("/lineage/" + str(quiet_id))
    assert response.status_code == 200, response.text[:300]
    body = response.text
    assert "没有审计记录" in body
    assert "没有 target_id =" in body, "迁移台账空态要说清是 target_id 没匹配上"
    assert "没有来源消息" in body


def test_detail_404_for_missing_and_bad_ids():
    """object_id 不存在或不是数字 -> 404（统一错误页，不是 500/422）。"""
    _tmp, _cfg, ids, client = _fixture()
    missing = client.get("/lineage/999999")
    assert missing.status_code == 404, missing.text[:200]
    assert "对象不存在" in missing.text
    bad = client.get("/lineage/not-a-number")
    assert bad.status_code == 404, "非数字 object_id 也要 404，而不是 422 白屏"


# ── 页面纪律 ──────────────────────────────────────────────────────────────
def test_page_is_csp_safe_and_nav_links_the_page():
    """CSP 只有 style-src self / script-src self：不许内联 style、内联脚本、内联事件。"""
    _tmp, _cfg, ids, client = _fixture()
    for path in ("/lineage", "/lineage/" + str(ids["entity_id"])):
        body = client.get(path).text
        assert 'style="' not in body, path + " 出现了内联 style（CSP 会拦掉）"
        assert " onclick=" not in body and " onload=" not in body, path + " 出现了内联事件"
        assert body.count("<script") == (2 if path == "/lineage" else 1)
        assert body.count('<script src="/static/lineage.js?v=') == int(path == "/lineage")
        assert body.count('<script src="/static/admin.js?v=') == 1
        assert '<a class="nav-link is-active" href="/lineage" aria-current="page"' in body, path + " 导航未激活"


def test_requests_do_not_modify_world_db():
    """只读页面不许写审计：一串请求前后 world.db 字节完全一致。"""
    tmp, _cfg, ids, client = _fixture()
    path = tmp / "world.db"
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    client.get("/lineage")
    client.get("/lineage/" + str(ids["entity_id"]))
    client.get("/lineage/" + str(ids["meme_id"]))
    client.get("/lineage/999999")
    after = hashlib.sha256(path.read_bytes()).hexdigest()
    assert before == after, "血缘页不得写 world.db（尤其不得写 audit_logs）"
    wal = tmp / "world.db-wal"
    assert (wal.stat().st_size if wal.exists() else 0) == 0, "只读访问不该向 WAL 写入任何页"


def test_missing_database_shows_error_instead_of_500():
    """库还没建时页面照开，把原因写清楚。"""
    tmp = scratch_dir(prefix="wxbot-studio-lineage-empty-")
    cfg = _config(tmp)
    policy = AdminSecurityPolicy.from_config(cfg)
    client = TestClient(create_app(cfg, policy=policy), base_url="http://127.0.0.1:" + str(policy.port))
    response = client.get("/lineage")
    assert response.status_code == 200, response.text[:300]
    assert "库文件不存在" in response.text
    assert "读取失败" in response.text


def test_overview_uses_one_query_for_the_whole_ledger():
    """禁 N+1：整张 migration_map 一条 SQL 取回，计数与分类都在内存里算。"""
    tmp, _cfg, _ids, _client = _fixture()
    conn = db.connect(tmp / "world.db", readonly=True)
    statements: list[str] = []
    try:
        conn.set_trace_callback(statements.append)
        rows = data_lineage.migration_rows(conn)
        conn.set_trace_callback(None)
    finally:
        conn.close()
    selects = [sql for sql in statements if sql.strip().lower().startswith("select")]
    assert len(selects) == 1, "迁移台账必须一条 SQL，实际 " + str(len(selects)) + " 条"
    assert len(rows) == 4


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
