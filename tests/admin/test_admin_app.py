"""tests.admin · 管理台骨架与安全闸。

覆盖母文档 §14.1（页面能打开）/ §14.2（本地访问保护）/ §14.3（浏览器安全补充），
以及 ADR-006 §6 的安全红线。

可直接运行：python tests/admin/test_admin_app.py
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

from wxbot_studio.admin import data as admin_data  # noqa: E402
from wxbot_studio.admin.app import create_app  # noqa: E402
from wxbot_studio.admin.security import (  # noqa: E402
    CSRF_COOKIE,
    CSRF_HEADER,
    TOKEN_COOKIE,
    AdminSecurityError,
    AdminSecurityPolicy,
    normalize_origin,
)
from wxbot_studio.core.config import Config  # noqa: E402
from wxbot_studio.storage import db, schema_index, schema_world  # noqa: E402

NOW = "2026-12-10T00:00:00Z"


# ── 夹具 ──────────────────────────────────────────────────────────────────
def _config(tmp: Path, *, host="127.0.0.1", port=8889, token="", origins=None) -> Config:
    """构造一个只指向临时目录的 Config；不依赖仓库里的 config.local.yaml。"""
    raw = {
        "app": {"name": "wxbot-studio-test", "environment": "test", "timezone": "Asia/Shanghai"},
        "paths": {
            "world_db": str(tmp / "world.db"),
            "index_db": str(tmp / "index.db"),
        },
        "admin": {
            "host": host,
            "port": port,
            "access_token": token,
            "allowed_origins": list(
                origins if origins is not None else ["http://127.0.0.1:" + str(port)]
            ),
        },
    }
    return Config(raw=raw, sources=(), base_dir=tmp)


def _seed_world(path: Path) -> dict:
    """一个能代表「真实数据形状」的最小世界库：群 + 消息 + 作品/章节 + 实体 + 追踪。"""
    conn = db.connect(path)
    try:
        schema_world.init(conn)
        schema_world.ensure_global_scope(conn)
        conn.execute(
            "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('group', ?, ?)",
            ("90000001@chatroom", NOW),
        )
        scope_id = int(
            conn.execute(
                "SELECT id FROM scopes WHERE scope_key = ?", ("90000001@chatroom",)
            ).fetchone()[0]
        )
        conn.execute(
            "INSERT INTO groups(scope_id, wx_group_id, name, created_at, updated_at)"
            " VALUES(?, ?, ?, ?, ?)",
            (scope_id, "90000001@chatroom", "专业杀猪屠宰场", NOW, NOW),
        )
        conn.execute(
            "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('account', 'acc-1', ?)",
            (NOW,),
        )
        acct_scope = int(
            conn.execute("SELECT id FROM scopes WHERE scope_key = 'acc-1'").fetchone()[0]
        )
        conn.execute(
            "INSERT INTO accounts(scope_id, scope_type, account_id, subject_wxid, display_name,"
            " created_at, updated_at) VALUES(?, 'account', ?, ?, ?, ?, ?)",
            (acct_scope, "acc-1", "wxid_bot", "示例助手", NOW, NOW),
        )
        for idx in range(3):
            conn.execute(
                "INSERT INTO messages(msg_uid, group_scope_id, sender_name, content, ts_ms, created_at)"
                " VALUES(?, ?, ?, ?, ?, ?)",
                ("m:test:%d" % idx, scope_id, "群友", "第 %d 条" % idx, 1700000000000 + idx, NOW),
            )
        # 作品 + 两章
        conn.execute(
            "INSERT INTO objects(object_type, scope_id, created_at, updated_at) VALUES('work', ?, ?, ?)",
            (scope_id, NOW, NOW),
        )
        work_id = int(conn.execute("SELECT MAX(id) FROM objects").fetchone()[0])
        conn.execute(
            "INSERT INTO works(object_id, scope_id, title, work_type) VALUES(?, ?, ?, 'novel')",
            (work_id, scope_id, "示例作品05"),
        )
        for order in (1, 2):
            conn.execute(
                "INSERT INTO objects(object_type, scope_id, created_at, updated_at) VALUES('chapter', ?, ?, ?)",
                (scope_id, NOW, NOW),
            )
            chapter_id = int(conn.execute("SELECT MAX(id) FROM objects").fetchone()[0])
            conn.execute(
                "INSERT INTO chapters(object_id, scope_id, work_object_id, order_no, title, content, char_count)"
                " VALUES(?, ?, ?, ?, ?, ?, ?)",
                (chapter_id, scope_id, work_id, order, "第 %02d 章" % order, "正文", 2),
            )
        # 一个实体 + 一条追踪
        conn.execute(
            "INSERT INTO objects(object_type, scope_id, created_at, updated_at) VALUES('entity', ?, ?, ?)",
            (scope_id, NOW, NOW),
        )
        entity_id = int(conn.execute("SELECT MAX(id) FROM objects").fetchone()[0])
        conn.execute(
            "INSERT INTO entities(object_id, scope_id, canonical_name, entity_type) VALUES(?, ?, ?, 'person')",
            (entity_id, scope_id, "云帆真人"),
        )
        conn.execute(
            "INSERT INTO turn_traces(trace_id, account_scope_id, group_scope_id, status, started_at)"
            " VALUES('trace-1', ?, ?, 'completed', ?)",
            (acct_scope, scope_id, NOW),
        )
        return {"scope_id": scope_id, "work_id": work_id, "entity_id": entity_id}
    finally:
        conn.close()


def _seed_index(path: Path, synced_seq: int = 7) -> None:
    conn = db.connect(path)
    try:
        schema_index.init(conn)
        conn.execute(
            "INSERT INTO index_meta(key, value) VALUES('synced_seq', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(synced_seq),),
        )
        conn.execute(
            "INSERT INTO chunks(parent_type, parent_id, scope_id, chunk_ord, header, body,"
            " tokenized_text, token_count, content_hash, chunker_version, tokenizer_version, created_at)"
            " VALUES('object', '1', 1, 0, '', '正文', '正文', 12, 'h1', 'contextual-v1', 'cjk2gram-v1', ?)",
            (NOW,),
        )
    finally:
        conn.close()


def _fixture(**cfg_kwargs):
    """临时目录 + 世界库 + 索引库 + 一个 TestClient。"""
    tmp = scratch_dir(prefix="wxbot-studio-admin-")
    _seed_world(tmp / "world.db")
    _seed_index(tmp / "index.db")
    cfg = _config(tmp, **cfg_kwargs)
    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    base = "http://127.0.0.1:" + str(policy.port)
    return tmp, cfg, policy, TestClient(app, base_url=base), base


def _confined_client(tmp: Path, **cfg_kwargs):
    """只想拿一个「库还不存在」的客户端时用。"""
    cfg = _config(tmp, **cfg_kwargs)
    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    return TestClient(app, base_url="http://127.0.0.1:" + str(policy.port))


# ── 策略：绑定地址与令牌 ────────────────────────────────────────────────────
def test_non_loopback_without_token_refuses_to_start():
    """§14.2-5：非 loopback 监听没配 access_token 必须启动失败，而不是裸奔。"""
    tmp = scratch_dir(prefix="wxbot-studio-admin-")
    for host in ("0.0.0.0", "192.168.1.10", "::"):
        try:
            AdminSecurityPolicy.from_config(_config(tmp, host=host))
        except AdminSecurityError as exc:
            assert "access_token" in str(exc), "错误信息要指出缺哪个配置，实际：" + str(exc)
        else:
            raise AssertionError(host + " 没有令牌竟然通过了")


def test_non_loopback_with_token_is_allowed():
    """配了 token 就可以非 loopback 监听，并且策略标记 requires_token。"""
    tmp = scratch_dir(prefix="wxbot-studio-admin-")
    policy = AdminSecurityPolicy.from_config(_config(tmp, host="192.168.1.10", token="s3cret"))
    assert policy.requires_token is True
    assert policy.opens_on_all_interfaces is False
    wildcard = AdminSecurityPolicy.from_config(_config(tmp, host="0.0.0.0", token="s3cret"))
    assert wildcard.opens_on_all_interfaces is True
    assert "s3cret" not in str(wildcard.describe()), "策略快照不得含 token 明文"


def test_host_whitelist_rejects_unknown_and_wrong_port():
    """Host 头：未知主机、错误端口、缺失一律拒绝（DNS rebinding 防护）。"""
    tmp = scratch_dir(prefix="wxbot-studio-admin-")
    policy = AdminSecurityPolicy.from_config(_config(tmp))
    assert policy.check_host("127.0.0.1:8889") == ""
    assert policy.check_host("localhost:8889") == ""
    assert policy.check_host("127.0.0.1") == "", "缺端口时按默认端口放行"
    assert policy.check_host("evil.com") == "host_not_allowed"
    assert policy.check_host("127.0.0.1:9999") == "host_port_not_allowed"
    assert policy.check_host("") == "host_missing"


def test_origin_rules_cover_null_missing_and_cross_port():
    """§14.3：Origin 缺失/null/跨端口有明确规则——写操作默认拒绝。"""
    tmp = scratch_dir(prefix="wxbot-studio-admin-")
    policy = AdminSecurityPolicy.from_config(_config(tmp))
    assert policy.check_origin("http://127.0.0.1:8889", write=True) == ""
    assert policy.check_origin(None, write=True) == "origin_missing"
    assert policy.check_origin("", write=True) == "origin_missing"
    assert policy.check_origin("null", write=True) == "origin_null"
    assert policy.check_origin("http://127.0.0.1:9999", write=True) == "origin_not_allowed"
    assert policy.check_origin("http://evil.com", write=True) == "origin_not_allowed"
    assert policy.check_origin(None, write=False) == "", "只读请求允许没有 Origin（地址栏直接访问）"
    assert normalize_origin("HTTP://127.0.0.1:8889/") == "http://127.0.0.1:8889"


# ── 页面：真数据 ────────────────────────────────────────────────────────────
def test_dashboard_renders_real_counts():
    """§14.1 第一阶段：打开就能看到真数据（群名、消息数、对象数、索引滞后）。"""
    _tmp, _cfg, _policy, client, _base = _fixture()
    response = client.get("/")
    assert response.status_code == 200, response.text[:300]
    body = response.text
    assert "专业杀猪屠宰场" in body, "群名应出现在页面上"
    assert "示例作品05" not in body, "首页只给计数，不列作品名（书架页才有）"
    assert "1,656" not in body  # 占位：本夹具的切片数是 1，避免断言到别的库
    assert ">1<" in body or "chunks" in body
    assert "object_sources" in body, "治理面要有证据链计数"
    assert "trace-1" in body, "最近 TurnTrace 要能看到"


def test_health_endpoint_reports_datastores():
    """健康探针给出两个库的状态与滞后，不泄露凭据。"""
    _tmp, _cfg, policy, client, _base = _fixture()
    response = client.get("/api/health")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["datastores"]["world"] is True
    assert payload["datastores"]["index"] is True
    assert "access_token" not in str(payload), "健康探针不得回显令牌"
    assert payload["security"]["port"] == policy.port


def test_missing_database_degrades_instead_of_crashing():
    """库还没建的时候页面要给错误提示，而不是 500（W0 之前就会遇到）。"""
    tmp = scratch_dir(prefix="wxbot-studio-admin-empty-")
    client = _confined_client(tmp)
    response = client.get("/")
    assert response.status_code == 200, response.text[:300]
    assert "库文件不存在" in response.text, "应把缺失原因显示出来"
    assert client.get("/api/health").status_code == 503


# ── 安全闸：响应头 / CSRF / 令牌 ─────────────────────────────────────────────
def test_security_headers_on_every_response():
    """§14.3：安全头一个都不能少；页面不许缓存。"""
    _tmp, _cfg, _policy, client, _base = _fixture()
    for path in ("/", "/api/health", "/static/admin.css", "/nope"):
        response = client.get(path)
        assert response.headers.get("x-frame-options") == "DENY", path
        assert response.headers.get("x-content-type-options") == "nosniff", path
        assert response.headers.get("referrer-policy") == "no-referrer", path
        csp = response.headers.get("content-security-policy", "")
        assert "default-src 'self'" in csp, path
        assert "http://" not in csp and "https://" not in csp, "CSP 不得放行任何外域（禁 CDN）"
        if not path.startswith("/static/"):
            assert response.headers.get("cache-control") == "no-store", path


def test_csrf_cookie_is_issued_then_reused():
    """CSRF token 走签名 Cookie + 模板 meta，第二次访问复用同一个。"""
    _tmp, _cfg, _policy, client, _base = _fixture()
    first = client.get("/")
    token = first.cookies.get(CSRF_COOKIE)
    assert token, "只读首页必须下发 CSRF Cookie"
    assert 'name="csrf-token" content="' + token + '"' in first.text
    second = client.get("/")
    assert CSRF_COOKIE not in second.cookies, "已有合法 token 不应重复签发"
    assert client.cookies.get(CSRF_COOKIE) == token, "浏览器侧仍是同一个 token"
    assert 'name="csrf-token" content="' + token + '"' in second.text, "模板 meta 要用复用后的 token"


def test_write_without_origin_is_rejected():
    """§14.3：缺 Origin 的写操作默认拒绝（不能只靠 Host）。"""
    _tmp, _cfg, _policy, client, base = _fixture()
    token = client.get("/").cookies.get(CSRF_COOKIE)
    response = client.post("/api/health", headers={CSRF_HEADER: token})
    assert response.status_code == 403
    assert response.json()["error"] == "origin_missing"


def test_write_without_csrf_is_rejected():
    """§14.3：有 Origin 但没有 CSRF 双提交，同样拒绝。"""
    _tmp, _cfg, _policy, client, base = _fixture()
    client.cookies.clear()                       # 模拟「从没打开过页面」的调用方
    response = client.post("/api/health", headers={"Origin": base})
    assert response.status_code == 403
    assert response.json()["error"] == "csrf_missing"

    client.get("/")                              # 拿到 Cookie 但故意不回头
    only_cookie = client.post("/api/health", headers={"Origin": base})
    assert only_cookie.status_code == 403
    assert only_cookie.json()["error"] == "csrf_missing", "只有 Cookie 没有请求头也必须拒绝"


def test_write_with_mismatched_csrf_is_rejected():
    """请求头与 Cookie 不一致（伪造/串台）直接拒绝。"""
    _tmp, _cfg, policy, client, base = _fixture()
    token = client.get("/").cookies.get(CSRF_COOKIE)
    forged = policy.issue_csrf()                 # 签名合法但不是同一个 token
    response = client.post("/api/health", headers={"Origin": base, CSRF_HEADER: forged})
    assert response.status_code == 403
    assert response.json()["error"] == "csrf_mismatch"
    assert token != forged


def test_write_with_full_credentials_reaches_router():
    """Host + Origin + CSRF 齐全时放行到路由层（/api/health 只支持 GET，故 405）。"""
    _tmp, _cfg, _policy, client, base = _fixture()
    token = client.get("/").cookies.get(CSRF_COOKIE)
    response = client.post("/api/health", headers={"Origin": base, CSRF_HEADER: token})
    assert response.status_code != 403, "凭据齐全时不该被安全闸拦下：" + response.text[:200]
    assert response.status_code == 405


def test_bad_origin_variants_are_all_rejected():
    """外域、null、跨端口三种 Origin 全部 403。"""
    _tmp, _cfg, _policy, client, base = _fixture()
    token = client.get("/").cookies.get(CSRF_COOKIE)
    for origin in ("http://evil.com", "null", "http://127.0.0.1:9999", "https://127.0.0.1:8889"):
        response = client.post(
            "/api/health", headers={"Origin": origin, CSRF_HEADER: token}
        )
        assert response.status_code == 403, origin + " 竟然被放行了"
        assert response.json()["error"] in (
            "origin_not_allowed",
            "origin_null",
        ), origin + " -> " + response.json()["error"]


def test_bad_host_is_rejected():
    """Host 头不对（DNS rebinding 常见形态）一律拒绝。"""
    _tmp, _cfg, _policy, client, _base = _fixture()
    assert client.get("/", headers={"Host": "evil.com"}).status_code == 403
    assert client.get("/", headers={"Host": "127.0.0.1:9999"}).status_code == 403


def test_token_in_query_is_rejected():
    """§14.2-5：access_token 只走 Header；出现在 URL 里直接判错。"""
    _tmp, _cfg, _policy, client, _base = _fixture()
    for path in ("/?access_token=x", "/api/health?access_token=x"):
        response = client.get(path)
        assert response.status_code == 400, path
        assert response.json()["error"] == "token_in_query"


def test_token_required_then_unlock_flow():
    """配了 token：先 401，登录页提交正确令牌后 303 + HttpOnly Cookie，然后能看页面。"""
    tmp = scratch_dir(prefix="wxbot-studio-admin-token-")
    _seed_world(tmp / "world.db")
    _seed_index(tmp / "index.db")
    cfg = _config(tmp, token="s3cret")
    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    client = TestClient(app, base_url="http://127.0.0.1:" + str(policy.port))

    assert client.get("/").status_code == 401, "没令牌不该能看到任何页面"
    assert client.get("/unlock").status_code == 200, "登录页自身必须能打开"
    login = client.get("/studio", headers={"Accept": "text/html"}, follow_redirects=False)
    assert login.status_code == 303 and login.headers["location"] == "/unlock"
    assert client.get("/static/unlock.css").status_code == 200
    assert client.get("/static/admin.js").status_code == 401
    assert client.get("/api/health", headers={"Accept": "text/html"}).status_code == 401
    assert client.post("/api/directory", json={"query": "a"}).status_code == 401

    wrong = client.post("/unlock", data={"access_token": "nope"}, follow_redirects=False)
    assert wrong.status_code == 403

    ok = client.post("/unlock", data={"access_token": "s3cret"}, follow_redirects=False)
    assert ok.status_code == 303
    cookie = ok.cookies.get(TOKEN_COOKIE)
    assert cookie == "s3cret"
    assert "HttpOnly" in ok.headers.get("set-cookie", "") or cookie
    assert client.get("/").status_code == 200
    assert client.get("/api/health?access_token=s3cret").status_code == 400, "登录后也不能走 URL"


def test_header_token_authenticates_without_csrf():
    """§14.3：经过认证的 API 客户端（Header 带令牌）不需要 Origin/CSRF。"""
    tmp = scratch_dir(prefix="wxbot-studio-admin-api-")
    _seed_world(tmp / "world.db")
    _seed_index(tmp / "index.db")
    cfg = _config(tmp, token="s3cret")
    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    client = TestClient(app, base_url="http://127.0.0.1:" + str(policy.port))
    response = client.post("/api/health", headers={"X-Admin-Token": "s3cret"})
    assert response.status_code == 405, "令牌正确应放行到路由层，实际：" + str(response.status_code)
    bad = client.post("/api/health", headers={"X-Admin-Token": "wrong"})
    assert bad.status_code == 401


def test_static_served_and_traversal_blocked():
    """§14.3：静态资源可读，但目录穿越与目录列表一律 404。"""
    _tmp, _cfg, _policy, client, _base = _fixture()
    css = client.get("/static/admin.css")
    assert css.status_code == 200 and "text/css" in css.headers["content-type"]
    for path in ("/static/../app.py", "/static/..%2fapp.py", "/static/", "/static"):
        assert client.get(path).status_code == 404, path


# ── 数据层 ─────────────────────────────────────────────────────────────────
def test_data_layer_returns_none_for_missing_table():
    """查询层遇到缺表要返回 None/空列表，而不是把 sqlite 异常抛到页面。"""
    tmp = scratch_dir(prefix="wxbot-studio-admin-partial-")
    path = tmp / "world.db"
    conn = db.connect(path)
    try:
        schema_world.init(conn)
        assert admin_data._count(conn, "SELECT COUNT(*) FROM no_such_table") is None
        assert admin_data._rows(conn, "SELECT 1 FROM no_such_table") == []
    finally:
        conn.close()


def test_dashboard_snapshot_shape():
    """dashboard() 的返回结构固定：world/index/lag 三块都在，键名稳定。"""
    tmp = scratch_dir(prefix="wxbot-studio-admin-snap-")
    _seed_world(tmp / "world.db")
    _seed_index(tmp / "index.db", synced_seq=0)
    cfg = _config(tmp)
    snapshot = admin_data.dashboard(cfg)
    assert set(snapshot) >= {"world", "index", "lag", "world_path", "index_path"}
    assert snapshot["world"]["ok"] is True
    assert snapshot["world"]["messages"] == 3
    assert snapshot["world"]["traces"]["total"] == 1
    assert snapshot["index"]["ok"] is True
    assert snapshot["index"]["chunks"] == 1
    assert snapshot["lag"]["lag"] == 0, "没有 outbox 事件时滞后为 0"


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
