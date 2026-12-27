"""tests.admin · 管家页（Curator 运行记录）。

覆盖母文档 §14.1「知识管家」+ docs/contracts/governance.md：
- 列表页：run_id（短）/ 触发方式 / 群名 / 状态 / 步数 / 提案数 / 总 token / 耗时 / 开始时间；
  created_at 倒序；分页；顶部四张卡片（总运行数 / 成功 / 受控终止 / 失败）
- 详情页：头部（run_id 全文 / trigger / 群 / charter_version / provider+model_id / 状态 /
  起止时间 / 耗时 / usage_json 的 token 数字）+ steps_json 时间线 + summary 单独一块 + 该 run 的提案
- 脱敏红线：键名含 key/token/secret/password/authorization 的字段一律不渲染；
  计量类（max_tokens / token_count / total_tokens ...）按数字渲染
- 只读：请求前后 world.db 字节不变；CSP 安全（无内联 style / 单脚本标签）

测试数据全部是**合成**的（5 条 run，含 completed / cancelled / failed / queued 与解析失败步），
不依赖真库里那条 cur_20261210T151144Z_77a30c。

可直接运行：python tests/admin/test_curator_runs.py
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from wxbot_studio.admin import data_curator_runs  # noqa: E402
from wxbot_studio.admin.app import create_app  # noqa: E402
from wxbot_studio.admin.security import AdminSecurityPolicy  # noqa: E402
from wxbot_studio.core.config import Config  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

NOW = "2026-12-10T00:00:00Z"

# ── 合成数据：5 条 run（run_id 由新到旧，页面必须按这个顺序出） ───────────────
RUN_PARSE = "cur_20261205T120000Z_000001"   # cancelled（连续解析失败）+ 满身凭据字段
RUN_OK = "cur_20261204T100000Z_000002"      # completed + 2 条提案 + 300 字摘要
RUN_FAILED = "cur_20261203T090000Z_000003"  # failed（phase=error）
RUN_MAXSTEP = "cur_20261202T080000Z_000004"  # cancelled（max_steps）
RUN_QUEUED = "cur_20261201T070000Z_000005"  # queued（没开始、没结束）
ALL_RUNS = (RUN_PARSE, RUN_OK, RUN_FAILED, RUN_MAXSTEP, RUN_QUEUED)

#: 绝不能出现在页面上的凭据值（脱敏红线的物证）
SECRET_VALUES = ("sk-LEAK-KEY-001", "Bearer LEAK-AUTH-002", "LEAK-SECRET-003")

LONG_RESULT = "甲" * 300


# ── 夹具 ──────────────────────────────────────────────────────────────────
def _config(tmp: Path, *, port: int = 8889) -> Config:
    """只指向临时目录的 Config；不依赖仓库里的 config.local.yaml。"""
    raw = {
        "app": {"name": "wxbot-studio-test", "environment": "test", "timezone": "Asia/Shanghai"},
        "paths": {"world_db": str(tmp / "world.db"), "index_db": str(tmp / "index.db")},
        "admin": {
            "host": "127.0.0.1",
            "port": port,
            "access_token": "",
            "allowed_origins": ["http://127.0.0.1:" + str(port)],
        },
    }
    return Config(raw=raw, sources=(), base_dir=tmp)


def _step(
    phase: str,
    *,
    tool_name: str = "",
    result: str = "",
    ok: bool = False,
    code: str = "",
    elapsed_ms: int = 0,
    tokens: int = 0,
    arguments: str = "",
) -> dict:
    """一条步骤轨迹：字段与 curator/agent.py 的 _step() 完全一致（8 个键）。"""
    return {
        "phase": phase,
        "tool_name": tool_name,
        "arguments_summary": arguments,
        "result_summary": result,
        "ok": ok,
        "code": code,
        "elapsed_ms": elapsed_ms,
        "tokens": tokens,
    }


def _add_run(
    conn,
    run_id: str,
    *,
    scope_id: int,
    status: str,
    created_at: str,
    trigger: str = "manual",
    started_at: str | None = None,
    finished_at: str | None = None,
    steps: tuple = (),
    usage: dict | None = None,
    model_info: dict | None = None,
    summary: str = "",
    task: str = "",
    time_range: dict | None = None,
    charter: str = "curator-charter-v1",
) -> str:
    """插一条 curator_runs；JSON 列在这里序列化，测试里读起来才像真实落库的形状。"""
    conn.execute(
        "INSERT INTO curator_runs(run_id, trigger, scope_id, time_range_json, charter_version,"
        " model_info_json, task_description, steps_json, usage_json, summary, status,"
        " created_at, started_at, finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            run_id,
            trigger,
            scope_id,
            json.dumps(time_range or {}, ensure_ascii=False),
            charter,
            json.dumps(model_info or {}, ensure_ascii=False),
            task,
            json.dumps(list(steps), ensure_ascii=False),
            json.dumps(usage or {}, ensure_ascii=False),
            summary,
            status,
            created_at,
            started_at,
            finished_at,
        ),
    )
    return run_id


def _add_proposal(
    conn,
    run_id: str,
    key: str,
    *,
    action_type: str = "create_object",
    review_status: str = "pending",
    rationale: str = "",
) -> int:
    """插一条提案（idempotency_key 唯一，所以每条都要给不同的 key）。"""
    conn.execute(
        "INSERT INTO proposals(run_id, action_type, idempotency_key, payload_json, diff_json,"
        " rationale, review_status, created_at) VALUES(?,?,?,?,?,?,?,?)",
        (
            run_id,
            action_type,
            key,
            json.dumps({"object_type": "work", "scope_id": 2, "fields": {}}, ensure_ascii=False),
            "{}",
            rationale,
            review_status,
            NOW,
        ),
    )
    return int(conn.execute("SELECT MAX(id) FROM proposals").fetchone()[0])


def _seed_world(path: Path) -> dict:
    """最小世界库：global scope + 一个群 + 5 条合成 run + R2 的 2 条提案。"""
    conn = db.connect(path)
    try:
        schema_world.init(conn)
        global_scope = schema_world.ensure_global_scope(conn)
        conn.execute(
            "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('group', 'grp-curator', ?)",
            (NOW,),
        )
        group_scope = int(
            conn.execute("SELECT id FROM scopes WHERE scope_key = 'grp-curator'").fetchone()[0]
        )
        conn.execute(
            "INSERT INTO groups(scope_id, wx_group_id, name, created_at, updated_at)"
            " VALUES(?, ?, ?, ?, ?)",
            (group_scope, "12345@chatroom", "合成管家群", NOW, NOW),
        )

        # ① cancelled：连续两次解析失败（parse_error_twice），且满身凭据字段
        _add_run(
            conn,
            RUN_PARSE,
            scope_id=group_scope,
            status="cancelled",
            trigger="daily",
            created_at="2026-12-05T12:00:00Z",
            started_at="2026-12-05T12:00:00Z",
            finished_at="2026-12-05T12:00:05Z",
            steps=(
                _step(
                    "tool_call",
                    tool_name="inspect_ontology_catalog",
                    result='ok=True data={"objects": {"total": 1090}}',
                    ok=True,
                    elapsed_ms=9,
                    tokens=2103,
                    arguments='{"limit": 50}',
                ),
                _step(
                    "parse_error",
                    result="invalid_json：模型回复为空",
                    code="invalid_json",
                    elapsed_ms=1200,
                    tokens=800,
                ),
                _step(
                    "parse_error",
                    result="invalid_json：不是合法 JSON：Expecting value",
                    code="invalid_json",
                    elapsed_ms=1400,
                    tokens=900,
                ),
            ),
            usage={
                "total_tokens": 3000,
                "prompt_tokens": 2500,
                "completion_tokens": 500,
                "steps": 3,
                "tool_calls": 1,
                "proposals": 0,
                "reason": "parse_error_twice",
                "max_tokens": 100000,
                "token_count": 5,
                "api_key": "sk-LEAK-KEY-001",
                "authorization": "Bearer LEAK-AUTH-002",
                "secret_note": "LEAK-SECRET-003",
            },
            model_info={
                "provider": "wb2",
                "model_id": "deepseek-v4.1-flash",
                "purpose": "curator",
                "api_key": "sk-LEAK-KEY-001",
            },
            summary="受控终止（parse_error_twice）：模型连续两次没按协议回 JSON。",
            task="每日整理：合成测试用的时间窗",
            time_range={"start_ts_ms": 1794323504727, "end_ts_ms": 1796915504727},
        )

        # ② completed：2 步，其中一步结果摘要有 300 字（必须折起来），产出 2 条提案
        _add_run(
            conn,
            RUN_OK,
            scope_id=group_scope,
            status="completed",
            created_at="2026-12-04T10:00:00Z",
            started_at="2026-12-04T10:00:00Z",
            finished_at="2026-12-04T10:00:30Z",
            steps=(
                _step(
                    "tool_call",
                    tool_name="detect_long_posts",
                    result=LONG_RESULT,
                    ok=True,
                    elapsed_ms=17,
                    tokens=12345,
                    arguments='{"min_chars": 300}',
                ),
                _step("done", result="整理完 1 部作品与 1 条别名。", ok=True, elapsed_ms=800, tokens=600),
            ),
            usage={
                "total_tokens": 12345,
                "prompt_tokens": 11000,
                "completion_tokens": 1345,
                "steps": 2,
                "tool_calls": 1,
                "proposals": 2,
                "reason": "",
            },
            model_info={"provider": "wb2", "model_id": "deepseek-v4.1-flash", "purpose": "curator"},
            summary="正常收口：2 步，提交 2 条提案。",
        )

        # ③ failed：异常折成 phase=error
        _add_run(
            conn,
            RUN_FAILED,
            scope_id=group_scope,
            status="failed",
            created_at="2026-12-03T09:00:00Z",
            started_at="2026-12-03T09:00:00Z",
            finished_at="2026-12-03T09:00:07Z",
            steps=(
                _step(
                    "error",
                    ok=False,
                    code="exception",
                    result="RuntimeError: llm timeout",
                    elapsed_ms=5000,
                ),
            ),
            usage={"total_tokens": 500, "steps": 1, "reason": "RuntimeError: llm timeout"},
            summary="运行失败：RuntimeError: llm timeout",
        )

        # ④ cancelled：max_steps（usage.steps 故意写 99，页面必须按 steps_json 的 4 步显示）
        _add_run(
            conn,
            RUN_MAXSTEP,
            scope_id=group_scope,
            status="cancelled",
            trigger="scheduled",
            created_at="2026-12-02T08:00:00Z",
            started_at="2026-12-02T08:00:00Z",
            finished_at="2026-12-02T08:00:19Z",
            steps=(
                _step("tool_call", tool_name="list_chat_episodes", result="ok=True", ok=True,
                      elapsed_ms=3, tokens=100),
                _step("tool_call", tool_name="read_messages", result="ok=False", ok=False,
                      code="tool_timeout", elapsed_ms=30000, tokens=200),
                _step("tool_call", tool_name="find_ontology_gaps", result="ok=True", ok=True,
                      elapsed_ms=12, tokens=300),
                _step("tool_call", tool_name="propose_add_alias", result="ok=True", ok=True,
                      elapsed_ms=1, tokens=400),
            ),
            usage={"total_tokens": 9876, "steps": 99, "tool_calls": 4, "proposals": 0,
                   "reason": "max_steps"},
            summary="受控终止（max_steps）：用满 4 步预算。",
        )

        # ⑤ queued：还没开始（没有 started_at / finished_at，耗时必须是破折号）；挂在 global scope
        _add_run(
            conn,
            RUN_QUEUED,
            scope_id=global_scope,
            status="queued",
            created_at="2026-12-01T07:00:00Z",
        )

        proposal_pending = _add_proposal(
            conn,
            RUN_OK,
            "key-curator-1",
            rationale="群内连续多段长文是同一部小说的分章正文，建议新建作品对象。",
        )
        proposal_approved = _add_proposal(
            conn,
            RUN_OK,
            "key-curator-2",
            action_type="add_alias",
            review_status="approved",
            rationale="这个别名在群里高频出现。",
        )
        return {
            "global_scope": global_scope,
            "group_scope": group_scope,
            "proposal_pending": proposal_pending,
            "proposal_approved": proposal_approved,
        }
    finally:
        conn.close()


def _fixture(seed: bool = True):
    """临时目录 + 世界库 + 一个 TestClient（不占端口，不起 uvicorn）。"""
    tmp = scratch_dir(prefix="wxbot-studio-curator-")
    world = tmp / "world.db"
    ids: dict = {}
    if seed:
        ids = _seed_world(world)
    else:
        conn = db.connect(world)
        try:
            schema_world.init(conn)
            schema_world.ensure_global_scope(conn)
        finally:
            conn.close()
    cfg = _config(tmp)
    policy = AdminSecurityPolicy.from_config(cfg)
    app = create_app(cfg, policy=policy)
    client = TestClient(app, base_url="http://127.0.0.1:" + str(policy.port))
    return tmp, cfg, ids, client


def _row_containing(body: str, needle: str) -> str:
    """取出包含 needle 的那个 tr…/tr 片段，用来断言「这一行」的单元格。"""
    start = body.find(needle)
    assert start >= 0, "页面上找不到 " + needle
    row_start = body.rfind("<tr>", 0, start)
    row_end = body.find("</tr>", start)
    assert row_start >= 0 and row_end > 0, "找不到 " + needle + " 所在的表格行"
    return body[row_start:row_end]


def _run_links(body: str) -> list[str]:
    """页面里所有运行详情链接（/curator-runs/cur_…），按出现顺序。"""
    return re.findall(r'href="/curator-runs/(cur_[0-9TZ_]+)(?:\?[^"]*)?"', body)


def _status_count(body: str, label: str) -> str:
    """各筛选项展示全库计数，不受当前页和筛选结果影响。"""
    match = re.search(re.escape(label) + r"\s*<span>([\d,]+)</span>", body)
    assert match, "状态筛选没有显示数量：" + label
    return match[1]


def test_list_counts_and_filters_by_status():
    _tmp, _cfg, _ids, client = _fixture()
    response = client.get("/curator-runs")
    assert response.status_code == 200, response.text[:300]
    body = response.text
    assert _status_count(body, "全部") == "5"
    assert _status_count(body, "已完成") == "1"
    assert _status_count(body, "已停止") == "2"
    assert _status_count(body, "失败") == "1"
    assert _status_count(body, "排队中") == "1"
    assert _run_links(client.get("/curator-runs?status=queued").text) == [RUN_QUEUED]
    stopped = client.get("/curator-runs?status=cancelled").text
    assert _run_links(stopped) == [RUN_PARSE, RUN_MAXSTEP]
    assert _status_count(stopped, "全部") == "5"
    assert _run_links(client.get("/curator-runs?status=bogus").text) == list(ALL_RUNS)
    assert "这个状态下暂无任务" in client.get("/curator-runs?status=running").text
    detail = client.get("/curator-runs/" + RUN_PARSE + "?status=cancelled&page=1").text
    assert 'href="/curator-runs?page=1&amp;status=cancelled"' in detail


def test_list_is_ordered_by_created_at_desc():
    """默认排序：created_at 倒序（最新的在最上面），5 条一条不少。"""
    _tmp, _cfg, _ids, client = _fixture()
    body = client.get("/curator-runs").text
    assert _run_links(body) == list(ALL_RUNS), "顺序应为 created_at 倒序：" + str(_run_links(body))


def test_list_row_shows_all_columns():
    """每行：run_id（短+全文）/ 触发 / 群 / 状态 / 步数 / 提案数 / 总 token / 耗时 / 开始时间。"""
    _tmp, _cfg, _ids, client = _fixture()
    body = client.get("/curator-runs").text

    ok_row = _row_containing(body, RUN_OK)
    assert "cur_20261204T100000Z_0…" in ok_row, "run_id 要显示短形态：" + ok_row
    assert "title=\"" + RUN_OK + "\"" in ok_row, "短形态要有 title 兜全文"
    assert "tag-completed" in ok_row
    assert "manual" in ok_row, "触发方式要显示：" + ok_row
    assert "合成管家群" in ok_row, "群名要显示：" + ok_row
    assert 'class="num">2</td>' in ok_row, "步数 2 / 提案 2 都要显示：" + ok_row
    assert "12,345" in ok_row, "总 token 要千分位：" + ok_row
    assert "30.0 s" in ok_row, "耗时 30 秒要显示：" + ok_row
    assert "12-04" in ok_row, "开始时间要按本地时区显示：" + ok_row

    step_row = _row_containing(body, RUN_MAXSTEP)
    assert "tag-cancelled" in step_row
    assert "max_steps" in step_row, "受控终止原因要显示：" + step_row
    assert "9,876" in step_row
    assert "19.0 s" in step_row


def test_list_step_count_comes_from_steps_json():
    """步数取 steps_json 的数组长度，不信 usage_json.steps（④ 故意写成 99）。"""
    _tmp, _cfg, _ids, client = _fixture()
    body = client.get("/curator-runs").text
    row = _row_containing(body, RUN_MAXSTEP)
    assert '<td class="num">4</td>' in row, "steps_json 有 4 步，页面必须显示 4：" + row
    assert "99" not in row, "usage_json.steps=99 不该被当成步数：" + row


def test_unfinished_run_shows_dash_for_duration():
    """没跑完（无 started_at/finished_at）的 run：耗时显示破折号，不编造数字。"""
    _tmp, _cfg, _ids, client = _fixture()
    row = _row_containing(client.get("/curator-runs").text, RUN_QUEUED)
    assert "—" in row, "耗时列应为破折号：" + row
    assert "s<" not in row, "未结束的 run 不该显示秒数：" + row
    assert "global scope 1" in row, "global scope 没有群名，要退回「类型 scope N」：" + row


def test_list_page_clamps_and_tolerates_junk():
    """?page= 越界或乱码都回到有效页，不 500 也不白屏。"""
    _tmp, _cfg, _ids, client = _fixture()
    for raw in ("2", "99", "abc", "-3", ""):
        response = client.get("/curator-runs", params={"page": raw})
        assert response.status_code == 200, "?page=" + raw + " 应 200，实际 " + str(response.status_code)
        assert "第 1 / 1 页" in response.text, "?page=" + raw + " 应夹到唯一的一页"


def test_list_paginates_at_data_layer():
    """分页在数据层就位：每页 2 条 → 3 页，第 2 页是中间那两条。"""
    tmp, cfg, _ids, _client = _fixture()
    conn = db.connect(tmp / "world.db", readonly=True)
    try:
        first = data_curator_runs.list_runs(cfg, page=1, per_page=2)
        second = data_curator_runs.list_runs(cfg, page=2, per_page=2)
        last = data_curator_runs.list_runs(cfg, page=99, per_page=2)
    finally:
        conn.close()
    assert first["total"] == 5 and first["pages"] == 3, str(first)[:200]
    assert [row["run_id"] for row in first["rows"]] == list(ALL_RUNS[:2])
    assert [row["run_id"] for row in second["rows"]] == list(ALL_RUNS[2:4])
    assert second["page"] == 2
    assert last["page"] == 3, "越界页码要夹到最后一页"
    assert [row["run_id"] for row in last["rows"]] == [ALL_RUNS[4]]


def test_empty_state_when_no_runs():
    """库里还没有 run：给明确空态 + 怎么产生第一条，不空白也不报错。"""
    _tmp, _cfg, _ids, client = _fixture(seed=False)
    response = client.get("/curator-runs")
    assert response.status_code == 200, response.text[:300]
    assert "还没有管家运行记录" in response.text
    assert 'href="/govern"' in response.text and "前往知识管家" in response.text
    assert _status_count(response.text, "全部") == "0"


# ── 详情页 ────────────────────────────────────────────────────────────────
def test_detail_header_shows_run_identity():
    """头部：run_id 全文 / trigger / 群 / charter_version / provider+model_id / 状态 / 时间 / 耗时。"""
    _tmp, _cfg, _ids, client = _fixture()
    response = client.get("/curator-runs/" + RUN_PARSE)
    assert response.status_code == 200, response.text[:300]
    body = response.text
    assert RUN_PARSE in body, "run_id 全文要出现"
    assert "tag-cancelled" in body
    assert "已停止" in body
    assert "parse_error_twice" in body, "终止原因（usage_json.reason）要露出"
    assert "daily" in body, "触发方式要显示"
    assert "合成管家群" in body
    assert "curator-charter-v1" in body
    assert "wb2" in body, "model_info.provider 要显示"
    assert "deepseek-v4.1-flash" in body, "model_info.model_id 要显示"
    assert "5.0 s" in body, "耗时 5 秒要显示"
    assert "11-10 23:11" in body and "12-10 23:11" in body, "时间窗要按本地时区渲染"
    assert "总 token 3,000（入 2,500 / 出 500）" in body, "usage_json 的 token 数字要算出来"


def test_detail_steps_timeline_has_one_row_per_step():
    """steps_json → 时间线：每步一行，含 phase / tool / ok / 耗时 / 摘要 / code。"""
    _tmp, _cfg, _ids, client = _fixture()
    body = client.get("/curator-runs/" + RUN_PARSE).text
    assert "步骤时间线" in body
    assert "<small>3 步</small>" in body and body.count('class="review-step-main"') == 3, "3 条 steps 要如实说 3 步"
    for phase in ("tool_call", "parse_error"):
        assert ">" + phase + "</span>" in body, "phase 要显示：" + phase
    assert "inspect_ontology_catalog" in body, "tool_name 要显示"
    assert "9 ms" in body, "耗时按毫秒显示"
    assert "1.2 s" in body, "1200ms 要折成秒"
    assert '<span class="tag tag-failed mono">invalid_json</span>' in body, "失败步要给 code 标签"
    assert "模型回复为空" in body, "失败步的 message（result_summary）要显示"
    assert "2,103" in body, "每步的 token 数要显示"


def test_detail_long_result_summary_is_folded():
    """长结果摘要折进 details（不丢内容，但不撑爆表格）。"""
    _tmp, _cfg, _ids, client = _fixture()
    body = client.get("/curator-runs/" + RUN_OK).text
    assert "<summary>展开结果摘要（300 字符）</summary>" in body, "300 字摘要要折起来并标出字数"
    assert LONG_RESULT in body, "折叠不等于丢内容，全文仍要在 HTML 里"
    assert "参数摘要" in body, "参数摘要也要能展开看"


def test_detail_summary_is_its_own_block():
    """summary 单独一块，按段落展开。"""
    _tmp, _cfg, _ids, client = _fixture()
    body = client.get("/curator-runs/" + RUN_FAILED).text
    assert ">管家总结<" in body, "summary 要有自己的标题"
    assert "运行失败：RuntimeError: llm timeout" in body
    assert "失败" in body and "tag-failed" in body, "failed 状态要用红色标签"
    assert "exception" in body, "phase=error 的 code 要显示"


def test_detail_proposals_link_to_inbox():
    """该 run 产出的提案逐条列出，并链接到 /inbox/{id}（收件箱页由 W8 补齐）。"""
    tmp, _cfg, ids, client = _fixture()
    body = client.get("/curator-runs/" + RUN_OK).text
    assert "本次产出的提案" in body
    assert "<small>2 条</small>" in body and body.count('class="review-proposal"') == 2
    assert 'href="/inbox/' + str(ids["proposal_pending"]) + '"' in body, "pending 提案要能点进收件箱"
    assert 'href="/inbox/' + str(ids["proposal_approved"]) + '"' in body
    assert "tag-pending" in body and "tag-approved" in body
    assert "create_object" in body and "add_alias" in body, "动作类型要显示"
    assert "建议新建作品对象" in body, "理由预览要显示"


def test_detail_without_proposals_says_so():
    """没产出提案的 run：不从缺失的提案推断运行成功或已完成探查。"""
    _tmp, _cfg, _ids, client = _fixture()
    body = client.get("/curator-runs/" + RUN_FAILED).text
    assert "这次运行没有产出提案" in body
    assert "只做了只读探查" not in body
    assert "/inbox/" not in body, "没有提案就不该出现收件箱链接"


def test_red_line_never_renders_credential_fields():
    """脱敏红线：键名含 key/token/secret/password/authorization 的字段一律不渲染。"""
    _tmp, _cfg, _ids, client = _fixture()
    body = client.get("/curator-runs/" + RUN_PARSE).text
    for secret in SECRET_VALUES:
        assert secret not in body, "凭据值泄露到页面：" + secret
    for key_name in ("api_key", "secret_note"):
        assert key_name not in body, "凭据字段名不该出现：" + key_name
    assert "另有 3 个键名含凭据字样" in body, "usage_json 里 3 个凭据字段要被拦下并如实计数"
    assert "另有 1 个键名含凭据字样" in body, "model_info 里 1 个凭据字段要被拦下"


def test_metric_keys_still_render_as_numbers():
    """计量类放行：max_tokens / token_count 是统计指标，按数字渲染。"""
    _tmp, _cfg, _ids, client = _fixture()
    body = client.get("/curator-runs/" + RUN_PARSE).text
    assert '<td class="mono">max_tokens</td>' in body, "max_tokens 这个键要能看见"
    assert "100,000" in body, "max_tokens=100000 要渲染成千分位数字"
    assert '<td class="mono">token_count</td>' in body
    assert '<td class="num mono">5</td>' in body, "token_count=5 要渲染成数字"
    assert "总 token" in body and "3,000" in body


def test_detail_404_for_unknown_run():
    """不存在的 run_id → 404（统一错误页，不是 500 也不是空页面）。"""
    _tmp, _cfg, _ids, client = _fixture()
    missing = client.get("/curator-runs/cur_19990101T000000Z_deadbe")
    assert missing.status_code == 404, missing.text[:200]
    assert "curator run 不存在" in missing.text


def test_detail_steps_json_parse_error_is_shown():
    """steps_json 坏了：页面照开，把解析错误写在时间线位置，不假装 0 步。"""
    tmp, _cfg, _ids, client = _fixture()
    conn = db.connect(tmp / "world.db")
    try:
        conn.execute(
            "UPDATE curator_runs SET steps_json = ? WHERE run_id = ?", ("{not json", RUN_OK)
        )
    finally:
        conn.close()
    response = client.get("/curator-runs/" + RUN_OK)
    assert response.status_code == 200, response.text[:300]
    assert "steps_json 解析失败" in response.text
    assert "不是合法 JSON" in response.text
    assert "这次运行没有记下任何步骤" not in response.text, "解析失败不能伪装成「没有步骤」"


def test_missing_database_shows_error_instead_of_500():
    """库还没建时两个页面都能打开，把原因写清楚。"""
    tmp = scratch_dir(prefix="wxbot-studio-curator-empty-")
    cfg = _config(tmp)
    policy = AdminSecurityPolicy.from_config(cfg)
    client = TestClient(create_app(cfg, policy=policy), base_url="http://127.0.0.1:" + str(policy.port))
    listing = client.get("/curator-runs")
    assert listing.status_code == 200, listing.text[:300]
    assert "库文件不存在" in listing.text and "读取失败" in listing.text
    detail = client.get("/curator-runs/" + RUN_OK)
    assert detail.status_code == 200, detail.text[:300]
    assert "库文件不存在" in detail.text


def test_page_is_csp_safe_and_nav_links_the_page():
    """CSP 只有 style-src self / script-src self：不许内联 style、不许内联脚本；导航里管家是活链接。"""
    _tmp, _cfg, _ids, client = _fixture()
    for path in ("/curator-runs", "/curator-runs/" + RUN_PARSE, "/curator-runs/" + RUN_OK):
        body = client.get(path).text
        assert 'style="' not in body, path + " 出现了内联 style（CSP 会拦掉）"
        assert " onclick=" not in body and " onload=" not in body, path + " 出现了内联事件"
        assert body.count("<script") == 1, path + " 只应有 base.html 那一个 admin.js 脚本标签"
        assert '<a class="nav-link is-active" href="/curator-runs" aria-current="page"' in body, path + " 导航未激活"


def test_requests_do_not_modify_world_db():
    """只读页面：一串请求前后 world.db 字节完全一致，WAL 也没写入任何页。"""
    tmp, _cfg, _ids, client = _fixture()
    path = tmp / "world.db"
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    client.get("/curator-runs")
    client.get("/curator-runs", params={"page": "2"})
    for run_id in ALL_RUNS:
        client.get("/curator-runs/" + run_id)
    client.get("/curator-runs/cur_19990101T000000Z_deadbe")
    after = hashlib.sha256(path.read_bytes()).hexdigest()
    assert before == after, "管家页不得写 world.db"
    wal = tmp / "world.db-wal"
    assert (wal.stat().st_size if wal.exists() else 0) == 0, "只读访问不该向 WAL 写入任何页"


# ── 纯函数（脱敏与解析口径直接单测，不靠页面） ─────────────────────────────
def test_secret_and_metric_key_semantics():
    """红线口径：命中字样 + 不是计量类 → 不渲染；计量类放行。"""
    assert data_curator_runs.is_hidden_key("api_key") is True
    assert data_curator_runs.is_hidden_key("authorization") is True
    assert data_curator_runs.is_hidden_key("bot_token") is True
    assert data_curator_runs.is_hidden_key("password") is True
    assert data_curator_runs.is_hidden_key("max_tokens") is False
    assert data_curator_runs.is_hidden_key("token_count") is False
    assert data_curator_runs.is_metric_key("total_tokens") is True
    assert data_curator_runs.is_secret_key("max_tokens") is True, "字样上仍算命中，只是被计量类豁免"
    assert data_curator_runs.is_secret_key("steps") is False


def test_visible_items_drops_secrets_and_counts_them():
    """摊平 JSON 时凭据键整条丢掉，并如实报出被拦掉的个数（含嵌套）。"""
    items, hidden = data_curator_runs.visible_items(
        {"total_tokens": 7, "api_key": "LEAK-X", "budget": {"max_tokens": 5, "bot_token": "LEAK-Y"}}
    )
    keys = [item["key"] for item in items]
    assert keys == ["budget.max_tokens", "total_tokens"], str(keys)
    assert hidden == 2
    texts = {item["key"]: item["text"] for item in items}
    assert texts["total_tokens"] == "7"
    assert texts["budget.max_tokens"] == "5"
    assert "LEAK-X" not in str(items) and "LEAK-Y" not in str(items)


def test_parse_helpers_are_honest_about_bad_json():
    """坏 JSON 不许静默成空：解析函数返回错误文本，页面据此显示出来。"""
    steps, error = data_curator_runs.parse_steps("{not json")
    assert steps == [] and "不是合法 JSON" in error
    steps, error = data_curator_runs.parse_steps('{"phase": "done"}')
    assert steps == [] and "顶层不是数组" in error
    steps, error = data_curator_runs.parse_steps("[]")
    assert steps == [] and error == ""
    usage, error = data_curator_runs.parse_json_object("nope", "usage_json")
    assert usage == {} and "usage_json" in error
    usage, error = data_curator_runs.parse_json_object("[1, 2]", "usage_json")
    assert usage == {} and "顶层不是对象" in error


def test_step_rows_and_short_id_helpers():
    """步骤行：缺字段不编造；run_id 短形态只截超长的那部分。"""
    rows = data_curator_runs.step_rows([{}, {"phase": "done", "ok": True, "tokens": 5}])
    assert rows[0]["phase"] == "unknown"
    assert rows[0]["ok_text"] == "失败"
    assert rows[0]["phase_class"] == "tag"
    assert rows[1]["phase_class"] == "tag tag-done"
    assert rows[1]["ok_text"] == "ok"
    assert rows[1]["elapsed"] == "—", "没写 elapsed_ms 就不许编造 0 ms"
    assert data_curator_runs.short_run_id("cur_20261210T151144Z_77a30c") == "cur_20261210T151144Z_7…"
    assert data_curator_runs.short_run_id("cur_x") == "cur_x"
    assert data_curator_runs.fmt_ms(9) == "9 ms"
    assert data_curator_runs.fmt_ms(1200) == "1.2 s"
    assert data_curator_runs.fmt_ms(None) == "—"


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
