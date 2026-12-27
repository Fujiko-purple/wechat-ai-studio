"""tests.admin · 管理台「追踪」页（TurnTrace 与阶段耗时）。

覆盖母文档 §14.1（透明追踪 = TurnTrace 和阶段耗时）与 ADR-006（零构建、服务端渲染）：
- 列表：分页（每页 20 + 总数 + 页号）、started_at 倒序、群名回落、触发消息前 40 字、耗时、阶段概览
- 详情：只按 trace_json.timings 里真实出现的阶段出行（不补造）、候选数 / token 数 / 降级原因、
  回复单独一块、未识别字段折进 <details><pre class="mono">、脱敏红线、不存在 → 404
- 页面只读：不写库、不写 audit_logs；库缺失时降级而不是 500；单页响应在 50ms 量级

可直接运行：python tests/admin/test_traces.py
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from wxbot_studio.admin import data_traces  # noqa: E402
from wxbot_studio.admin.app import create_app  # noqa: E402
from wxbot_studio.admin.security import AdminSecurityPolicy  # noqa: E402
from wxbot_studio.core.config import Config  # noqa: E402
from wxbot_studio.storage import db, schema_index, schema_world  # noqa: E402

NOW = "2026-12-10T00:00:00Z"
GROUP_A = "90000001@chatroom"
GROUP_B = "90000002@chatroom"
GROUP_A_NAME = "云帆读书演练群"
#: 每页 20 条，造 25 条正好验证翻页（第 2 页 5 条）
TRACE_COUNT = 25
#: 这三条单独定制：1 = 坏 JSON、2 = 缺 L3 阶段、3 = 带密钥字段（脱敏用例）
INDEX_BROKEN = 1
INDEX_NO_L3 = 2
INDEX_SECRET = 3


# ── 夹具 ──────────────────────────────────────────────────────────────────
def _config(tmp: Path) -> Config:
    raw = {
        "app": {"name": "wxbot-studio-test", "environment": "test", "timezone": "Asia/Shanghai"},
        "paths": {"world_db": str(tmp / "world.db"), "index_db": str(tmp / "index.db")},
        "admin": {
            "host": "127.0.0.1",
            "port": 8889,
            "access_token": "",
            "allowed_origins": ["http://127.0.0.1:8889"],
        },
    }
    return Config(raw=raw, sources=(), base_dir=tmp)


def _trace_id(index: int) -> str:
    """真 trace_id 是 tr- + 32 位十六进制；这里用 md5 造出「前 12 位互不相同」的等价形态。"""
    return "tr-" + hashlib.md5(("trace-%d" % index).encode("utf-8")).hexdigest()


def _content(index: int) -> str:
    """每条触发消息用一个专属汉字，才能断言「只取前 40 字」。"""
    return "第%02d条触发消息 " % index + chr(0x4E00 + index) * 60


def _trace_payload(index: int) -> str:
    """一份贴近真库形状的 trace_json（字段名照着 data/world.db 的真实结构写）。"""
    if index == INDEX_BROKEN:
        # 半截 JSON + 一个明摆着的密钥：页面不许崩，也不许把密钥漏出去
        return '{"timings": {"l0": 1}, "api_key": "sk-BROKEN-LEAK"'
    timings = {"gate": 0, "l0": 5, "l1": 1200, "l2": 340, "l3": 2, "l4": 900, "post": 1}
    notes = {
        "gate": {
            "at_names": ["示例助手"],
            "question_chars": 12,
            "reason_code": "reply_mentioned",
            "should_reply": True,
        },
        "l0": {
            "catalog_chars": 800,
            "recent": 24,
            "refers_back": False,
            "speaker_card_chars": 0,
            "trie_error": "OperationalError",
            "trie_hits": 0,
        },
        "l1": {
            "degraded": False,
            "est_input_tokens": 1900,
            "reason_code": "bot_command_checkin",
            "repairs": [],
            "route": "l1_router",
        },
        "l3": {"persona_chars": 410, "persona_source": "file:persona.txt"},
        "l4": {
            "chars": 3000,
            "finish_reason": "stop",
            "images": 0,
            "messages": 2,
            "model_id": "deepseek-v4.1-flash",
            "provider": "wb2",
            "purpose": "reply",
            "roles": ["system", "user"],
            "tools": False,
            "truncated_by_model": False,
        },
        "post": {
            "blocked_reason": None,
            "chars": 56,
            "notes": {
                "at_prefix": "示例助手",
                "at_prefix_added": "示例助手",
                "cleaned_chars": 49,
                "original_chars": 49,
                "segments": 1,
            },
            "segment_chars": [56],
            "segments": 1,
        },
        # 这三个不是阶段：留着验证「不把 recall/scope/send 当阶段渲染」
        "recall": {"count": 42},
        "scope": {"account_scope_id_source": "accounts.enabled_first"},
        "send": {
            "code": "shadow_mode",
            "would_send": True,
            "target_scope_type": "group",
            "config": {"send_enabled": False, "shadow_mode": True},
        },
    }
    if index == INDEX_NO_L3:
        timings.pop("l3")
        notes.pop("l3")
    payload = {
        "trace_id": _trace_id(index),
        "status": "replied",
        "reason_code": "reply_ok",
        "timings": timings,
        "notes": notes,
        "usage": {
            "l1": {
                "completion_tokens": 200,
                "prompt_tokens": 1000,
                "total_tokens": 1200,
                "latency_ms": 900,
                "model_id": "deepseek-v4.1-flash",
                "provider": "wb2",
                "reported": True,
            },
            "l4": {
                "completion_tokens": 50,
                "prompt_tokens": 2000,
                "total_tokens": 2050,
                "latency_ms": 800,
                "model_id": "deepseek-v4.1-flash",
                "provider": "wb2",
                "reported": True,
            },
        },
        "recall": {
            "channels": {"fts": 20, "vector": 22},
            "count": 42,
            "error": None,
            "notes": {
                "dropped_self_message": 1,
                "trimmed_by_total": 3,
                "embed_cache": "miss",
                "scope_prefilter_mode": "channels_sql",
                "vector_matrix": {"rows": 1656, "dimension": 512, "load_ms": 20, "cosine_ms": 3},
            },
            "tiers": {"A": 0, "B": 42},
            "top_identities": ["chunk:1", "msg:h1:aa"],
        },
        "packet": {
            "chars": 3000,
            "items": 37,
            "images": 0,
            "has_untrusted": False,
            "notes": {
                "recent_kept": 24,
                "recent_input_count": 24,
                "assets_tier_a": 0,
                "assets_tier_b": 12,
                "tier_b_dropped": 3,
                "web_kept": 0,
                "persona_chars": 410,
                "episodes_kept": 0,
                "limits": {"max_assets": 12},
            },
            "sections": {"persona": 410, "recent_timeline": 900},
        },
        "plan": {
            "confidence": 0.9,
            "filters_count": 0,
            "intent": "bot_checkin",
            "need_web": False,
            "reason_code": "bot_command_checkin",
            "route": "l1_router",
            "standalone_query_chars": 12,
            "target_types": [],
            "unknown_filter_keys": [],
        },
        "reply": {
            "blocked_reason": None,
            "chars": 56,
            "notes": {
                "at_prefix": "示例助手",
                "at_prefix_added": "示例助手",
                "cleaned_chars": 49,
                "original_chars": 49,
                "segments": 1,
            },
            "segment_chars": [56],
            "segments": 1,
        },
        # 未识别的顶层键：要被折进 <details>，且密钥必须变成 ***
        "config_snapshot": {
            "config_version": 2,
            "values": {
                "llm.providers[0].base_url": "http://127.0.0.1:7863/v1",
                "llm.providers[0].api_key": "sk-synthetic-SHOULD-NOT-LEAK",
                "llm.access_token": "SYNTHETIC_tok-SHOULD-NOT-LEAK",
            },
        },
        "weird_extra": {"note": "未识别字段也要折在 details 里"},
    }
    if index == INDEX_SECRET:
        payload["attempts"] = [
            {"provider": "wb2", "ok": True, "secret": "sk-ATTEMPT-LEAK", "usage": {"total_tokens": 2050}}
        ]
    return json.dumps(payload, ensure_ascii=False)


def _seed_world(path: Path, count: int = TRACE_COUNT) -> None:
    """最小世界库：两个群（其中一个空名，跟真库 group 3 一样）+ 触发消息 + 追踪。"""
    conn = db.connect(path)
    try:
        schema_world.init(conn)
        schema_world.ensure_global_scope(conn)
        scope_ids: dict[str, int] = {}
        for key in (GROUP_A, GROUP_B):
            conn.execute(
                "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('group', ?, ?)",
                (key, NOW),
            )
            scope_ids[key] = int(
                conn.execute("SELECT id FROM scopes WHERE scope_key = ?", (key,)).fetchone()[0]
            )
        for key, name in ((GROUP_A, GROUP_A_NAME), (GROUP_B, "")):
            conn.execute(
                "INSERT INTO groups(scope_id, wx_group_id, name, created_at, updated_at)"
                " VALUES(?, ?, ?, ?, ?)",
                (scope_ids[key], key, name, NOW, NOW),
            )
        conn.execute(
            "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('account', 'acc-1', ?)",
            (NOW,),
        )
        account_scope = int(
            conn.execute("SELECT id FROM scopes WHERE scope_key = 'acc-1'").fetchone()[0]
        )
        conn.execute(
            "INSERT INTO accounts(scope_id, scope_type, account_id, subject_wxid, display_name,"
            " created_at, updated_at) VALUES(?, 'account', ?, ?, ?, ?, ?)",
            (account_scope, "acc-1", "wxid_bot", "示例助手", NOW, NOW),
        )
        base = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        for index in range(count):
            group_key = GROUP_A if index % 2 == 0 else GROUP_B
            msg_uid = "h1:%032x" % index
            conn.execute(
                "INSERT INTO messages(msg_uid, group_scope_id, sender_name, content, ts_ms, created_at)"
                " VALUES(?, ?, ?, ?, ?, ?)",
                (msg_uid, scope_ids[group_key], "群友", _content(index), 1767225600000 + index, NOW),
            )
            started = base + timedelta(seconds=index * 60)
            unfinished = index % 5 == 4              # 每 5 条留一条没结束：耗时必须是「—」
            finished = None if unfinished else started + timedelta(seconds=10)
            conn.execute(
                "INSERT INTO turn_traces(trace_id, account_scope_id, group_scope_id, trigger_msg_uid,"
                " status, trace_json, started_at, finished_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    _trace_id(index),
                    account_scope,
                    scope_ids[group_key],
                    msg_uid,
                    "started" if unfinished else "completed",
                    _trace_payload(index),
                    started.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    finished.strftime("%Y-%m-%dT%H:%M:%SZ") if finished else None,
                ),
            )
    finally:
        conn.close()


def _seed_index(path: Path) -> None:
    conn = db.connect(path)
    try:
        schema_index.init(conn)
        conn.execute(
            "INSERT INTO index_meta(key, value) VALUES('synced_seq', '0')"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
    finally:
        conn.close()


def _fixture(count: int = TRACE_COUNT):
    tmp = scratch_dir(prefix="wxbot-studio-traces-")
    _seed_world(tmp / "world.db", count=count)
    _seed_index(tmp / "index.db")
    cfg = _config(tmp)
    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    client = TestClient(app, base_url="http://127.0.0.1:" + str(policy.port))
    return tmp, cfg, client


def _row_count(conn, table: str) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0])


# ── 列表页 ────────────────────────────────────────────────────────────────
def test_list_page_shows_20_rows_with_total_and_page_number():
    """§14.1：列表 + 分页。25 条真数据 → 第 1 页 20 行、总数 25、页号 1/2。"""
    _tmp, _cfg, client = _fixture()
    response = client.get("/traces")
    assert response.status_code == 200, response.text[:300]
    body = response.text
    assert "共 25 条" in body, "要显示总条数"
    assert "第 1 / 2 页" in body, "要显示页号"
    assert body.count('href="/traces/tr-') == 20, "第 1 页只放 20 条"
    assert "每页 20 条" in body


def test_list_second_page_holds_the_remaining_rows():
    """翻页：第 2 页 5 条，且 newest-first 的顺序正确（第 1 页最新、第 2 页最旧）。"""
    _tmp, _cfg, client = _fixture()
    first = client.get("/traces").text
    second = client.get("/traces?page=2").text
    assert "第 2 / 2 页" in second
    assert second.count('href="/traces/tr-') == 5
    assert _trace_id(TRACE_COUNT - 1) in first, "倒序：最新一条在第 1 页"
    assert _trace_id(0) not in first, "最旧一条不该出现在第 1 页"
    assert _trace_id(0) in second and _trace_id(4) in second
    assert _trace_id(TRACE_COUNT - 1) not in second


def test_list_page_param_is_clamped_instead_of_500():
    """越界/乱码页码不许 500：夹到有效区间（99 → 最后一页，abc/-3/空 → 第 1 页）。"""
    _tmp, _cfg, client = _fixture()
    cases = (("99", "第 2 / 2 页"), ("abc", "第 1 / 2 页"), ("-3", "第 1 / 2 页"), ("", "第 1 / 2 页"))
    for raw, expected in cases:
        response = client.get("/traces?page=" + raw)
        assert response.status_code == 200, raw + " -> " + str(response.status_code)
        assert expected in response.text, raw + " 应显示「" + expected + "」"


def test_list_trigger_preview_is_first_40_chars_only():
    """触发消息摘要 = messages.content 前 40 字，尾部的字不许漏到页面上。"""
    _tmp, _cfg, client = _fixture()
    body = client.get("/traces").text
    sample = _content(24)
    assert sample[:40] in body, "前 40 字要出现"
    assert sample[:41] not in body, "第 41 字不该出现（截断要正好 40 字）"


def test_list_group_name_falls_back_to_wx_group_id():
    """群名取 groups.name；空名（真库 group 3 就是空串）回落到 wx_group_id，而不是空白。"""
    _tmp, _cfg, client = _fixture()
    body = client.get("/traces").text
    assert GROUP_A_NAME in body
    assert GROUP_B in body, "空群名要回落到 wx_group_id"
    assert "scope " in body, "还要能看出 scope id"


def test_list_duration_and_stage_overview_are_seconds():
    """耗时 = finished_at - started_at（毫秒→秒）；阶段概览列真实阶段；未结束显示破折号。"""
    _tmp, _cfg, client = _fixture()
    body = client.get("/traces").text
    assert "10.0 s" in body, "10 秒的 trace 要显示 10.0 s"
    assert "L4 900 ms" in body, "阶段概览要列真实阶段与耗时"
    assert "L1 1.2 s" in body
    assert '<span class="dim">—</span>' in body, "没结束的 trace 耗时显示破折号"


def test_list_nav_link_is_active_and_not_disabled():
    """导出 router 后导航自动点亮「追踪」，不该是灰项。"""
    _tmp, _cfg, client = _fixture()
    body = client.get("/traces").text
    assert 'class="nav-link is-active" href="/traces"' in body


def test_sort_and_group_of_trigger():
    """先排序再分页；错误关联到其他群消息的触发标识不得带出原文。"""
    tmp, _, client = _fixture()
    oldest = client.get("/traces?sort=oldest").text
    assert _trace_id(0) in oldest and _trace_id(24) not in oldest
    with closing(db.connect(tmp / "world.db")) as conn:
        conn.execute("UPDATE turn_traces SET finished_at=?, trigger_msg_uid=? WHERE trace_id=?",
                     ("2026-01-04T00:00:00Z", "h1:%032x" % 1, _trace_id(0)))
    slow = client.get("/traces?sort=slowest").text
    assert slow.index(_trace_id(0)) < slow.index(_trace_id(23))
    assert "当时未记录触发消息" in slow
    detail = client.get("/traces/" + _trace_id(0)).text
    assert "当时未记录触发消息" in detail and _content(1)[:40] not in detail


def test_filter_by_group_and_status_before_paging():
    _, _, client = _fixture()
    filtered = client.get("/traces?group=2&status=started").text
    assert "共 3 条" in filtered and "进行中" in filtered
    for n in range(TRACE_COUNT):
        assert (_trace_id(n) in filtered) == (n % 2 == 0 and n % 5 == 4)
    assert "没有符合筛选条件的调用" in client.get("/traces?status=failed").text
    assert "共 0 条" in client.get("/traces", params={"group": "2 OR 1=1"}).text
    detail = client.get("/traces/" + _trace_id(4) + "?group=2&status=started&page=1").text
    assert 'href="/traces?page=1&amp;group=2&amp;status=started"' in detail


# ── 详情页 ────────────────────────────────────────────────────────────────
def test_detail_lists_every_real_stage_with_metrics():
    """详情：按真实阶段出行，耗时 / 候选数 / token 数 / 降级原因齐全。"""
    _tmp, _cfg, client = _fixture()
    response = client.get("/traces/" + _trace_id(0))
    assert response.status_code == 200, response.text[:300]
    body = response.text
    for label in ("GATE", "L0", "L1", "L2", "L3", "L4", "POST"):
        assert ">" + label + "<" in body, "缺阶段行：" + label
    positions = [body.index(">" + label + "<") for label in ("GATE", "L0", "L4", "POST")]
    assert positions == sorted(positions), "阶段顺序不对：%r" % (positions,)
    assert "trie 查询失败：OperationalError" in body, "L0 的降级原因要显示出来"
    assert ">42<" in body, "L2 候选数取 recall.count"
    assert "2,050（入 2,000 / 出 50）" in body, "L4 的 token 数（总数 + 入/出）"
    assert "1,200（入 1,000 / 出 200）" in body, "L1 的 token 数"
    assert "阶段合计 2,448 ms" in body, "阶段耗时合计"
    assert "墙钟 10.0 s" in body
    assert ">RECALL<" not in body and ">SCOPE<" not in body and ">SEND<" not in body


def test_detail_does_not_invent_missing_stage():
    """trace_json 里没有 l3 就不许画 L3 这一行（不凭空造阶段）。"""
    _tmp, _cfg, client = _fixture()
    body = client.get("/traces/" + _trace_id(INDEX_NO_L3)).text
    assert ">L3<" not in body, "没有 l3 计时与备注时不该出现 L3 行"
    assert ">L2<" in body and ">L4<" in body, "相邻的真实阶段仍在"


def test_detail_redacts_secret_looking_keys():
    """脱敏红线：键名含 key/token/secret/password/authorization 的值一律 ***。"""
    _tmp, _cfg, client = _fixture()
    body = client.get("/traces/" + _trace_id(INDEX_SECRET)).text
    for leaked in ("sk-synthetic-SHOULD-NOT-LEAK", "SYNTHETIC_tok-SHOULD-NOT-LEAK", "sk-ATTEMPT-LEAK"):
        assert leaked not in body, "密钥漏到页面上了：" + leaked
    assert "***" in body, "要留下 *** 占位，让人一眼看出被打码"
    assert "api_key" in body and "access_token" in body, "被打码的键名本身仍可见（便于排查）"


def test_detail_folds_unrecognized_json_into_details():
    """未识别的 trace_json 部分折进 <details><pre class="mono">，不靠 JS。"""
    _tmp, _cfg, client = _fixture()
    body = client.get("/traces/" + _trace_id(0)).text
    assert "<details>" in body, "未识别部分要可折叠"
    assert '<pre class="mono">' in body, "折叠里用 pre.mono 保排版"
    assert "config_snapshot" in body and "weird_extra" in body, "未识别的键要出现"
    assert "未识别字段也要折在 details 里" in body, "未识别内容本身不能丢"
    assert "<summary>" in body


def test_detail_reply_block_is_its_own_panel():
    """正文回复单独一块：有正文本就显示正文，没正文就如实说明。"""
    tmp, _cfg, client = _fixture()
    body = client.get("/traces/" + _trace_id(0)).text
    assert "<h2>正文回复</h2>" in body
    assert "当时未保存回复正文，仅提供统计" in body, "真库 reply 段没有正文，要说明白"
    assert "56 字 · 1 段" in body
    payload = json.loads(_trace_payload(0))
    payload["reply"]["text"] = "这是一段真正写入 trace 的回复正文"
    conn = db.connect(tmp / "world.db")
    try:
        conn.execute(
            "UPDATE turn_traces SET trace_json = ? WHERE trace_id = ?",
            (json.dumps(payload, ensure_ascii=False), _trace_id(0)),
        )
    finally:
        conn.close()
    body2 = client.get("/traces/" + _trace_id(0)).text
    assert "这是一段真正写入 trace 的回复正文" in body2


def test_detail_unknown_trace_is_404():
    """trace_id 不存在 → HTTPException(404)。"""
    _tmp, _cfg, client = _fixture()
    response = client.get("/traces/tr-does-not-exist")
    assert response.status_code == 404
    assert "trace 不存在" in response.text


def test_detail_tolerates_broken_trace_json():
    """trace_json 不是合法 JSON 也不许 500：报错 + 原文（已打码）折叠展示。"""
    _tmp, _cfg, client = _fixture()
    response = client.get("/traces/" + _trace_id(INDEX_BROKEN))
    assert response.status_code == 200, response.text[:300]
    body = response.text
    assert "trace_json 不是合法 JSON" in body
    assert "<details>" in body and '<pre class="mono">' in body
    assert "sk-BROKEN-LEAK" not in body, "坏 JSON 里的密钥也要就地打码"


# ── 只读与降级 ─────────────────────────────────────────────────────────────
def test_pages_never_write():
    """只读页面：访问列表与详情之后，业务表与 audit_logs 都不许变。"""
    tmp, _cfg, client = _fixture()
    client.get("/traces")
    client.get("/traces?page=2")
    client.get("/traces/" + _trace_id(0))
    client.get("/traces/tr-does-not-exist")
    conn = db.connect(tmp / "world.db")
    try:
        assert _row_count(conn, "turn_traces") == TRACE_COUNT
        assert _row_count(conn, "audit_logs") == 0, "只读页面不写 audit_logs"
        assert _row_count(conn, "messages") == TRACE_COUNT
    finally:
        conn.close()


def test_missing_database_degrades():
    """库还没建：列表给「库文件不存在」，详情给错误提示，都不 500。"""
    tmp = scratch_dir(prefix="wxbot-studio-traces-empty-")
    cfg = _config(tmp)
    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    client = TestClient(app, base_url="http://127.0.0.1:" + str(policy.port))
    listing = client.get("/traces")
    assert listing.status_code == 200, listing.text[:300]
    assert "库文件不存在" in listing.text
    detail = client.get("/traces/" + _trace_id(0))
    assert detail.status_code == 200, detail.text[:300]
    assert "库文件不存在" in detail.text


def test_pages_are_fast():
    """一次查询 + 一次 JSON 解析：列表/详情都要在 50ms 量级（这里放宽到 0.5s 防抖动）。"""
    _tmp, _cfg, client = _fixture()
    client.get("/traces")                              # 预热模板缓存
    start = time.perf_counter()
    client.get("/traces")
    listing_ms = (time.perf_counter() - start) * 1000
    start = time.perf_counter()
    client.get("/traces/" + _trace_id(0))
    detail_ms = (time.perf_counter() - start) * 1000
    print("    list %.1f ms / detail %.1f ms" % (listing_ms, detail_ms))
    assert listing_ms < 500, "列表页太慢：%.1f ms" % listing_ms
    assert detail_ms < 500, "详情页太慢：%.1f ms" % detail_ms


# ── 纯函数 ────────────────────────────────────────────────────────────────
def test_duration_and_format_helpers():
    """耗时换算与显示格式：ISO Z 串、缺 finished_at、倒挂时间、毫秒→秒。"""
    assert data_traces.duration_seconds("2026-09-19T16:54:12Z", "2026-09-19T16:54:22Z") == 10.0
    assert data_traces.duration_seconds("2026-09-19T16:54:22Z", "2026-09-19T16:54:12Z") is None
    assert data_traces.duration_seconds("2026-09-19T16:54:12Z", None) is None
    assert data_traces.duration_seconds("不是时间", "2026-09-19T16:54:12Z") is None
    assert data_traces.fmt_ms(13) == "13 ms"
    assert data_traces.fmt_ms(2871) == "2.9 s"
    assert data_traces.fmt_ms(None) == "—"


def test_preview_and_stage_helpers():
    """触发摘要只取前 40 字；阶段键只认 gate/post/l数字；概览跳过 0 耗时。"""
    assert data_traces.preview_text("a" * 80) == "a" * 40
    assert data_traces.preview_text(None) == ""
    assert data_traces.preview_text("  空格  ") == "空格"
    assert data_traces.is_stage_key("l4") and data_traces.is_stage_key("GATE")
    assert not data_traces.is_stage_key("recall") and not data_traces.is_stage_key("send")
    assert data_traces.summarize_timings({"gate": 0, "l0": 13, "l2": 6405}) == "L0 13 ms · L2 6.4 s"


def test_redaction_helper_covers_all_markers():
    """脱敏纯函数：五个片段全命中，普通键不受影响，嵌套结构递归打码。"""
    for key in ("api_key", "access_token", "client_secret", "db_password", "Authorization"):
        assert data_traces.is_secret_key(key) is True, key
    assert data_traces.is_secret_key("group_name") is False
    redacted = data_traces.redact(
        {"api_key": "x", "nested": {"Authorization": "Bearer y"}, "rows": [{"password": "z"}], "ok": 1}
    )
    assert redacted["api_key"] == "***"
    assert redacted["nested"]["Authorization"] == "***"
    assert redacted["rows"][0]["password"] == "***"
    assert redacted["ok"] == 1


def test_stage_rows_ignores_non_stage_keys():
    """stage_rows 只吃阶段键：notes 里的 recall/scope/send 不会变成阶段行。"""
    data = {
        "timings": {"l0": 1, "l4": 2},
        "notes": {"l0": {"trie_hits": 3}, "send": {"code": "shadow_mode"}, "recall": {"count": 9}},
    }
    rows = data_traces.stage_rows(data)
    assert [row["label"] for row in rows] == ["L0", "L4"]
    assert rows[0]["candidates"] == "3"
    assert data_traces.stage_total_ms(data) == 3


def test_unrecognized_payload_drops_structured_keys():
    """未识别载荷只留结构化之外的键，且脱敏后才给模板。"""
    body, keys = data_traces.unrecognized_payload(
        {"timings": {"l0": 1}, "reply": {"chars": 1}, "extra": {"api_key": "x", "keep": 1}}
    )
    assert keys == ["extra"]
    assert "timings" not in body and "reply" not in body
    assert '"api_key": "***"' in body and '"keep": 1' in body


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
