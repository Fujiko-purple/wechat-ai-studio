"""tests.integration · W8 端到端验收（在页面上从「待审」走到「可查」）。

这一条测试只证明一件事：**四页接起来能走完一个知识的生命周期**——
Curator 出提案 → 收件箱批准 → 对象落地 → 百科页能查到它 → 血缘页能查到这次改动。

覆盖：
- 收件箱：列表有它、详情显示 payload 与证据、批准后 303 + 状态 approved
- 百科页：/wiki/{id} 显示这条新对象（名字、类型、作用域）
- 血缘页：/lineage/{id} 显示 create_object 审计行（actor=owner）
- 拒绝：只改状态，不产生对象、不写审计
- 安全：批准接口缺 CSRF/Origin 一律 403（不能被别的站悄悄点批准）

可直接运行：python tests/integration/test_e2e_governance_ui.py
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from wxbot_studio.admin.app import create_app  # noqa: E402
from wxbot_studio.admin.security import CSRF_COOKIE, CSRF_HEADER, AdminSecurityPolicy  # noqa: E402
from wxbot_studio.core.config import Config  # noqa: E402
from wxbot_studio.ontology import proposals  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

TS = "2026-12-10T00:00:00Z"
LONG = "第一章·古人再临\n" + "一处幽林中，一个七八岁的孩子正在奔跑。" * 20


def _world():
    """临时 world.db：Global + 账号 + 主群 + 一条群消息。"""
    tmp = scratch_dir(prefix="wxbot-studio-e2e-ui-")
    conn = db.connect(tmp / "world.db")
    schema_world.init(conn)
    ids = {"global": schema_world.ensure_global_scope(conn)}
    for scope_type, key in (("account", "acc-1"), ("group", "g1@chatroom")):
        conn.execute(
            "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)",
            (scope_type, key, TS),
        )
        ids[key] = int(conn.execute("SELECT id FROM scopes WHERE scope_key=?", (key,)).fetchone()[0])
    conn.execute(
        "INSERT INTO accounts(scope_id, scope_type, account_id, subject_wxid, display_name, created_at, updated_at)"
        " VALUES(?, 'account', 'acc-1', 'wxid_bot', '示例助手', ?, ?)",
        (ids["acc-1"], TS, TS),
    )
    conn.execute(
        "INSERT INTO groups(scope_id, wx_group_id, name, created_at, updated_at) VALUES(?,?,?,?,?)",
        (ids["g1@chatroom"], "g1@chatroom", "主群", TS, TS),
    )
    conn.execute(
        "INSERT INTO messages(msg_uid, group_scope_id, sender_name, content, ts_ms, created_at)"
        " VALUES('m:1', ?, '伙伴', ?, ?, ?)",
        (ids["g1@chatroom"], LONG, 1700000000000, TS),
    )
    return conn, ids, tmp


def _client(tmp: Path):
    cfg = Config(
        raw={
            "app": {"name": "wxbot-studio-e2e", "environment": "test", "timezone": "Asia/Shanghai"},
            "paths": {"world_db": str(tmp / "world.db"), "index_db": str(tmp / "index.db"),
                      "backup_dir": str(tmp / "backups")},
            "admin": {"host": "127.0.0.1", "port": 8889, "access_token": "",
                      "allowed_origins": ["http://127.0.0.1:8889"]},
        },
        sources=(),
        base_dir=tmp,
    )
    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    return TestClient(app, base_url="http://127.0.0.1:8889"), cfg


def _make_proposal(conn, ids, *, key="e2e:1", title="《示例作品07》（小说）"):
    """用真 proposals.create 造一条提案（不碰正式对象）。"""
    return proposals.create(
        conn,
        action_type="create_object",
        target_object_id=None,
        base_version=None,
        payload={
            "object_type": "work",
            "scope_id": ids["g1@chatroom"],
            "fields": {"title": title, "work_type": "novel"},
        },
        rationale="群内连续多段长文是同一部小说的分章正文",
        evidence_msg_uids=["m:1"],
        idempotency_key=key,
    ).id


def _count(conn, sql, params=()):
    return int(conn.execute(sql, params).fetchone()[0])


def test_full_lifecycle_through_the_pages():
    conn, ids, tmp = _world()
    try:
        proposal_id = _make_proposal(conn, ids)
        client, _cfg = _client(tmp)

        # ① 收件箱列表里有它
        listing = client.get("/inbox")
        assert listing.status_code == 200
        assert "/inbox/" + str(proposal_id) in listing.text, "列表里应该有这条提案"

        # ② 详情：payload 字段与证据都渲染出来
        detail = client.get("/inbox/" + str(proposal_id))
        assert detail.status_code == 200
        assert "《示例作品07》（小说）" in detail.text, "要在页面上看到将创建的对象名"
        assert "m:1" in detail.text, "证据要能看到 msg_uid"
        assert "长文" in detail.text or "分章" in detail.text, "rationale 要能读到"

        # ③ 批准（带 CSRF 双提交）。token 由只读请求下发到 Cookie，再回填到请求头。
        probe = client.get("/")
        token = probe.cookies.get(CSRF_COOKIE) or client.cookies.get(CSRF_COOKIE) or ""
        assert token, "只读请求必须下发 CSRF Cookie，否则批准没法双提交"
        approved = client.post(
            "/inbox/" + str(proposal_id) + "/approve",
            headers={"Origin": "http://127.0.0.1:8889", CSRF_HEADER: token},
            follow_redirects=False,
        )
        assert approved.status_code in (302, 303), approved.status_code
        conn2 = db.connect(tmp / "world.db", readonly=True)
        try:
            assert conn2.execute(
                "SELECT review_status FROM proposals WHERE id=?", (proposal_id,)
            ).fetchone()[0] == "approved"
            row = conn2.execute(
                "SELECT o.id FROM objects o JOIN works w ON w.object_id=o.id WHERE w.title=?",
                ("《示例作品07》（小说）",),
            ).fetchone()
            assert row is not None, "批准后对象应当真的建出来"
            new_id = int(row[0])
            assert _count(conn2, "SELECT COUNT(*) FROM audit_logs WHERE target_object_id=?", (new_id,)) == 1
            assert conn2.execute(
                "SELECT actor_type FROM audit_logs WHERE target_object_id=?", (new_id,)
            ).fetchone()[0] == "owner"
        finally:
            conn2.close()

        # ④ 百科页能查到它
        wiki = client.get("/wiki/" + str(new_id))
        assert wiki.status_code == 200, wiki.status_code
        assert "《示例作品07》（小说）" in wiki.text
        assert "主群" in wiki.text, "要显示它落在哪个作用域"

        # ⑤ 血缘页能看到这次改动
        lineage = client.get("/lineage/" + str(new_id))
        assert lineage.status_code == 200, lineage.status_code
        assert "create_object" in lineage.text, "审计行要出现在时间线上"
        assert "owner" in lineage.text
    finally:
        conn.close()


def test_reject_only_changes_status():
    conn, ids, tmp = _world()
    try:
        proposal_id = _make_proposal(conn, ids, key="e2e:2")
        client, _cfg = _client(tmp)
        token = client.get("/").cookies.get(CSRF_COOKIE)
        resp = client.post(
            "/inbox/" + str(proposal_id) + "/reject",
            headers={"Origin": "http://127.0.0.1:8889", CSRF_HEADER: token},
            data={"note": "标题是猜的"},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        conn2 = db.connect(tmp / "world.db", readonly=True)
        try:
            assert conn2.execute(
                "SELECT review_status FROM proposals WHERE id=?", (proposal_id,)
            ).fetchone()[0] == "rejected"
            assert _count(conn2, "SELECT COUNT(*) FROM works") == 0, "拒绝不许建对象"
            assert _count(conn2, "SELECT COUNT(*) FROM audit_logs") == 0, "拒绝不写审计"
        finally:
            conn2.close()
    finally:
        conn.close()


def test_approve_requires_csrf_and_origin():
    conn, ids, tmp = _world()
    try:
        proposal_id = _make_proposal(conn, ids, key="e2e:3")
        client, _cfg = _client(tmp)
        path = "/inbox/" + str(proposal_id) + "/approve"

        assert client.post(path).status_code == 403, "缺 Origin 必须 403"
        client.cookies.clear()
        assert client.post(path, headers={"Origin": "http://127.0.0.1:8889"}).status_code == 403, "缺 CSRF 必须 403"
        assert client.post(path, headers={"Origin": "http://evil.com"}).status_code == 403

        conn2 = db.connect(tmp / "world.db", readonly=True)
        try:
            assert conn2.execute(
                "SELECT review_status FROM proposals WHERE id=?", (proposal_id,)
            ).fetchone()[0] == "pending", "被拒的请求不能改变提案状态"
            assert _count(conn2, "SELECT COUNT(*) FROM works") == 0
        finally:
            conn2.close()
    finally:
        conn.close()


def test_all_nav_pages_open_on_this_dataset():
    """七页在同一个库上都开得起来（页面之间不许互相拖垮）。"""
    conn, ids, tmp = _world()
    try:
        _make_proposal(conn, ids, key="e2e:4")
        client, _cfg = _client(tmp)
        for path in ("/", "/bookshelf", "/traces", "/ops", "/wiki", "/lineage", "/curator-runs", "/inbox"):
            resp = client.get(path)
            assert resp.status_code == 200, path + " -> " + str(resp.status_code)
    finally:
        conn.close()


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
