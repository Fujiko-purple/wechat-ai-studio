"""tests.admin · 运维页（w6-ops）：四个巡检 / Outbox 与 Worker / 索引状态 / 备份状态。

覆盖母文档 §14.1（运维页四块）、§14.3（写接口 CSRF、禁任意路径参数）与 ADR-006 §6。
全部用临时目录里的库，不碰仓库 data/ 下的真库。

可直接运行：python tests/admin/test_ops.py
"""
from __future__ import annotations

import hashlib
import inspect
import os
import re
import sys
import traceback
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from wxbot_studio.admin import data_ops  # noqa: E402
from wxbot_studio.admin.app import create_app  # noqa: E402
from wxbot_studio.admin.security import (  # noqa: E402
    CSRF_HEADER,
    AdminSecurityPolicy,
)
from wxbot_studio.core.config import Config  # noqa: E402
from wxbot_studio.storage import db, schema_index, schema_world  # noqa: E402

PORT = 8899
NOW = "2026-12-10T00:00:00Z"

_ABSENT = object()


# ── 夹具 ──────────────────────────────────────────────────────────────────
def _config(tmp: Path, *, backup_dir: Any = _ABSENT) -> Config:
    """指向临时目录的 Config；backup_dir 缺省时**不写**该键（用来验默认值）。"""
    paths: dict[str, Any] = {
        "world_db": str(tmp / "world.db"),
        "index_db": str(tmp / "index.db"),
    }
    if backup_dir is not _ABSENT:
        paths["backup_dir"] = str(backup_dir)
    raw = {
        "app": {"name": "wxbot-studio-ops-test", "environment": "test", "timezone": "Asia/Shanghai"},
        "paths": paths,
        "index": {"embedding_dimension": 512, "lag_warn_events": 1000},
        "admin": {
            "host": "127.0.0.1",
            "port": PORT,
            "access_token": "",
            "allowed_origins": ["http://127.0.0.1:" + str(PORT)],
        },
    }
    return Config(raw=raw, sources=(), base_dir=tmp)


def _seed_world(path: Path, *, broken_ontology: bool = False) -> dict[str, int]:
    """一个「四项巡检都能跑」的最小真库：群/账号/消息 + 作品两章 + 实体 + outbox + 任务 + 死信。"""
    conn = db.connect(path)
    try:
        schema_world.init(conn)
        global_scope = schema_world.ensure_global_scope(conn)
        conn.execute(
            "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)",
            ("group", "90000001@chatroom", NOW),
        )
        group_scope = int(
            conn.execute(
                "SELECT id FROM scopes WHERE scope_key = ?", ("90000001@chatroom",)
            ).fetchone()[0]
        )
        conn.execute(
            "INSERT INTO groups(scope_id, wx_group_id, name, created_at, updated_at)"
            " VALUES(?, ?, ?, ?, ?)",
            (group_scope, "90000001@chatroom", "运维测试群", NOW, NOW),
        )
        conn.execute(
            "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)",
            ("account", "acc-1", NOW),
        )
        account_scope = int(
            conn.execute("SELECT id FROM scopes WHERE scope_key = ?", ("acc-1",)).fetchone()[0]
        )
        conn.execute(
            "INSERT INTO accounts(scope_id, scope_type, account_id, subject_wxid, display_name,"
            " created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?)",
            (account_scope, "account", "acc-1", "wxid_bot", "示例助手", NOW, NOW),
        )
        for idx in range(3):
            conn.execute(
                "INSERT INTO messages(msg_uid, group_scope_id, sender_name, content, ts_ms, created_at)"
                " VALUES(?, ?, ?, ?, ?, ?)",
                ("m:test:%d" % idx, group_scope, "群友", "第 %d 条" % idx, 1700000000000 + idx, NOW),
            )

        # 作品 + 两章（本体巡检：子表与 objects 双向对得上）
        conn.execute(
            "INSERT INTO objects(object_type, scope_id, created_at, updated_at) VALUES(?, ?, ?, ?)",
            ("work", group_scope, NOW, NOW),
        )
        work_id = int(conn.execute("SELECT MAX(id) FROM objects").fetchone()[0])
        conn.execute(
            "INSERT INTO works(object_id, scope_id, title, work_type) VALUES(?, ?, ?, ?)",
            (work_id, group_scope, "运维测试作品", "novel"),
        )
        for order in (1, 2):
            conn.execute(
                "INSERT INTO objects(object_type, scope_id, created_at, updated_at) VALUES(?, ?, ?, ?)",
                ("chapter", group_scope, NOW, NOW),
            )
            chapter_id = int(conn.execute("SELECT MAX(id) FROM objects").fetchone()[0])
            conn.execute(
                "INSERT INTO chapters(object_id, scope_id, work_object_id, order_no, title,"
                " content, char_count) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (chapter_id, group_scope, work_id, order, "第 %02d 章" % order, "正文", 2),
            )
        conn.execute(
            "INSERT INTO objects(object_type, scope_id, created_at, updated_at) VALUES(?, ?, ?, ?)",
            ("entity", group_scope, NOW, NOW),
        )
        entity_id = int(conn.execute("SELECT MAX(id) FROM objects").fetchone()[0])
        conn.execute(
            "INSERT INTO entities(object_id, scope_id, canonical_name, entity_type)"
            " VALUES(?, ?, ?, ?)",
            (entity_id, group_scope, "云帆真人", "person"),
        )

        if broken_ontology:
            # 只有 objects 行、没有子表行 —— 本体巡检必须判 FAIL（object_missing_subtype）
            conn.execute(
                "INSERT INTO objects(object_type, scope_id, created_at, updated_at) VALUES(?, ?, ?, ?)",
                ("member", global_scope, NOW, NOW),
            )

        # outbox：seq 1..5（最大 seq = 5）
        for idx in range(1, 6):
            conn.execute(
                "INSERT INTO outbox_events(aggregate_type, aggregate_id, event_type,"
                " aggregate_version, created_at) VALUES(?, ?, ?, ?, ?)",
                ("message", "m:test:%d" % idx, "upsert", 1, NOW),
            )

        # background_jobs：pending 1 / running 1 / failed 1
        for key, status, locked_by, lease_until in (
            ("job-pending", "pending", "", 0),
            ("job-running", "running", "worker-a", 1766000000000),
            ("job-failed", "failed", "", 0),
        ):
            conn.execute(
                "INSERT INTO background_jobs(job_type, payload_json, idempotency_key, status,"
                " attempts, max_attempts, locked_by, lease_until_ms, created_at, updated_at)"
                " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("curator_daily", "{}", key, status, 1, 3, locked_by, lease_until, NOW, NOW),
            )

        # 死信：1 条未解决（seq 1 < 游标，所以 outbox 巡检给 warning 而不是 error）
        conn.execute(
            "INSERT INTO sync_dead_letters(seq, aggregate_type, aggregate_id, attempts,"
            " reason_code, detail, first_seen_at, last_try_at)"
            " VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (1, "message", "m:test:1", 2, "event_payload_invalid", "ValueError", NOW, NOW),
        )
        return {"global_scope": global_scope, "group_scope": group_scope, "work_id": work_id}
    finally:
        conn.close()


def _seed_index(path: Path, *, synced_seq: int = 3) -> None:
    """最小索引库：meta 必备键（init 会写全）+ 一条切片。"""
    conn = db.connect(path)
    try:
        schema_index.init(conn)
        conn.execute(
            "INSERT INTO index_meta(key, value) VALUES(?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            ("synced_seq", str(synced_seq)),
        )
        conn.execute(
            "INSERT INTO chunks(parent_type, parent_id, scope_id, chunk_ord, header, body,"
            " tokenized_text, token_count, content_hash, chunker_version, tokenizer_version, created_at)"
            " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("object", "1", 1, 0, "", "正文", "正文", 1, "h1", "contextual-v1", "cjk2gram-v1", NOW),
        )
    finally:
        conn.close()


def _fixture(*, broken_ontology: bool = False, backup_dir: Any = _ABSENT):
    """临时目录 + 两个库 + 一个 TestClient（每个测试独立目录，缓存互不串味）。"""
    data_ops.clear_cache()
    tmp = scratch_dir(prefix="wxbot-studio-ops-")
    _seed_world(tmp / "world.db", broken_ontology=broken_ontology)
    _seed_index(tmp / "index.db")
    cfg = _config(tmp, backup_dir=(tmp / "backups") if backup_dir is _ABSENT else backup_dir)
    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    base = "http://127.0.0.1:" + str(policy.port)
    return tmp, cfg, policy, TestClient(app, base_url=base), base


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ── 页面：四块都在 ────────────────────────────────────────────────────────
def test_ops_router_is_mounted_and_nav_is_active():
    """运维页要出现在导航里（导出 router 即自动挂载），当前页高亮。"""
    _tmp, _cfg, _policy, client, _base = _fixture()
    response = client.get("/ops")
    assert response.status_code == 200, response.text[:300]
    assert 'class="nav-link is-active" href="/ops"' in response.text


def test_ops_page_renders_all_four_blocks():
    """§14.1：四个巡检 + Outbox/Worker + 索引状态 + 备份状态，四块缺一不可。"""
    _tmp, _cfg, _policy, client, _base = _fixture()
    body = client.get("/ops").text
    for text in (
        "本体双向一致",
        "作用域与权限",
        "派生索引自洽",
        "Outbox 游标",
        "Outbox 与 Worker",
        "索引状态",
        "备份状态",
        "巡检于",
        "任务状态代码",
        "索引参数与路径",
    ):
        assert text in body, "页面缺少：" + text


def test_storage_only_counts_selected_databases_and_their_companions():
    from types import SimpleNamespace
    from unittest.mock import patch
    tmp = scratch_dir(prefix="wxbot-studio-ops-")
    files = {
        "world.db": 10, "world.db-wal": 3, "world.db-shm": 4,
        "world.db.govern.db": 7, "world.db.govern.db-journal": 2,
        "index.db": 9, "index.db.bak-20261210-000000": 51,
        "private.db": 256,
    }
    for name, size in files.items():
        (tmp / name).write_bytes(b"\0" * size)
    volume = SimpleNamespace(total=4096, used=3072, free=1024)
    with patch.object(data_ops.shutil, "disk_usage", return_value=volume) as disk:
        result = data_ops.storage_usage(_config(tmp))
    disk.assert_called_once_with(tmp.resolve(strict=True))
    assert {row["key"]: row["bytes"] for row in result["rows"]} == {"world": 17, "work": 9, "index": 9}
    assert result["disk"] == {"free": "1.0 KB", "total": "4.0 KB", "used_percent": 75.0}
    assert set(p.name for p in tmp.iterdir()) == set(files)


def test_storage_does_not_create_missing_files_or_describe_them_as_empty():
    tmp = scratch_dir(prefix="wxbot-studio-ops-")
    result = data_ops.storage_usage(_config(tmp))
    assert result["disk"] is None
    assert [row["text"] for row in result["rows"]] == ["未找到", "未创建", "未找到"]
    assert not list(tmp.iterdir())


def test_unavailable_volume_and_unexpected_sidecar_leave_other_sizes_visible():
    from unittest.mock import patch
    tmp = scratch_dir(prefix="wxbot-studio-ops-")
    (tmp / "world.db").write_bytes(b"main")
    (tmp / "index.db").write_bytes(b"index")
    (tmp / "index.db-wal").mkdir()
    with patch.object(data_ops.shutil, "disk_usage", side_effect=PermissionError("private")):
        result = data_ops.storage_usage(_config(tmp))
    assert result["disk"] is None
    assert [row["text"] for row in result["rows"]] == ["4 B", "未创建", "无法读取"]
    assert "private" not in str(result)


def test_storage_page_ignores_request_paths_and_counts_backups_separately():
    tmp, _cfg, _policy, client, _base = _fixture()
    (tmp / "backups").mkdir()
    (tmp / "backups" / "sample.db").write_bytes(b"b" * 2048)
    (tmp / "unrelated.bin").write_bytes(b"c" * 4096)
    before = _sha(tmp / "world.db")
    page = client.get("/ops", params={"path": str(tmp / "unrelated.bin")})
    assert page.status_code == 200
    part = page.text.split('id="storage"', 1)[1].split("</section>", 1)[0]
    for label in ("主库所在磁盘", "群消息与知识", "管家与回复记录", "当前检索索引", "已有备份", "2.0 KB"):
        assert label in part
    assert "unrelated.bin" not in part
    assert _sha(tmp / "world.db") == before
    assert not (tmp / "world.db.govern.db").exists()


def test_ops_page_ok_state_uses_active_tag():
    """四项全过时用 .tag-active，不出现任何红色错误块。"""
    _tmp, _cfg, _policy, client, _base = _fixture()
    body = client.get("/ops").text
    assert "tag-active" in body
    assert "巡检 FAIL" not in body
    assert "callout-error" not in body
    assert '<span class="tag tag-active">OK</span>' in body


def test_ops_page_flags_failing_check_prominently():
    """有巡检 FAIL 时必须显眼（顶部 .callout-error + .tag-failed + 逐项错误文本）。"""
    _tmp, _cfg, _policy, client, _base = _fixture(broken_ontology=True)
    body = client.get("/ops").text
    assert "巡检 FAIL" in body
    assert 'class="callout callout-error"' in body
    assert '<span class="tag tag-failed">FAIL</span>' in body
    assert "本体双向一致 FAIL" in body
    assert "object_missing_subtype" in body, "要能看到是哪条判定没过"


def test_checks_data_shape_and_numbers():
    """data_ops.checks() 的形状固定：四项 + ok/failed/checked_at/cached。"""
    _tmp, cfg, _policy, _client, _base = _fixture()
    result = data_ops.checks(cfg)
    keys = [item["key"] for item in result["checks"]]
    assert keys == ["ontology", "scope", "index", "outbox"], keys
    assert result["ok"] is True and result["failed"] == []
    assert result["checked_at"].endswith("Z")
    assert [item["ok"] for item in result["checks"]] == [True, True, True, True]
    stats = {item["key"]: item["stats"] for item in result["checks"]}
    assert stats["ontology"]["objects"] == 4, stats["ontology"]
    assert stats["index"]["chunks"] == 1
    assert stats["outbox"]["lag"] == 2, stats["outbox"]


def test_index_check_warnings_do_not_fail_the_page():
    """只读连接上 FTS5 漂移检查会降级成 warning（库自己给的语义），不能因此判 FAIL。"""
    _tmp, cfg, _policy, client, _base = _fixture()
    result = data_ops.checks(cfg)
    index_check = [item for item in result["checks"] if item["key"] == "index"][0]
    assert index_check["ok"] is True
    assert index_check["errors"] == []
    assert index_check["warnings"], "只读连接应当给出「跳过 FTS 漂移检查」的提示"
    assert "只读" in " ".join(index_check["warnings"])


# ── 第二块：Outbox 与 Worker ──────────────────────────────────────────────
def test_outbox_and_worker_numbers():
    """outbox 最大 seq / synced_seq / lag / 任务按状态 / 未解决死信，全部照实给。"""
    _tmp, cfg, _policy, client, _base = _fixture()
    block = data_ops.outbox_and_worker(cfg)
    assert block["ok"] is True
    assert block["outbox_max_seq"] == 5
    assert block["outbox_events"] == 5
    assert block["synced_seq"] == 3
    assert block["lag"] == 2
    assert {row["status"]: row["n"] for row in block["jobs"]} == {
        "pending": 1,
        "running": 1,
        "done": 0,
        "failed": 1,
    }
    assert block["jobs_total"] == 3 and block["jobs_active"] == 2
    assert block["dead_letters_pending"] == 1
    assert len(block["running"]) == 1
    assert block["running"][0]["locked_by"] == "worker-a"
    assert block["running"][0]["lease_until"].endswith("Z")

    body = client.get("/ops").text
    assert "outbox 最大 seq" in body and "index synced_seq" in body
    assert '<span class="tag tag-failed">1</span>' in body, "未解决死信要用红标签标出来"
    assert "worker-a" in body, "running 任务要能看到是谁锁的"
    assert "滞后 lag" in body


def test_outbox_block_degrades_when_index_missing():
    """索引库缺失时这一块给错误文案，不能 500。"""
    data_ops.clear_cache()
    tmp = scratch_dir(prefix="wxbot-studio-ops-noindex-")
    _seed_world(tmp / "world.db")
    cfg = _config(tmp)
    block = data_ops.outbox_and_worker(cfg)
    assert block["ok"] is False
    assert "库文件不存在" in block["error"]


# ── 第三块：索引状态 ──────────────────────────────────────────────────────
def test_index_block_shows_meta_and_counts():
    """index_meta 全部键值 + chunks/embeddings/message_docs 计数（与首页口径一致）。"""
    _tmp, cfg, _policy, client, _base = _fixture()
    block = data_ops.index_status(cfg)
    assert block["ok"] is True
    assert block["chunks"] == 1
    assert block["embeddings"] == 0
    assert block["message_docs"] == 0
    meta = {row["key"]: row["value"] for row in block["meta"]}
    for key in ("schema_version", "synced_seq", "vector_dimension"):
        assert key in meta, "index_meta 缺键：" + key
    assert meta["synced_seq"] == "3"

    body = client.get("/ops").text
    assert "切片 chunks" in body and "向量 embeddings" in body
    assert "message_docs" in body
    assert "chunker_version" in body and "vector_dimension" in body


# ── 第四块：备份状态 ──────────────────────────────────────────────────────
def test_backups_missing_directory_says_no_backup():
    """备份目录不存在 → 明说「还没有备份」。"""
    tmp = scratch_dir(prefix="wxbot-studio-ops-nobackup-")
    data_ops.clear_cache()
    _seed_world(tmp / "world.db")
    _seed_index(tmp / "index.db")
    cfg = _config(tmp, backup_dir=tmp / "nope")
    block = data_ops.backups(cfg)
    assert block["exists"] is False and block["files"] == []
    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    client = TestClient(app, base_url="http://127.0.0.1:" + str(policy.port))
    body = client.get("/ops").text
    assert "还没有备份" in body


def test_backups_lists_latest_ten_newest_first():
    """最多列最近 10 个，按修改时间倒序；大小与时间都要有。"""
    tmp = scratch_dir(prefix="wxbot-studio-ops-backup-")
    data_ops.clear_cache()
    _seed_world(tmp / "world.db")
    _seed_index(tmp / "index.db")
    backup_dir = tmp / "backups"
    backup_dir.mkdir()
    base_time = 1765000000
    for idx in range(12):
        target = backup_dir / ("backup-%02d.bak" % idx)
        target.write_bytes(b"x" * (100 * (idx + 1)))
        stamp = base_time + idx
        os.utime(target, (stamp, stamp))
    (backup_dir / ".gitkeep").write_text("", encoding="utf-8")

    cfg = _config(tmp, backup_dir=backup_dir)
    block = data_ops.backups(cfg)
    assert block["exists"] is True
    assert block["total"] == 12, "12 个真实文件（.gitkeep 不算备份）"
    assert len(block["files"]) == 10
    assert block["files"][0]["name"] == "backup-11.bak", "最新的排在最前"
    names = [item["name"] for item in block["files"]]
    assert "backup-00.bak" not in names and "backup-01.bak" not in names
    assert block["files"][0]["size_text"] == "1.2 KB", block["files"][0]
    assert block["files"][0]["mtime"].endswith("Z")
    assert block["total_bytes"] == sum(100 * (idx + 1) for idx in range(12))

    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    client = TestClient(app, base_url="http://127.0.0.1:" + str(policy.port))
    body = client.get("/ops").text
    assert "backup-11.bak" in body
    assert "backup-00.bak" not in body, "只列最近 10 个"
    assert "最近 10 个" in body


def test_snapshot_contents_are_labelled_without_trusting_the_manifest():
    tmp, cfg, _, client, _ = _fixture()
    parent = tmp / "backups"
    parent.mkdir(exist_ok=True)
    (parent / "backup-log.jsonl").write_text("log")
    (parent / "restored-abc").mkdir()
    pair = parent / "studio-20261213T013000Z-abc_d"
    pair.mkdir()
    (pair / "world.db").write_bytes(b"world")
    assert data_ops.backups(cfg)["total"] == 0
    (pair / "studio-snapshot.json").write_bytes(b"private marker")
    block = data_ops.backups(cfg)
    assert block["total"] == 1
    assert block["files"][0]["kind"] == "仅知识库"
    (pair / "world.db.govern.db").write_bytes(b"work")
    block = data_ops.backups(cfg)
    assert block["total_bytes"] == 23
    body = client.get("/ops").text
    assert "知识和管家工作库" in body and "未校验内容" in body
    assert "private marker" not in body and "backup-log" not in body


def test_backup_directory_defaults_to_config_default():
    """配置里没有 paths.backup_dir 时用 data/backups（相对仓库/测试根）。"""
    tmp = scratch_dir(prefix="wxbot-studio-ops-defaultbackup-")
    cfg = _config(tmp)
    assert data_ops.backup_directory(cfg) == (tmp / "data" / "backups").resolve()


def test_backups_takes_no_path_parameter():
    """§14.3：备份清单函数只吃配置，签名里不许出现任何路径入参。"""
    params = list(inspect.signature(data_ops.backups).parameters)
    assert params == ["cfg", "limit"], params
    params_dir = list(inspect.signature(data_ops.backup_directory).parameters)
    assert params_dir == ["cfg"], params_dir


def test_request_path_parameters_are_ignored():
    """§14.3：请求里带 dir= / backup_dir= / path= 一律无效，页面只用配置里的目录。"""
    tmp, cfg, _policy, client, _base = _fixture()
    configured = str(data_ops.backup_directory(cfg))
    body = client.get(
        "/ops",
        params={"dir": "C:/Windows", "backup_dir": "/etc/passwd", "path": "../../config"},
    ).text
    assert configured in body, "备份目录必须是配置里的那个"
    assert "C:/Windows" not in body
    assert "/etc/passwd" not in body
    assert "还没有备份" in body


# ── 缓存与 POST /ops/refresh ──────────────────────────────────────────────
def test_checks_are_cached_for_30s():
    """第二次读走缓存（same checked_at），清缓存后重跑；ttl=0 强制重跑。"""
    _tmp, cfg, _policy, _client, _base = _fixture()
    first = data_ops.checks(cfg)
    assert first["cached"] is False
    second = data_ops.checks(cfg)
    assert second["cached"] is True
    assert second["checked_at"] == first["checked_at"], "缓存期内不该重新巡检"
    assert second["age_seconds"] >= 0
    assert second["ttl"] == data_ops.CACHE_TTL_SECONDS == 30.0
    assert data_ops.cache_entries() == 1

    forced = data_ops.checks(cfg, ttl=0)
    assert forced["cached"] is False
    assert data_ops.clear_cache() == 1
    assert data_ops.cache_entries() == 0
    assert data_ops.checks(cfg)["cached"] is False


def test_ops_page_shows_cache_state():
    """页面要写清楚「巡检于 xx:xx:xx」，缓存命中时标注来自缓存。"""
    _tmp, _cfg, _policy, client, _base = _fixture()
    first = client.get("/ops").text
    assert "巡检于" in first
    assert "来自缓存" not in first
    second = client.get("/ops").text
    assert "来自缓存" in second, "30 秒内再打开应当走缓存"


def test_refresh_post_clears_cache_and_redirects():
    """POST /ops/refresh：CSRF 双提交齐全 → 303 回 /ops，缓存被清空。"""
    _tmp, _cfg, _policy, client, base = _fixture()
    client.get("/ops")
    token = client.cookies.get(_policy.csrf_cookie)
    assert token
    assert data_ops.cache_entries() == 1

    response = client.post(
        "/ops/refresh",
        headers={"Origin": base, CSRF_HEADER: token},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text[:300]
    assert response.headers["location"] == "/ops?refreshed=1"
    assert data_ops.cache_entries() == 0, "refresh 必须真的清掉缓存"

    follow = client.get("/ops?refreshed=1")
    assert follow.status_code == 200
    assert "已清空巡检缓存" in follow.text
    assert "来自缓存" not in follow.text, "刚清过缓存，不该再标「来自缓存」"


def test_refresh_rejects_missing_origin_or_csrf():
    """§14.3：写接口三种失败态（缺 Origin / 缺 CSRF / CSRF 不一致）都要 403。"""
    _tmp, _cfg, policy, client, base = _fixture()
    token = client.get("/ops").cookies.get(policy.csrf_cookie)

    no_origin = client.post("/ops/refresh", headers={CSRF_HEADER: token})
    assert no_origin.status_code == 403
    assert no_origin.json()["error"] == "origin_missing"

    client.cookies.clear()
    no_csrf = client.post("/ops/refresh", headers={"Origin": base})
    assert no_csrf.status_code == 403
    assert no_csrf.json()["error"] == "csrf_missing"

    client.get("/ops")
    forged = policy.issue_csrf()
    mismatched = client.post("/ops/refresh", headers={"Origin": base, CSRF_HEADER: forged})
    assert mismatched.status_code == 403
    assert mismatched.json()["error"] == "csrf_mismatch"


def test_refresh_and_page_do_not_write_any_database():
    """§14.1/§14.3：只读页面 + 清缓存接口，两个库一个字节都不许变。"""
    tmp, _cfg, _policy, client, base = _fixture()
    world, index = tmp / "world.db", tmp / "index.db"
    before = (_sha(world), _sha(index))

    client.get("/ops")
    token = client.cookies.get(_policy.csrf_cookie)
    client.post("/ops/refresh", headers={"Origin": base, CSRF_HEADER: token})
    client.get("/ops?refreshed=1")

    after = (_sha(world), _sha(index))
    assert before == after, "运维页不许改动 world.db / index.db"

    conn = db.connect(world, readonly=True)
    try:
        assert conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == 0, (
            "只读页 + 清缓存不写 audit_logs"
        )
    finally:
        conn.close()


# ── 刷新按钮的脚本（CSP 下唯一可行的接法）─────────────────────────────────
def test_refresh_script_is_served_same_origin():
    """CSP 是 script-src self（模板禁内联脚本），刷新按钮的脚本走 /static/ 同源外链。"""
    _tmp, _cfg, _policy, client, _base = _fixture()
    response = client.get("/static/ops-refresh.js")
    assert response.status_code == 200
    assert "javascript" in response.headers["content-type"]
    assert "/ops/refresh" in response.text
    assert "AdminUI.api" in response.text, "要复用 admin.js 的 CSRF 封装，不自己拼请求头"
    assert "content-security-policy" in response.headers


def test_ops_page_has_no_inline_script():
    """页面里不许出现内联 <script> 或 style=（CSP 是 self，两者都会被浏览器拦掉）。"""
    _tmp, _cfg, _policy, client, _base = _fixture()
    body = client.get("/ops").text
    assert "<script>" not in body
    assert re.search(r'<script src="/static/ops-refresh[.]js[?]v=[a-f0-9]{12}" defer></script>', body)
    assert " style=" not in body


# ── 缺库降级 ──────────────────────────────────────────────────────────────
def test_ops_page_survives_missing_databases():
    """两个库都不存在时页面照样打开，并把「库文件不存在」摆在页面上。"""
    data_ops.clear_cache()
    tmp = scratch_dir(prefix="wxbot-studio-ops-empty-")
    cfg = _config(tmp, backup_dir=tmp / "backups")
    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    client = TestClient(app, base_url="http://127.0.0.1:" + str(policy.port))
    response = client.get("/ops")
    assert response.status_code == 200, response.text[:300]
    body = response.text
    assert "库文件不存在" in body
    assert "巡检 FAIL" in body, "四项都读不到库，必须判 FAIL"
    assert "还没有备份" in body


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
