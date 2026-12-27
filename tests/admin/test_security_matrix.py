"""tests.admin · 管理台安全门槛（元测试：断言「所有已注册路由」而不是手写几个）。

为什么是元测试：W7/W8 会陆续加写接口。如果有天有人新加一个 POST 却忘了 CSRF，
这里会立刻红——而不是等到某天真的被跨站打了才发现。

覆盖：
- 每个写路由：缺 Origin → 403、只有 Origin 缺 CSRF → 403、伪造 Origin → 403
- 每个页面路由：200 + 无内联 <script>/style= + 安全头齐全 + 不含密钥
- 真库上四个页面都能打开（数据治理的前提：先能看见）

可直接运行：python tests/admin/test_security_matrix.py
"""
from __future__ import annotations

import sys
import tempfile
import traceback
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import manual_real_data_smoke, scratch_dir  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from wxbot_studio.admin.app import NAV, create_app  # noqa: E402
from wxbot_studio.admin.security import (  # noqa: E402
    CSRF_COOKIE,
    CSRF_HEADER,
    AdminSecurityPolicy,
)
from wxbot_studio.core.config import Config, load_config  # noqa: E402
from wxbot_studio.storage import db, schema_index, schema_world  # noqa: E402

NOW = "2026-12-10T00:00:00Z"
SAFE = {"GET", "HEAD", "OPTIONS"}


# ── 夹具 ──────────────────────────────────────────────────────────────────
def _config(tmp: Path, *, port: int = 8889) -> Config:
    return Config(
        raw={
            "app": {"name": "wxbot-studio-test", "environment": "test", "timezone": "Asia/Shanghai"},
            "paths": {"world_db": str(tmp / "world.db"), "index_db": str(tmp / "index.db"),
                      "backup_dir": str(tmp / "backups")},
            "admin": {"host": "127.0.0.1", "port": port, "access_token": "",
                      "allowed_origins": ["http://127.0.0.1:" + str(port)]},
        },
        sources=(),
        base_dir=tmp,
    )


def _seed(tmp: Path) -> None:
    world = db.connect(tmp / "world.db")
    try:
        schema_world.init(world)
        schema_world.ensure_global_scope(world)
        world.execute(
            "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('group', ?, ?)",
            ("g1@chatroom", NOW),
        )
        scope_id = int(world.execute("SELECT id FROM scopes WHERE scope_key='g1@chatroom'").fetchone()[0])
        world.execute(
            "INSERT INTO groups(scope_id, wx_group_id, name, created_at, updated_at) VALUES(?,?,?,?,?)",
            (scope_id, "g1@chatroom", "测试群", NOW, NOW),
        )
        world.execute(
            "INSERT INTO objects(object_type, scope_id, created_at, updated_at) VALUES('work', ?, ?, ?)",
            (scope_id, NOW, NOW),
        )
        work_id = int(world.execute("SELECT MAX(id) FROM objects").fetchone()[0])
        world.execute(
            "INSERT INTO works(object_id, scope_id, title, work_type) VALUES(?,?,'测试作品','other')",
            (work_id, scope_id),
        )
    finally:
        world.close()
    index = db.connect(tmp / "index.db")
    try:
        schema_index.init(index)
    finally:
        index.close()


def _app_and_client():
    tmp = scratch_dir(prefix="wxbot-studio-matrix-")
    _seed(tmp)
    cfg = _config(tmp)
    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    return tmp, cfg, policy, app, TestClient(app, base_url="http://127.0.0.1:" + str(policy.port))


def _route_table(app) -> dict[str, set[str]]:
    """从 OpenAPI schema 里枚举「应用实际装配出来的路由」。

    为什么不遍历 app.routes：FastAPI 0.138 用 _IncludedRouter 包装 include_router 的结果，
    那层对象没有 path/methods 属性，遍历 app.routes 会**静默漏掉整页路由**——这样写出来的
    安全门槛测试会假绿。OpenAPI schema 是装配结果的权威投影，且不受 docs_url=None 影响。
    """
    paths = app.openapi().get("paths") or {}
    return {
        path: {str(method).upper() for method in (spec or {})}
        for path, spec in paths.items()
    }


def _write_routes(app, policy) -> list[tuple[str, set[str]]]:
    """所有会改状态的路径（GET/HEAD/OPTIONS 以外的方法）。

    登录页 POST 是设计上的豁免（那时还没有会话可保护，令牌本身是凭据），
    由 test_unlock_post_rejects_wrong_token 单独守，不混进矩阵。
    """
    rows = []
    for path, methods in _route_table(app).items():
        writes = methods - SAFE
        if writes and path != policy.unlock_path:
            rows.append((path, writes))
    return rows


def _page_routes(app) -> list[str]:
    """所有无路径参数的 GET 页面（/api/ 与静态资源不在此列）。"""
    rows = []
    for path, methods in _route_table(app).items():
        if "GET" not in methods or "{" in path:
            continue
        if path.startswith("/api/"):
            continue
        rows.append(path)
    return rows


# ── 写路由：一个都不许漏 ────────────────────────────────────────────────────
def test_there_is_at_least_one_write_route_to_police():
    """守住这条断言：如果 W7 加了写接口而这里枚举不到，说明 app 装配出问题了。"""
    _tmp, _cfg, _policy, app, _client = _app_and_client()
    writes = _write_routes(app, _policy)
    assert writes, "管理台至少应该有一个写路由（当前是 POST /ops/refresh）"


def test_every_write_route_rejects_missing_origin():
    """§14.3：所有写路由在缺 Origin 时必须 403，而不是「看路由有没有自己校验」。"""
    _tmp, _cfg, _policy, app, client = _app_and_client()
    token = client.get("/").cookies.get(CSRF_COOKIE)
    for path, methods in _write_routes(app, _policy):
        for method in sorted(methods):
            response = client.request(method, path, headers={CSRF_HEADER: token})
            assert response.status_code == 403, path + " " + method + " 缺 Origin 没被拒"
            assert response.json()["error"] == "origin_missing", path


def test_every_write_route_rejects_missing_csrf():
    """有 Origin 但没有 CSRF 双提交，所有写路由一律 403。"""
    _tmp, _cfg, _policy, app, client = _app_and_client()
    base = "http://127.0.0.1:8889"
    for path, methods in _write_routes(app, _policy):
        for method in sorted(methods):
            client.cookies.clear()
            response = client.request(method, path, headers={"Origin": base})
            assert response.status_code == 403, path + " " + method + " 缺 CSRF 没被拒"
            assert response.json()["error"] in ("csrf_missing", "csrf_cookie_missing"), path


def test_every_write_route_rejects_forged_origin():
    """外域 Origin 对每个写路由都无效。"""
    _tmp, _cfg, _policy, app, client = _app_and_client()
    token = client.get("/").cookies.get(CSRF_COOKIE)
    for path, methods in _write_routes(app, _policy):
        for method in sorted(methods):
            response = client.request(
                method, path, headers={"Origin": "http://evil.com", CSRF_HEADER: token}
            )
            assert response.status_code == 403, path


def test_write_route_passes_with_full_credentials():
    """凭据齐全时写路由真的会执行（否则上面的 403 可能只是路由不存在）。"""
    _tmp, _cfg, _policy, app, client = _app_and_client()
    token = client.get("/").cookies.get(CSRF_COOKIE)
    executes = 0
    for path, methods in _write_routes(app, _policy):
        response = client.request(
            sorted(methods)[0], path,
            headers={"Origin": "http://127.0.0.1:8889", CSRF_HEADER: token},
        )
        assert response.status_code not in (401, 403), path + " 凭据齐全仍被拒：" + str(response.status_code)
        executes += 1
    assert executes >= 1


def test_unlock_post_rejects_wrong_token():
    """登录页是 CSRF 的**设计豁免**（还没有会话），但令牌必须对，且不能从 URL 传。"""
    tmp = scratch_dir(prefix="wxbot-studio-matrix-unlock-")
    _seed(tmp)
    cfg = Config(
        raw={
            "app": {"name": "t", "environment": "test", "timezone": "Asia/Shanghai"},
            "paths": {"world_db": str(tmp / "world.db"), "index_db": str(tmp / "index.db")},
            "admin": {"host": "127.0.0.1", "port": 8889, "access_token": "s3cret",
                      "allowed_origins": ["http://127.0.0.1:8889"]},
        },
        sources=(),
        base_dir=tmp,
    )
    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    client = TestClient(app, base_url="http://127.0.0.1:8889")
    assert client.post("/unlock", data={"access_token": "wrong"}).status_code == 403
    assert client.post("/unlock?access_token=s3cret").status_code == 400, "URL 传令牌一律 400"
    ok = client.post("/unlock", data={"access_token": "s3cret"}, follow_redirects=False)
    assert ok.status_code == 303
    assert client.get("/").status_code == 200


# ── 页面路由：能被打开且不违规 ─────────────────────────────────────────────
def test_two_local_ports_cannot_overwrite_each_others_session():
    with tempfile.TemporaryDirectory() as folder:
        tmp=Path(folder)
        _seed(tmp)
        origins=["http://127.0.0.1:8889","http://127.0.0.1:8891"]
        apps=[create_app(_config(tmp,port=port)) for port in (8889,8891)]
        first, second=[a.state.policy for a in apps]
        assert first.csrf_cookie==CSRF_COOKIE and second.csrf_cookie!=first.csrf_cookie
        assert first.token_cookie!=second.token_cookie
        with TestClient(apps[0],base_url=origins[0]) as a, TestClient(apps[1],base_url=origins[1]) as b:
            left=a.get("/studio").cookies[first.csrf_cookie]
            b.cookies.update(a.cookies)
            right=b.get("/govern").cookies[second.csrf_cookie]
            a.cookies.update(b.cookies)
            for client,origin,token,other in ((a,origins[0],left,right),(b,origins[1],right,left)):
                ok=client.post("/api/studio/groups",json={},headers={"Origin":origin,CSRF_HEADER:token})
                assert ok.status_code==200
                bad=client.post("/api/studio/groups",json={},headers={"Origin":origin,CSRF_HEADER:other})
                assert bad.status_code==403


def test_secondary_admin_login_requires_its_own_cookie():
    with tempfile.TemporaryDirectory() as folder:
        tmp=Path(folder)
        _seed(tmp)
        cfg=_config(tmp,port=8891)
        cfg.raw["admin"]["access_token"]="test-admin-pass"
        app=create_app(cfg)
        policy=app.state.policy
        with TestClient(app,base_url="http://127.0.0.1:8891") as client:
            client.cookies.set("wxbot_admin_token","test-admin-pass")
            assert client.get("/",follow_redirects=False).status_code!=200
            issued=client.post("/unlock",data={"access_token":"test-admin-pass"},follow_redirects=False)
            assert issued.status_code==303 and issued.cookies[policy.token_cookie]=="test-admin-pass"
            assert client.get("/").status_code==200


def test_every_page_route_opens_and_stays_csp_clean():
    """每个 GET 页面：200、无内联 <script>/style=、安全头齐全、不含密钥。"""
    _tmp, _cfg, policy, app, client = _app_and_client()
    pages = _page_routes(app)
    assert len(pages) >= 4, "至少应有首页/unlock/书架/追踪/运维这些页面，实际：" + str(pages)
    for path in pages:
        response = client.get(path)
        assert response.status_code == 200, path + " -> " + str(response.status_code)
        body = response.text
        assert "<script>" not in body and "<script " not in body.replace(
            '<script src="/static/', ""
        ), path + " 出现内联脚本（CSP 会拦掉）"
        assert " style=" not in body, path + " 出现内联样式（CSP 会拦掉）"
        for header in ("x-frame-options", "x-content-type-options", "content-security-policy"):
            assert response.headers.get(header), path + " 缺安全头 " + header
        lowered = body.lower()
        for needle in ("api_key", "access_token=", "sk-", "authorization:"):
            assert needle not in lowered, path + " 页面里出现了疑似凭据：" + needle


def test_all_nav_targets_are_covered_by_a_route():
    """NAV 表里的每一条：要么已有路由，要么明确是「未实现」（导航里是灰项）。"""
    _tmp, _cfg, _policy, app, client = _app_and_client()
    paths = set(_page_routes(app))
    ready = set(app.state.nav_ready)
    for key, _label, path, _module in NAV:
        if key in ready:
            assert path in paths, key + " 标记为就绪但找不到路由 " + path
        else:
            assert path not in paths, key + " 还没实现，却已经有路由 " + path


def test_health_reports_both_datastores_and_no_secret():
    """健康探针：两个库都通了才算 ok，且不回显令牌。"""
    _tmp, _cfg, policy, _app, client = _app_and_client()
    payload = client.get("/api/health").json()
    assert payload["status"] == "ok"
    assert payload["datastores"] == {"world": True, "index": True, "lag": 0}
    assert policy.access_token == ""
    assert "sk-" not in str(payload)


# ── 真库冒烟（数据治理的前提：先能看见）────────────────────────────────────
@manual_real_data_smoke
def test_real_database_pages_render_when_present():
    """在 Studio 隔离库上把全部导航页面都打开一次（库不在就跑不了，跳过并说明）。"""
    world = ROOT / "data" / "world.db"
    index = ROOT / "data" / "index.db"
    if not world.is_file() or not index.is_file():
        raise unittest.SkipTest("仓库里没有 data/world.db 或 data/index.db，跳过真库页面冒烟")
    cfg = load_config()                      # 读 config.example.yaml（含本地覆盖，如存在）
    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    client = TestClient(app, base_url="http://127.0.0.1:" + str(policy.port))
    for path in ("/", "/studio", "/wiki", "/bookshelf", "/lineage", "/inbox", "/curator-runs",
                 "/traces", "/ops", "/api/health"):
        response = client.get(path)
        assert response.status_code == 200, path + " -> " + str(response.status_code)

    home = client.get("/").text
    world_counts = int(
        db.connect(world, readonly=True).execute("SELECT COUNT(*) FROM objects").fetchone()[0]
    )
    assert "全部知识" in home
    assert f"{world_counts:,}" in home, "首页应显示真实对象数 " + str(world_counts)


def main() -> int:
    tests = [
        (name, obj)
        for name, obj in sorted(globals().items())
        if name.startswith("test_") and callable(obj)
    ]
    failed = 0
    skipped = 0
    passed = 0
    for name, fn in tests:
        try:
            fn()
            passed += 1
            print("PASS " + name)
        except unittest.SkipTest as exc:
            skipped += 1
            print("SKIP " + name + " :: " + str(exc))
        except Exception:
            failed += 1
            print("FAIL " + name)
            traceback.print_exc()
    print("")
    print(str(passed) + " passed, " + str(failed) + " failed, " + str(skipped) + " skipped")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
