"""tests.admin · 收件箱页（待审提案 / 详情 / 证据 / 批准 / 拒绝 / 批量）。

覆盖母文档 §14.1「收件箱」与人在这里点「批准」的真实链路：
- 列表：动作类型 / 目标（对象名或「新建」）/ 创建时间 / 来源 curator_run / 证据条数；冲突行标红并写版本号
- 分页每页 20 条、显示总数；空态给一句人话 + 指向「管家」页
- 详情：头信息 + payload 中文表格（create 字段表 / update 旧值→新值，取 diff_json.changes）
- 证据：msg_uid / 角色 / excerpt 全文（可折叠）+ 那条消息的时间与发言人（JOIN messages）
- 冲突提示：base_version 与当前 objects.version 不一致 → .callout-error 说明「无法直接批准」
- create_object 的 scope 显示作用域名（scope 2 = 专业杀猪屠宰场）
- POST approve/reject 走 ontology.approval（可写连接；本页不自己写 audit、不自己开事务）
- 批量走 approve_many：一条冲突/失败不影响其它条（逐条结果）
- 只读页面不写库；CSRF 双提交由中间件强制（缺 CSRF 一律 403）

可直接运行：python tests/admin/test_inbox.py
"""
from __future__ import annotations

import hashlib
import re
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from wxbot_studio.admin import data_inbox  # noqa: E402
from wxbot_studio.admin.app import create_app  # noqa: E402
from wxbot_studio.admin.routers import inbox as inbox_router  # noqa: E402
from wxbot_studio.admin.security import CSRF_COOKIE, CSRF_HEADER, AdminSecurityPolicy  # noqa: E402
from wxbot_studio.core.config import Config  # noqa: E402
from wxbot_studio.ontology import approval, proposals  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

NOW = "2026-12-10T00:00:00Z"
PORT = 8889
BASE = "http://127.0.0.1:" + str(PORT)
GROUP_SCOPE_KEY = "90000001@chatroom"
GROUP_NAME = "专业杀猪屠宰场"
TZ = ZoneInfo("Asia/Shanghai")


# ── 夹具 ──────────────────────────────────────────────────────────────────
def _config(tmp: Path) -> Config:
    """只指向临时目录的 Config；不依赖仓库里的 config.local.yaml。"""
    raw = {
        "app": {"name": "wxbot-studio-test", "environment": "test", "timezone": "Asia/Shanghai"},
        "paths": {
            "world_db": str(tmp / "world.db"),
            "index_db": str(tmp / "index.db"),
        },
        "admin": {
            "host": "127.0.0.1",
            "port": PORT,
            "access_token": "",
            "allowed_origins": [BASE],
        },
    }
    return Config(raw=raw, sources=(), base_dir=tmp)


def _add_object(conn, object_type: str, scope_id: int) -> int:
    conn.execute(
        "INSERT INTO objects(object_type, scope_id, status, created_at, updated_at)"
        " VALUES(?, ?, 'active', ?, ?)",
        (object_type, scope_id, NOW, NOW),
    )
    return int(conn.execute("SELECT MAX(id) FROM objects").fetchone()[0])


def _scope_id(conn, scope_key: str) -> int:
    return int(conn.execute("SELECT id FROM scopes WHERE scope_key = ?", (scope_key,)).fetchone()[0])


def _seed(path: Path, *, with_proposals: bool = True) -> dict:
    """真实形状的最小世界库：3 个 scope、1 次 curator_run、3 条消息、2 个对象、4 条提案。

    4 条提案分别是：
    - p_create：create_object（work，落在 scope 2），2 条证据，待审
    - p_update：update_object（work base v1），1 条证据，待审
    - p_stale：update_object（entity base v1）→ 对象先被改到 v2，再批准 → 结果是 conflict
    - p_stale2：update_object（entity base v1）→ 保持待审，批准时才会冲突（批量测试用）
    """
    conn = db.connect(path)
    try:
        schema_world.init(conn)
        global_scope = int(schema_world.ensure_global_scope(conn))

        conn.execute(
            "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('group', ?, ?)",
            (GROUP_SCOPE_KEY, NOW),
        )
        group_scope = _scope_id(conn, GROUP_SCOPE_KEY)
        conn.execute(
            "INSERT INTO groups(scope_id, wx_group_id, name, created_at, updated_at)"
            " VALUES(?, ?, ?, ?, ?)",
            (group_scope, GROUP_SCOPE_KEY, GROUP_NAME, NOW, NOW),
        )

        conn.execute(
            "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('account', ?, ?)",
            ("wxid_test_account", NOW),
        )
        account_scope = _scope_id(conn, "wxid_test_account")
        conn.execute(
            "INSERT INTO accounts(scope_id, account_id, subject_wxid, display_name, created_at, updated_at)"
            " VALUES(?, ?, ?, ?, ?, ?)",
            (account_scope, "acc_test", "wxid_test_account", "示例助手", NOW, NOW),
        )

        run_id = "cur_test_0001"
        conn.execute(
            "INSERT INTO curator_runs(run_id, trigger, scope_id, time_range_json, charter_version,"
            " status, created_at, started_at, finished_at, summary)"
            " VALUES(?, ?, ?, '{}', ?, ?, ?, ?, ?, ?)",
            (run_id, "manual", group_scope, "v1", "completed", NOW, NOW, NOW, "测试运行：提交 2 条提案"),
        )

        uids = {
            "long": "h1:long_evidence_uid_0000000000000001",
            "short": "h1:short_evidence_uid_000000000000002",
            "update": "h1:update_evidence_uid_00000000000003",
        }
        ts_long = 1765248000000          # 2026-12-09 08:00:00 UTC
        ts_short = 1765251600000
        conn.execute(
            "INSERT INTO messages(msg_uid, group_scope_id, sender_wxid, sender_name, content, ts_ms, created_at)"
            " VALUES(?, ?, ?, ?, ?, ?, ?)",
            (uids["long"], group_scope, "wxid_a", "成员甲", "甲" * 300, ts_long, NOW),
        )
        conn.execute(
            "INSERT INTO messages(msg_uid, group_scope_id, sender_wxid, sender_name, content, ts_ms, created_at)"
            " VALUES(?, ?, ?, ?, ?, ?, ?)",
            (uids["short"], group_scope, "wxid_b", "阿戊", "这是第二段证据原文。", ts_short, NOW),
        )
        conn.execute(
            "INSERT INTO messages(msg_uid, group_scope_id, sender_wxid, sender_name, content, ts_ms, created_at)"
            " VALUES(?, ?, ?, ?, ?, ?, ?)",
            (uids["update"], group_scope, "wxid_c", "诗人", "群友把标题改成《测试长篇·修订版》。", ts_short, NOW),
        )

        work_id = _add_object(conn, "work", group_scope)
        conn.execute(
            "INSERT INTO works(object_id, scope_id, title, work_type, overview)"
            " VALUES(?, ?, ?, ?, ?)",
            (work_id, group_scope, "《测试长篇》", "novel", "旧概览"),
        )
        entity_id = _add_object(conn, "entity", group_scope)
        conn.execute(
            "INSERT INTO entities(object_id, scope_id, canonical_name, entity_type, summary)"
            " VALUES(?, ?, ?, ?, ?)",
            (entity_id, group_scope, "云帆真人", "person", "旧摘要"),
        )

        ids: dict = {
            "global_scope": global_scope,
            "group_scope": group_scope,
            "account_scope": account_scope,
            "run_id": run_id,
            "work_id": work_id,
            "entity_id": entity_id,
            "uids": uids,
            "ts_long": ts_long,
            "ts_short": ts_short,
        }
        if not with_proposals:
            return ids

        ids["p_create"] = int(proposals.create(
            conn,
            action_type="create_object",
            target_object_id=None,
            base_version=None,
            payload={
                "object_type": "work",
                "scope_id": group_scope,
                "fields": {"title": "《新提案的书》", "work_type": "novel", "overview": "提案里写的概览"},
            },
            rationale="群里连续多段长文都是同一部小说的分章正文，本体里还没有承载它的作品。",
            evidence_msg_uids=[uids["long"], uids["short"]],
            run_id=run_id,
            idempotency_key="test:create:1",
        ).id)

        ids["p_update"] = int(proposals.create(
            conn,
            action_type="update_object",
            target_object_id=work_id,
            base_version=1,
            payload={"fields": {"title": "《测试长篇·修订版》", "overview": "新概览"}},
            rationale="作品名与概览按群内实际标题修正。",
            evidence_msg_uids=[uids["update"]],
            run_id=run_id,
            idempotency_key="test:update:1",
        ).id)

        ids["p_stale"] = int(proposals.create(
            conn,
            action_type="update_object",
            target_object_id=entity_id,
            base_version=1,
            payload={"fields": {"summary": "抢先把摘要改掉"}},
            rationale="想把人物摘要更新一下。",
            evidence_msg_uids=[uids["short"]],
            run_id=run_id,
            idempotency_key="test:stale:1",
        ).id)

        ids["p_stale2"] = int(proposals.create(
            conn,
            action_type="update_object",
            target_object_id=entity_id,
            base_version=1,
            payload={"fields": {"summary": "另一个想改摘要的提案"}},
            rationale="同样基于 v1 的第二条提案。",
            evidence_msg_uids=[uids["short"]],
            run_id=run_id,
            idempotency_key="test:stale:2",
        ).id)

        # 模拟「别人先把对象改了一次」：entity 版本 1 -> 2，再批准 p_stale 让它变成 conflict。
        conn.execute("UPDATE objects SET version = 2, updated_at = ? WHERE id = ?", (NOW, entity_id))
        conflict = approval.approve(conn, ids["p_stale"], allowed_scope_ids=data_inbox.all_scope_ids(conn))
        assert conflict.outcome == "conflict", conflict
        return ids
    finally:
        conn.close()


def _fixture(*, with_proposals: bool = True):
    """临时目录 + 世界库 + 一个 TestClient（不占端口、不起 uvicorn）。"""
    tmp = scratch_dir(prefix="wxbot-studio-inbox-")
    ids = _seed(tmp / "world.db", with_proposals=with_proposals)
    cfg = _config(tmp)
    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    client = TestClient(app, base_url=BASE)
    return tmp, cfg, ids, client


def _csrf(client) -> str:
    """取 CSRF Cookie（GET 一次页面就会签发；中间件负责双提交比对）。"""
    client.get("/inbox")
    token = client.cookies.get(CSRF_COOKIE)
    assert token, "GET /inbox 应该签发 CSRF Cookie"
    return token


def _post(client, path: str, *, json_body: dict | None = None, accept_json: bool = False):
    """带 Origin + CSRF 双提交的写请求（不做浏览器跳转，便于断言 303 目标）。"""
    token = _csrf(client)
    headers = {"Origin": BASE, CSRF_HEADER: token}
    if accept_json:
        headers["Accept"] = "application/json"
    if json_body is not None:
        return client.post(path, headers=headers, json=json_body, follow_redirects=False)
    return client.post(path, headers=headers, follow_redirects=False)


def _row_containing(body: str, needle: str) -> str:
    """取出包含 needle 的那个 <tr>…</tr> 片段。"""
    start = body.find(needle)
    assert start >= 0, "页面上找不到 " + needle
    row_start = body.rfind("<tr>", 0, start)
    row_end = body.find("</tr>", start)
    assert row_start >= 0 and row_end > 0, "找不到 " + needle + " 所在的表格行"
    return body[row_start:row_end]


def _detail_links(body: str) -> list[str]:
    """页面里的提案详情链接（/inbox/<数字>）。"""
    return re.findall(r'href="/inbox/(\d+)(?:\?[^"]*)?"', body)


def _audit_count(path: Path) -> int:
    conn = db.connect(path, readonly=True)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0])
    finally:
        conn.close()


def _object_row(path: Path, object_id: int) -> dict:
    conn = db.connect(path, readonly=True)
    try:
        row = conn.execute("SELECT * FROM objects WHERE id = ?", (object_id,)).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def _proposal_row(path: Path, proposal_id: int) -> dict:
    conn = db.connect(path, readonly=True)
    try:
        row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()



# ── 列表页 ────────────────────────────────────────────────────────────────
def test_list_shows_pending_and_conflict_rows():
    """待审 3 条 + 冲突 1 条各一行；冲突排最前面（它需要人先看）。"""
    _tmp, _cfg, ids, client = _fixture()
    response = client.get("/inbox")
    assert response.status_code == 200, response.text[:300]
    body = response.text
    assert "待审提案" in body
    links = _detail_links(body)
    assert len(links) == 4, "4 条待处理提案应有 4 条详情链接：" + str(links)
    for key in ("p_create", "p_update", "p_stale", "p_stale2"):
        assert str(ids[key]) in links, "列表缺少提案 " + key
    assert links[0] == str(ids["p_stale"]), "冲突行必须排在最前：" + str(links)


def test_list_row_shows_action_target_run_evidence_and_time():
    """每行都要有：动作类型、目标（新建 / 对象名）、来源 run、证据条数、创建时间。"""
    tmp, _cfg, ids, client = _fixture()
    body = client.get("/inbox").text

    create_row = _row_containing(body, 'href="/inbox/' + str(ids["p_create"]) + '"')
    assert "新建对象" in create_row, "动作类型要翻成中文：" + create_row
    assert "新建" in create_row, "create_object 的目标列应写「新建」：" + create_row
    assert "作品" in create_row, "目标列应带上对象类型（作品）：" + create_row
    assert 'class="num">2</td>' in create_row, "证据条数应为 2：" + create_row
    assert "cur_test_0001" in create_row, "要显示来源 curator_run：" + create_row
    created_at = _proposal_row(tmp / "world.db", ids["p_create"])["created_at"]
    expected_time = (
        datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
        .astimezone(TZ)
        .strftime("%m-%d %H:%M")
    )
    assert expected_time in create_row, "创建时间要按本地时区显示：" + create_row

    update_row = _row_containing(body, 'href="/inbox/' + str(ids["p_update"]) + '"')
    assert "修改对象" in update_row
    assert "《测试长篇》" in update_row, "目标列应显示对象名：" + update_row
    assert "v1" in update_row, "要显示基线版本：" + update_row
    assert 'class="num">1</td>' in update_row


def test_conflict_row_is_red_tagged_and_states_versions():
    """冲突行：红色 tag-conflict + 行尾「版本冲突：基于 vN，当前 vM」。"""
    _tmp, _cfg, ids, client = _fixture()
    row = _row_containing(client.get("/inbox").text, 'href="/inbox/' + str(ids["p_stale"]) + '"')
    assert "tag-conflict" in row, "冲突行要用红色 tag：" + row
    assert "版本冲突：基于 v1，当前 v2" in row, "行尾要写清哪两版：" + row


def test_pagination_is_20_per_page_and_shows_total():
    """每页 20 条；页面显示总数与页码；越界页码贴到最后一页。"""
    tmp, _cfg, ids, client = _fixture()
    conn = db.connect(tmp / "world.db")
    try:
        for index in range(21):
            proposals.create(
                conn,
                action_type="create_object",
                target_object_id=None,
                base_version=None,
                payload={
                    "object_type": "meme",
                    "scope_id": ids["group_scope"],
                    "fields": {"term": "分页测试梗" + str(index)},
                },
                rationale="批量造数据用于分页测试",
                evidence_msg_uids=[],
                idempotency_key="test:page:" + str(index),
            )
    finally:
        conn.close()

    first = client.get("/inbox").text
    assert len(_detail_links(first)) == 20, "每页 20 条"
    assert "共 25 条" in first, "要显示总数（3 待审 + 21 新 + 1 冲突）"
    assert "第 1/2 页" in first
    assert 'href="/inbox?page=2"' in first

    second = client.get("/inbox", params={"page": "2"}).text
    assert len(_detail_links(second)) == 5
    assert "第 2/2 页" in second
    assert 'href="/inbox?page=1"' in second

    beyond = client.get("/inbox", params={"page": "99"}).text
    assert "第 2/2 页" in beyond, "越界页码要贴到最后一页，不报错也不空白"


def test_empty_state_explains_and_links_to_curator_runs():
    """空态：一句人话 + 指向「管家」页看最近一次 Curator 运行。"""
    _tmp, _cfg, ids, client = _fixture(with_proposals=False)
    response = client.get("/inbox")
    assert response.status_code == 200
    body = response.text
    assert "现在没有待审提案" in body
    assert "查看最近一次整理" in body
    assert ids["run_id"] in body, "空态里要给出最近一次运行的 id"
    assert 'href="/curator-runs"' in body, "空态要能跳到「管家」页"


def test_missing_database_shows_error_instead_of_500():
    """库还没建时页面照开，把原因写清楚。"""
    tmp = scratch_dir(prefix="wxbot-studio-inbox-nodb-")
    cfg = _config(tmp)
    policy = AdminSecurityPolicy.from_config(cfg)
    client = TestClient(create_app(cfg, policy=policy), base_url=BASE)
    response = client.get("/inbox")
    assert response.status_code == 200, response.text[:300]
    assert "库文件不存在" in response.text
    assert "读取失败" in response.text


def test_list_query_is_a_single_select():
    """禁 N+1：列表页的每行（目标名 / 冲突版本 / 证据条数）都在一条 SQL 里算完。"""
    tmp, _cfg, _ids, _client = _fixture()
    conn = db.connect(tmp / "world.db", readonly=True)
    statements: list[str] = []
    try:
        conn.set_trace_callback(statements.append)
        rows = data_inbox.list_pending(conn)
        conn.set_trace_callback(None)
    finally:
        conn.close()
    selects = [sql for sql in statements if sql.strip().lower().startswith("select")]
    assert len(selects) == 1, "列表必须一条 SQL 出全部列，实际 " + str(len(selects)) + " 条"
    assert "proposal_evidence" in selects[0], "证据条数要由子查询聚合而来"
    assert len(rows) == 4


# ── 详情页 ────────────────────────────────────────────────────────────────
def test_detail_create_object_shows_fields_scope_and_rationale():
    """create_object：object_type + fields 每个键值 + 落库作用域名字（scope 2）。"""
    _tmp, _cfg, ids, client = _fixture()
    response = client.get("/inbox/" + str(ids["p_create"]))
    assert response.status_code == 200, response.text[:300]
    body = response.text
    assert "新建对象" in body
    assert "提案 #" + str(ids["p_create"]) in body
    assert "work" in body and "作品" in body
    assert GROUP_NAME in body, "要显示 scope 名字（scope 2 = 专业杀猪屠宰场）"
    assert "scope " + str(ids["group_scope"]) in body
    assert "《新提案的书》" in body, "fields 的值要逐项显示"
    assert "提案里写的概览" in body
    assert "群里连续多段长文都是同一部小说的分章正文" in body, "rationale 要显示全文"


def test_detail_update_object_shows_old_to_new_from_diff():
    """update_object：直接用服务端算的 diff_json.changes 渲染「旧值 → 新值」。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/inbox/" + str(ids["p_update"])).text
    assert "旧值" in body and "新值" in body
    assert "服务端 diff_json" in body, "有 changes 时应当说明来源"
    assert "《测试长篇》" in body and "《测试长篇·修订版》" in body
    assert "旧概览" in body and "新概览" in body
    assert "无法直接批准" not in body, "版本一致时不该出现冲突提示"


def test_detail_evidence_shows_uid_sender_time_and_full_excerpt():
    """证据：msg_uid / 角色 / excerpt 全文（折叠）+ 消息时间与发言人（JOIN messages）。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/inbox/" + str(ids["p_create"])).text
    assert ids["uids"]["long"] in body and ids["uids"]["short"] in body
    assert "成员甲" in body, "要显示那条消息的发言人（messages.sender_name）"
    assert "阿戊" in body
    assert "支持" in body, "证据角色 support 要翻成中文"
    assert "<details>" in body, "excerpt 要可折叠"
    assert "甲" * 200 in body, "excerpt 全文（服务端截 200 字）要完整显示"
    assert "甲" * 201 not in body, "超出 excerpt 的部分不该出现"
    expected = (
        datetime.fromtimestamp(ids["ts_long"] / 1000, tz=timezone.utc)
        .astimezone(TZ)
        .strftime("%m-%d %H:%M")
    )
    assert expected in body, "要显示那条消息的时间（ts_ms -> 本地时区）"


def test_detail_conflict_callout_says_approval_will_be_refused():
    """base_version 与当前 version 不一致：顶部 .callout-error 说明会被拒并标记 conflict。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/inbox/" + str(ids["p_stale"])).text
    assert 'callout callout-error' in body
    assert "版本冲突" in body
    assert "无法直接批准" in body
    assert "v1" in body and "v2" in body, "要写出基于 vN、当前 vM"


def test_detail_shows_source_run_and_is_404_for_missing():
    """详情页要能追到 curator_run；不存在 / 非数字一律 404（不是 500）。"""
    _tmp, _cfg, ids, client = _fixture()
    body = client.get("/inbox/" + str(ids["p_create"])).text
    assert ids["run_id"] in body
    assert "completed" in body
    assert GROUP_NAME in body

    missing = client.get("/inbox/999999")
    assert missing.status_code == 404 and "提案不存在" in missing.text
    bad = client.get("/inbox/not-a-number")
    assert bad.status_code == 404, "非数字 proposal_id 也要 404，而不是 422 白屏"


# ── 批准 / 拒绝 ────────────────────────────────────────────────────────────
def test_approve_lands_object_and_redirects_to_inbox():
    """批准 pending：303 回 /inbox?done=1&result=success&object=N，对象真的变了。"""
    tmp, _cfg, ids, client = _fixture()
    world = tmp / "world.db"
    before_audit = _audit_count(world)
    response = _post(client, "/inbox/" + str(ids["p_update"]) + "/approve")
    assert response.status_code == 303, response.text[:300]
    location = response.headers["location"]
    assert location.startswith("/inbox?done=1&result=success&object="), location
    landed = int(location.rsplit("=", 1)[1])
    assert landed == ids["work_id"]

    row = _object_row(world, ids["work_id"])
    assert int(row["version"]) == 2, "落地后 objects.version 要 +1"
    assert _proposal_row(world, ids["p_update"])["review_status"] == "approved"
    assert _audit_count(world) == before_audit + 1, "审批由 approval 写一条审计（本页不写）"

    conn = db.connect(world, readonly=True)
    try:
        title = conn.execute(
            "SELECT title FROM works WHERE object_id = ?", (ids["work_id"],)
        ).fetchone()[0]
    finally:
        conn.close()
    assert title == "《测试长篇·修订版》", "业务字段要真的写进工作库"

    page = client.get(location)
    assert page.status_code == 200
    assert "已落地" in page.text
    assert "对象 #" + str(ids["work_id"]) in page.text, "横幅要写「已落地，对象 #N」"


def test_approve_create_writes_object_audit_and_outbox():
    """新建类提案落地：objects/works 新行 + audit_logs + outbox_events（同一事务）。"""
    tmp, _cfg, ids, client = _fixture()
    world = tmp / "world.db"
    before_audit = _audit_count(world)
    response = _post(client, "/inbox/" + str(ids["p_create"]) + "/approve")
    assert response.status_code == 303
    landed = int(response.headers["location"].rsplit("=", 1)[1])

    conn = db.connect(world, readonly=True)
    try:
        title = conn.execute(
            "SELECT title FROM works WHERE object_id = ?", (landed,)
        ).fetchone()[0]
        scope_id = conn.execute(
            "SELECT scope_id FROM objects WHERE id = ?", (landed,)
        ).fetchone()[0]
        audit = conn.execute(
            "SELECT action, actor_type, proposal_id, to_version FROM audit_logs"
            " WHERE target_object_id = ?", (landed,)
        ).fetchall()
        outbox = conn.execute(
            "SELECT event_type FROM outbox_events WHERE aggregate_type = ? AND aggregate_id = ?",
            ("object", str(landed)),
        ).fetchall()
    finally:
        conn.close()

    assert title == "《新提案的书》"
    assert int(scope_id) == ids["group_scope"], "对象要落在提案写的作用域（scope 2）"
    assert len(audit) == 1, "一条提案落地只写一条审计"
    assert audit[0]["action"] == "create_object"
    assert audit[0]["actor_type"] == "owner"
    assert int(audit[0]["proposal_id"]) == ids["p_create"]
    assert int(audit[0]["to_version"]) >= 1
    assert outbox and outbox[0]["event_type"] == "upsert", "落地要进 outbox（索引同步靠它）"
    assert _audit_count(world) == before_audit + 1


def test_approve_conflict_marks_conflict_and_keeps_object_bytes():
    """版本冲突：提案标 conflict、对象不动、不写审计。"""
    tmp, _cfg, ids, client = _fixture()
    world = tmp / "world.db"
    before_audit = _audit_count(world)
    response = _post(client, "/inbox/" + str(ids["p_stale2"]) + "/approve")
    assert response.status_code == 303
    assert response.headers["location"] == (
        "/inbox/" + str(ids["p_stale2"]) + "?done=1&result=conflict"
    ), response.headers["location"]

    assert _proposal_row(world, ids["p_stale2"])["review_status"] == "conflict"
    entity = _object_row(world, ids["entity_id"])
    assert int(entity["version"]) == 2, "冲突不写对象，版本不许变"
    conn = db.connect(world, readonly=True)
    try:
        summary = conn.execute(
            "SELECT summary FROM entities WHERE object_id = ?", (ids["entity_id"],)
        ).fetchone()[0]
    finally:
        conn.close()
    assert summary == "旧摘要", "冲突时业务字段不许被改"
    assert _audit_count(world) == before_audit, "冲突不写审计"

    page = client.get(response.headers["location"])
    assert "版本冲突" in page.text
    assert "已标记 conflict，对象未改动" in page.text


def test_filter_history_and_decision_controls():
    _tmp, _cfg, ids, client = _fixture()
    create = str(ids["p_create"])
    update = str(ids["p_update"])
    stale = str(ids["p_stale2"])
    pending = client.get("/inbox?view=pending").text
    assert set(_detail_links(pending)) == {create, update, stale}
    assert 'data-description="#' + stale + ' ·' not in pending
    assert "《新提案的书》" in pending and GROUP_NAME in pending
    assert 'id="review-confirm"' in pending and 'id="inbox-approve-selected" disabled' in pending
    assert _detail_links(client.get("/inbox?view=conflict").text) == [str(ids["p_stale"])]
    detail = client.get("/inbox/" + update + "?view=pending&page=1").text
    assert 'href="/inbox?page=1&amp;view=pending"' in detail
    assert 'id="review-note" maxlength="500"' in detail
    assert 'href="/lineage/' + str(ids["work_id"]) + '"' in detail
    answer = _post(client, "/inbox/" + update + "/approve",
                   json_body={"note": "已核验标题"}, accept_json=True)
    assert answer.json()["outcome"] == "success"
    history = client.get("/inbox?view=handled").text
    assert _detail_links(history) == [update] and 'name="proposal"' not in history
    approved = client.get("/inbox/" + update).text
    assert "已核验标题" in approved and "无法直接批准" not in approved
    assert 'id="review-confirm"' not in approved and 'id="inbox-approve"' not in approved


def test_reject_marks_rejected_without_audit_or_object_change():
    """拒绝：只改提案状态（不写审计、不动对象）。"""
    tmp, _cfg, ids, client = _fixture()
    world = tmp / "world.db"
    before_audit = _audit_count(world)
    response = _post(client, "/inbox/" + str(ids["p_create"]) + "/reject")
    assert response.status_code == 303
    assert response.headers["location"] == "/inbox?done=1&result=rejected"

    row = _proposal_row(world, ids["p_create"])
    assert row["review_status"] == "rejected"
    assert row["reviewed_by"] == "owner"
    assert "人工拒绝" in str(row["review_note"]), "理由要进 review_note：" + str(row["review_note"])
    assert _audit_count(world) == before_audit, "拒绝不写 audit_logs"

    conn = db.connect(world, readonly=True)
    try:
        created = conn.execute(
            "SELECT COUNT(*) FROM works WHERE title = ?", ("《新提案的书》",)
        ).fetchone()[0]
    finally:
        conn.close()
    assert created == 0, "拒绝不许创建对象"

    page = client.get(response.headers["location"])
    assert "已拒绝" in page.text


def test_second_approve_reports_not_pending():
    """同一条批准两次：第二次是 not_pending，页面给出中文解释。"""
    _tmp, _cfg, ids, client = _fixture()
    first = _post(client, "/inbox/" + str(ids["p_update"]) + "/approve")
    assert first.status_code == 303
    second = _post(client, "/inbox/" + str(ids["p_update"]) + "/approve")
    assert second.status_code == 303
    assert second.headers["location"] == (
        "/inbox/" + str(ids["p_update"]) + "?done=1&result=failed&code=not_pending"
    ), second.headers["location"]
    page = client.get(second.headers["location"])
    assert "没落地" in page.text
    assert "已经不是待审状态" in page.text


def test_approve_passes_owner_and_explicit_scope_ids():
    """路由必须显式交出 allowed_scope_ids（本机管理员 = 库里全部 scope），而不是 None。"""
    tmp, _cfg, ids, client = _fixture()
    captured: dict = {}
    original = approval.approve

    def fake(conn, proposal_id, **kwargs):
        captured["proposal_id"] = proposal_id
        captured.update(kwargs)
        return approval.ApprovalResult(int(proposal_id), "success", "", "已落地", object_id=4242)

    approval.approve = fake
    try:
        response = _post(client, "/inbox/" + str(ids["p_create"]) + "/approve")
    finally:
        approval.approve = original

    assert response.status_code == 303
    assert response.headers["location"] == "/inbox?done=1&result=success&object=4242"
    assert captured["proposal_id"] == ids["p_create"]
    scope_ids = captured["allowed_scope_ids"]
    assert scope_ids is not None, "allowed_scope_ids 不能传 None（显式列出库里的 scope）"
    assert sorted(int(x) for x in scope_ids) == sorted([
        ids["global_scope"],
        ids["group_scope"],
        ids["account_scope"],
    ])
    assert captured["actor_type"] == "owner"
    assert captured["actor_id"] == "owner"
    assert captured["note"], "人工操作要留一句 note"


def test_approve_json_response_for_frontend():
    """前端用 AdminUI.api（Accept: application/json）调用时给 JSON + 跳转目标。"""
    _tmp, _cfg, ids, client = _fixture()
    response = _post(client, "/inbox/" + str(ids["p_create"]) + "/approve", accept_json=True)
    assert response.status_code == 200, response.text[:300]
    data = response.json()
    assert data["ok"] is True
    assert data["outcome"] == "success"
    assert data["redirect"].startswith("/inbox?done=1&result=success&object=")
    assert data["text"].startswith("已落地，对象 #")
    assert data["flash"]["detail"].startswith("对象 #")


def test_flash_mapping_covers_contract_codes():
    """失败码 -> 中文解释：契约 §3.5 的五个码 + 本页两个 IO 码都要有人话。"""
    expected = {
        "not_pending": "已经不是待审状态",
        "not_found": "找不到",
        "scope_denied": "作用域",
        "schema_invalid": "字段校验",
        "payload_action_mismatch": "形状",
        "apply_failed": "事务已回滚",
        "db_missing": "世界库不存在",
    }
    for code, snippet in expected.items():
        item = inbox_router.flash("failed", code)
        assert item["kind"] == "error", code
        assert snippet in item["detail"], code + " -> " + item["detail"]

    assert inbox_router.flash("success", object_id=12)["detail"] == "对象 #12"
    assert "已标记 conflict" in inbox_router.flash("conflict")["detail"]
    assert inbox_router.flash("rejected")["detail"].startswith("提案已标记 rejected")


def test_write_routes_reject_missing_csrf_and_origin():
    """CSRF 双提交与 Origin 由中间件强制：缺一个就 403，路由本身不写鉴权。"""
    _tmp, _cfg, ids, client = _fixture()
    client.get("/inbox")
    token = client.cookies.get(CSRF_COOKIE)
    assert token

    no_origin = client.post(
        "/inbox/" + str(ids["p_create"]) + "/approve", headers={CSRF_HEADER: token}
    )
    assert no_origin.status_code == 403
    assert no_origin.json()["error"] == "origin_missing"

    client.cookies.clear()
    client.get("/inbox")
    no_csrf = client.post(
        "/inbox/" + str(ids["p_create"]) + "/approve", headers={"Origin": BASE}
    )
    assert no_csrf.status_code == 403
    assert no_csrf.json()["error"] == "csrf_missing"

    batch = client.post(
        "/inbox/approve", headers={"Origin": BASE}, json={"proposal_ids": [ids["p_create"]]}
    )
    assert batch.status_code == 403


# ── 批量批准 ──────────────────────────────────────────────────────────────
def test_batch_approves_each_item_independently():
    """一条成功 + 一条冲突：逐条结果，成功那条照样落地（不是全回滚）。"""
    tmp, _cfg, ids, client = _fixture()
    world = tmp / "world.db"
    response = _post(
        client,
        "/inbox/approve",
        json_body={"proposal_ids": [ids["p_create"], ids["p_stale2"]]},
        accept_json=True,
    )
    assert response.status_code == 200, response.text[:300]
    data = response.json()
    assert data["counts"] == {"success": 1, "conflict": 1, "failed": 0}, data["counts"]
    assert [item["proposal_id"] for item in data["items"]] == [ids["p_create"], ids["p_stale2"]]
    assert data["items"][0]["outcome"] == "success"
    assert data["items"][0]["text"].startswith("已落地，对象 #")
    assert data["items"][1]["outcome"] == "conflict"
    assert "对象未改动" in data["items"][1]["text"]

    conn = db.connect(world, readonly=True)
    try:
        created = conn.execute(
            "SELECT COUNT(*) FROM works WHERE title = ?", ("《新提案的书》",)
        ).fetchone()[0]
        summary = conn.execute(
            "SELECT summary FROM entities WHERE object_id = ?", (ids["entity_id"],)
        ).fetchone()[0]
    finally:
        conn.close()
    assert created == 1, "成功那条要真的落地（批量不是全回滚）"
    assert summary == "旧摘要", "冲突那条不许动对象"
    assert _proposal_row(world, ids["p_stale2"])["review_status"] == "conflict"


def test_batch_keeps_going_when_one_item_fails():
    """先单独批准 p_update，再批量带上它：一条 failed(not_pending) 不影响另一条成功。"""
    tmp, _cfg, ids, client = _fixture()
    assert _post(client, "/inbox/" + str(ids["p_update"]) + "/approve").status_code == 303

    response = _post(
        client,
        "/inbox/approve",
        json_body={"proposal_ids": [ids["p_update"], ids["p_create"]]},
        accept_json=True,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["counts"]["failed"] == 1
    assert data["counts"]["success"] == 1
    failed = [item for item in data["items"] if item["outcome"] == "failed"][0]
    assert failed["code"] == "not_pending"
    assert "已经不是待审状态" in failed["text"]

    conn = db.connect(tmp / "world.db", readonly=True)
    try:
        created = conn.execute(
            "SELECT COUNT(*) FROM works WHERE title = ?", ("《新提案的书》",)
        ).fetchone()[0]
    finally:
        conn.close()
    assert created == 1, "一条失败不许把同批的成功回滚掉"


def test_batch_without_selection_returns_chinese_explanation():
    """没选任何提案：400 + 中文说明（不是空指针 500）。"""
    _tmp, _cfg, _ids, client = _fixture()
    response = _post(client, "/inbox/approve", json_body={"proposal_ids": []}, accept_json=True)
    assert response.status_code == 400
    data = response.json()
    assert data["error"] == "no_selection"
    assert "没有选中" in data["message"]


# ── 安全与只读 ────────────────────────────────────────────────────────────
def test_pages_are_csp_safe_and_nav_is_active():
    """CSP 是 style-src/script-src self：禁内联 style、禁内联脚本；导航里收件箱是活链接。"""
    _tmp, _cfg, ids, client = _fixture()
    for path in ("/inbox", "/inbox/" + str(ids["p_create"])):
        body = client.get(path).text
        assert 'style="' not in body, path + " 出现了内联 style（CSP 会拦掉）"
        assert " onclick=" not in body and " onload=" not in body, path + " 出现了内联事件"
        assert body.count("<script") == 2, path + " 只该有两个外链脚本（admin.js + inbox.js）"
        assert re.search(r'<script src="/static/inbox[.]js[?]v=[a-f0-9]{12}"></script>', body)
        assert '<a class="nav-link is-active" href="/inbox" aria-current="page"' in body, (
            path + " 导航未激活"
        )


def test_read_only_pages_do_not_modify_world_db():
    """只读页面（列表 + 详情 + 404）前后 world.db 字节完全一致。"""
    tmp, _cfg, ids, client = _fixture()
    path = tmp / "world.db"
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    client.get("/inbox")
    client.get("/inbox", params={"page": "2"})
    client.get("/inbox/" + str(ids["p_create"]))
    client.get("/inbox/" + str(ids["p_stale"]))
    client.get("/inbox/999999")
    after = hashlib.sha256(path.read_bytes()).hexdigest()
    assert before == after, "收件箱的只读页面不得写 world.db"
    wal = tmp / "world.db-wal"
    assert (wal.stat().st_size if wal.exists() else 0) == 0, "只读访问不该向 WAL 写入任何页"


def test_evidence_hides_wxid_when_it_equals_nickname():
    """真实数据里 sender_wxid 有时就是昵称：页面上不该出现两个一模一样的名字。"""
    tmp, _cfg, ids, client = _fixture()
    conn = db.connect(tmp / "world.db")
    try:
        conn.execute(
            "INSERT INTO messages(msg_uid, group_scope_id, sender_wxid, sender_name,"
            " content, ts_ms, created_at) VALUES(?, ?, ?, ?, ?, ?, ?)",
            ("h1:same_name_uid", ids["group_scope"], "阿戊", "阿戊", "同名的证据原文", ids["ts_short"], NOW),
        )
        conn.execute(
            "INSERT INTO proposal_evidence(proposal_id, msg_uid, evidence_role, excerpt, source_order)"
            " VALUES(?, ?, ?, ?, ?)",
            (ids["p_update"], "h1:same_name_uid", "support", "同名的证据原文", 9),
        )
    finally:
        conn.close()

    body = client.get("/inbox/" + str(ids["p_update"])).text
    assert "同名的证据原文" in body
    after_uid = body.split("h1:same_name_uid")[-1].split("</details>")[0]
    assert after_uid.count("阿戊") == 1, "昵称与 wxid 相同时不该重复显示：" + after_uid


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