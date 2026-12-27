"""R8 治理全链演练：真实 curator.agent.run、真实管理接口人工批准与真实 run_recall。

唯一世界库、索引库和工作库均为临时合成数据；模型全部是记录调用的假实现，不联网。
"""
from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tests" / "curator"))

from fastapi.testclient import TestClient

import test_agent_programs as agent_fixtures
import test_agent_reorg_tools as reorg_fixtures
from wxbot_studio.admin.app import create_app
from wxbot_studio.admin.security import CSRF_COOKIE, CSRF_HEADER, AdminSecurityPolicy
from wxbot_studio.core.config import Config
from wxbot_studio.curator import agent, agent_programs, classification_tools, record_tools
from wxbot_studio.llm.types import CompletionResult, Usage
from wxbot_studio.pipeline import turn as turnmod
from wxbot_studio.curator.program_ledger import ProgramReceiptStore
from wxbot_studio.ontology import classification_registry as registry
from wxbot_studio.ontology import field_templates as templates
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.search.engine import RecallRequest, run_recall
from wxbot_studio.search.plan import SearchPlan

TS = reorg_fixtures.TS
NOW_MS = reorg_fixtures.NOW_MS
PORT = 8889
BASE = "http://127.0.0.1:" + str(PORT)

KEEP_NAME = "研发交接主流程"
KEEP_SUMMARY = "发布交接基础流程：发布前逐项核对历史交接事项与回滚安排。"
ABSORB_NAME = "发布交接补充卡"
MARKER = "蓝鲸归航核验码"
ABSORB_SUMMARY = MARKER + "：发布交接按新清单核对迁移、备份和恢复。"
OTHER_SUMMARY = "别群的" + MARKER + "资料，只应在别群被检索。"
KEEP_UID, ABSORB_UID, OTHER_UID = "r8-u-keep", "r8-u-absorb", "r8-u-other"
RUN_AGENT = "run-r8-governance-chain"
RUN_RECORD = "run-r8-linked-record"

CLASS_DEF = {
    "schema_version": 1,
    "name": "发布交接核验",
    "aliases": ["交接核验"],
    "definition": "发布前后核对交接清单、迁移、备份与回滚步骤",
    "include_when": "发布交接核对",
    "exclude_when": "日常闲聊",
    "positive_examples": ["发布前需要核对哪些交接步骤？"],
    "negative_examples": ["今晚吃什么？"],
    "retrieval_terms": ["交接", "回滚"],
    "match": {
        "kinds": ["entity"], "domains": ["研发"], "categories": [],
        "any": ["交接"], "all": [], "none": ["别群"],
        "include_refs": [], "exclude_ids": [],
    },
}
REVIEW = {
    "confirmed": True,
    "positive_example": "发布前需要核对哪些交接清单？",
    "negative_example": "今晚谁值班？",
}


class _TurnClock:
    def __init__(self):
        self.n = 0

    def __call__(self):
        self.n += 1
        return self.n / 1000.0


class _DeterministicTurnCall:
    """只替身两次模型调用；规划文本与主回复文本固定，不运行或评价模型质量。"""

    def __init__(self, plans, reply_text):
        self.plans = list(plans)
        self.reply_text = str(reply_text)
        self.requests = []
        self.router_inputs = []
        self.reply_requests = []

    def __call__(self, request):
        self.requests.append(request)
        if request.purpose == "router":
            count = sum(1 for item in self.requests if item.purpose == "router")
            idx = min(count - 1, len(self.plans) - 1)
            self.router_inputs.append(tuple(dict(message) for message in request.messages))
            plan = self.plans[idx]
            text = plan if isinstance(plan, str) else json.dumps(plan, ensure_ascii=False)
            return CompletionResult(
                text=text,
                usage=Usage(provider="fake", model_id="fake-1", prompt_tokens=100,
                            completion_tokens=30, total_tokens=130, latency_ms=2),
                spec=request.spec,
            )
        if request.purpose == "reply":
            self.reply_requests.append(request)
            return CompletionResult(
                text=self.reply_text,
                usage=Usage(provider="fake", model_id="fake-1", prompt_tokens=200,
                            completion_tokens=20, total_tokens=220, latency_ms=3),
                spec=request.spec,
            )
        raise AssertionError("unexpected purpose " + str(request.purpose))


class _ExternalSearchTrap:
    """若本轮错误尝试外发搜索，记录并直接失败，绝不访问网络。"""

    def __init__(self):
        self.calls = []
        self.authorizations = []

    def authorize(self, query, material=None):
        self.authorizations.append((query, material))
        raise AssertionError("外部搜索授权不应发生")

    def __call__(self, query, *, timeout_ms=None, guard=None, material=None):
        self.calls.append((query, timeout_ms))
        raise AssertionError("外部搜索传输不应发生")


def _turn_cfg(group_scope_id):
    return {
        "app": {"config_version": 3, "timezone": "Asia/Shanghai"},
        "bot": {"shadow_mode": True, "send_enabled": False, "reply_names": ["示例助手"],
                "require_mention": True},
        "router": {"max_input_tokens": 12000, "recent_message_count": 8,
                   "recent_message_budget_tokens": 5000, "catalog_max_chars": 800,
                   "speaker_card_max_chars": 150},
        "context": {"max_images_per_turn": 3},
        "llm": {"providers": [{"provider": "fake", "model_id": "fake-1",
                              "context_window": 100000, "max_output_tokens": 4096,
                              "timeout_s": 1}], "failover_order": ["fake"]},
        "reply": {"max_chars": 400, "max_segments": 6},
        "web_search": {"enabled": True, "mode": "public_policy",
                       "approved_queries": {str(int(group_scope_id)): []},
                       "max_calls": 1, "timeout_ms": 3000},
    }


def _turn_plan(class_id, version, noise):
    return {
        "intent": "work_lookup",
        "standalone_query": "turncheck" + noise + " provide deterministic confirmation " + noise,
        "target_types": ["entity"],
        "filters": {},
        "need_web": False,
        "reason_code": "needs_handoff",
        "needs": [{
            "key": "n1", "subject": "turncheck" + noise,
            "question": "provide deterministic confirmation " + noise,
            "sources": ["entity"], "edition": None, "exclude_collections": [],
            "class_refs": [{"class_id": int(class_id), "version": int(version)}],
        }],
    }


def _message(env, uid, scope_id, content, ts_ms):
    env.conn.execute(
        "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) "
        "VALUES(?,?,?,?, 'text', ?, ?, ?)",
        (uid, scope_id, "wxid_" + uid, "合成群友", content, int(ts_ms), TS),
    )


def _entity(env, scope_id, name, summary, domain="研发"):
    cur = env.conn.execute(
        "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) "
        "VALUES('entity',?, 'active',1,?,?)",
        (scope_id, TS, TS),
    )
    oid = int(cur.lastrowid)
    env.conn.execute(
        "INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary,detail) "
        "VALUES(?,?,?,?,?,?,?)",
        (oid, scope_id, name, "procedure", domain, summary, ""),
    )
    return oid


def _source(env, object_id, uid, role="evidence", order=0):
    env.conn.execute(
        "INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,created_at) "
        "VALUES(?,?,?,?,?)",
        (int(object_id), uid, role, int(order), TS),
    )


def _rows(conn, sql, params=()):
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


class ReworkGovernanceChain(unittest.TestCase):
    def test_agent_chain_through_human_approval_recall_and_compensation(self):
        with reorg_fixtures._env() as env:
            # 同一授权账号同时绑定本群和另一已授权群，跨群拒绝不是靠“账号未授权”制造。
            env.conn.execute(
                "INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) "
                "VALUES(?,?,'active',1,?)",
                (env.acct, env.other, TS),
            )
            other_scope = resolve_scope_set(env.gid, env.acct, env.other)

            _message(env, KEEP_UID, env.group, "发布交接基础流程：届时核对回滚与备份清单。", 1000)
            _message(env, ABSORB_UID, env.group, "发布交接新增要求：按新清单核对迁移、备份和恢复。", 2000)
            _message(env, OTHER_UID, env.other, "别群原始消息，只属于别群。", 3000)
            keep = _entity(env, env.group, KEEP_NAME, KEEP_SUMMARY)
            absorb = _entity(env, env.group, ABSORB_NAME, ABSORB_SUMMARY)
            foreign = _entity(env, env.other, "别群交接资料", OTHER_SUMMARY, domain="行政")
            _source(env, keep, KEEP_UID, order=0)
            _source(env, absorb, ABSORB_UID, order=0)
            env.conn.execute(
                "INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                ("交接补充蓝鲸", absorb, env.group, "exact", TS, TS),
            )
            reorg_fixtures._index_objects(env)

            messages_before = _rows(env.conn, "SELECT * FROM messages ORDER BY msg_uid")
            sources_before = _rows(
                env.conn,
                "SELECT object_id,msg_uid,source_role,source_order,sharing_approved,approved_by,approved_at,created_at "
                "FROM object_sources ORDER BY object_id,msg_uid,source_role",
            )
            aliases_before = _rows(
                env.conn,
                "SELECT id,alias,target_object_id,scope_id,match_mode,version,created_at,updated_at "
                "FROM aliases ORDER BY id",
            )
            original_objects = _rows(
                env.conn,
                "SELECT id,object_type,scope_id,status,version FROM objects WHERE id IN (?,?) ORDER BY id",
                (keep, absorb),
            )

            def recall_ids(question, *, scope=None, room=None):
                plan = SearchPlan(intent="local", standalone_query=question)
                result = run_recall(
                    RecallRequest(plan, scope or env.scope, room or env.group),
                    world=env.conn, index=env.index,
                )
                self.assertFalse(result.notes.get("channel_error"), result.notes)
                self.assertFalse(result.notes.get("source_check_error"), result.notes)
                ids = set()
                for candidate in result.candidates:
                    if candidate.object_id and str(candidate.object_id).isdigit():
                        ids.add(int(candidate.object_id))
                    provenance = candidate.provenance or {}
                    if (provenance.get("parent_type") == "object"
                            and str(provenance.get("parent_id", "")).isdigit()):
                        ids.add(int(provenance["parent_id"]))
                return ids

            def run_real_turn(turn_key, plans, reply_text):
                script = _DeterministicTurnCall(plans, reply_text)
                trap = _ExternalSearchTrap()
                trigger_uid = "r8-turn-" + str(turn_key)
                trigger = {
                    "msg_uid": trigger_uid, "group_scope_id": env.group,
                    "content": "@示例助手 请按已发布交接核验资料，确认本轮要核对的要点。",
                    "msg_type": "text", "ts_ms": NOW_MS,
                    "sender_wxid": "wxid_r8_asker", "sender_name": "合成提问人",
                }
                deps = turnmod.TurnDeps(
                    world=env.conn, index=env.index, cfg=_turn_cfg(env.group), call=script,
                    recall=None, clock=_TurnClock(), account_scope_id=env.acct,
                    persona="你是合成群友替身，只按本轮提供的资料简短回复。",
                    web_search=trap,
                )
                result = turnmod.run_turn(
                    turnmod.TurnRequest(message=trigger, is_group=True, recent_uids=frozenset(),
                                        now_ms=NOW_MS),
                    deps=deps,
                )
                return result, script, trap

            # 未批准前普通检索只命中吸收对象；别群资料不进入本群检索。
            self.assertEqual(recall_ids(MARKER), {absorb})
            self.assertEqual(recall_ids(MARKER, scope=other_scope, room=env.other), {foreign})

            tool = agent_fixtures._tool
            first_script = [
                tool("read_messages", msg_uids=[KEEP_UID, ABSORB_UID], max_chars=300),
                agent_fixtures._run_program(["m1", "m2"], purpose="核对本批交接可见材料指纹"),
                tool("propose_classification", definition=CLASS_DEF,
                     rationale="把发布交接核验做成正式候选分类", evidence_msg_uids=[KEEP_UID, ABSORB_UID]),
                tool("propose_field_template", definition=copy.deepcopy(agent_fixtures.TEMPLATE_DEF),
                     rationale="用受审模板记录交接负责人、核对状态和关联流程", evidence_msg_uids=[KEEP_UID]),
                # 负向注入：本群人工运行不能拿别群消息作证据，也不得因此新建提案。
                tool("propose_field_template", definition={**copy.deepcopy(agent_fixtures.TEMPLATE_DEF), "name": "别群证据模板"},
                     rationale="尝试跨群引用应被拒绝", evidence_msg_uids=[OTHER_UID]),
                tool("get_object_detail", object_id=keep),
                tool("get_object_detail", object_id=absorb),
                tool("propose_reorganization", title="合并重复发布交接流程",
                     rationale="保留主流程并吸收补充卡的新核验摘要",
                     merge={"retain": keep, "absorb": absorb},
                     destinations={"fields": {"canonical_name": "retain", "summary": "absorb"}},
                     questions=[MARKER, "迁移备份恢复新清单"]),
                agent_fixtures._done("交叉材料核对完毕，草案已形成，等待人工处理"),
            ]
            first_llm = agent_fixtures.FakeLLM(first_script)
            first = agent.run(
                env.conn, scope_set=env.scope, trigger="manual", group_scope_id=env.group,
                time_range=(500, 5000), llm=first_llm, run_id=RUN_AGENT, now_ms=NOW_MS,
                task_description="R8 单文件治理全链演练", index=env.index,
            )
            self.assertEqual(first.status, "completed", (first.reason, first.steps))
            self.assertEqual(
                [s.get("tool_name") or s["phase"] for s in first.steps],
                ["read_messages", "run_program", "propose_classification", "propose_field_template",
                 "propose_field_template", "get_object_detail", "get_object_detail",
                 "propose_reorganization", "done"],
            )
            self.assertEqual([s["ok"] for s in first.steps[:8]],
                             [True, True, True, True, False, True, True, True])
            self.assertEqual(first.steps[4]["code"], "evidence_missing")
            self.assertIn("run_program", first_llm.calls[0][0]["content"])
            self.assertIn("propose_reorganization", first_llm.calls[0][0]["content"])
            program_step = first.steps[1]
            self.assertEqual(program_step["tool_name"], "run_program")
            self.assertEqual(program_step["code"], "")

            receipts = ProgramReceiptStore(env.path).records(env.bucket, agent_programs.job_id_for_run(RUN_AGENT))
            self.assertEqual([(r["program"], r["state"]) for r in receipts], [("content.fingerprint", "completed")])

            pending_template = _rows(env.conn, "SELECT * FROM proposals")
            self.assertEqual(len(pending_template), 1)
            tpid = int(pending_template[0]["id"])
            self.assertEqual(first.proposal_ids, [tpid], "只有模板草案进入正式提案表；分类是工作稿，重组是工作区草稿")
            self.assertEqual((pending_template[0]["action_type"], pending_template[0]["review_status"], pending_template[0]["run_id"]),
                             ("publish_field_template", "pending", RUN_AGENT))
            with self.subTest("模板提案保留已校验证据"):
                self.assertEqual(
                    [r["msg_uid"] for r in _rows(env.conn, "SELECT msg_uid FROM proposal_evidence WHERE proposal_id=? ORDER BY msg_uid", (tpid,))],
                    [KEEP_UID],
                )

            drafts = classification_tools.list_drafts(str(env.path), env.scope)
            self.assertEqual(len(drafts), 1)
            draft = drafts[0]
            cdraft = draft["draft_id"]
            self.assertEqual((draft["kind"], draft["status"], draft["run_id"], draft["target_class_id"]),
                             ("publish", "draft", RUN_AGENT, None))
            self.assertEqual(draft["evidence_msg_uids"], [KEEP_UID, ABSORB_UID])
            self.assertEqual(classification_tools.list_drafts(str(env.path), other_scope), [])
            self.assertIsNone(classification_tools.get_draft(str(env.path), other_scope, cdraft))

            reorg_drafts = _rows(env.conn, "SELECT * FROM reorg_changesets")
            self.assertEqual(len(reorg_drafts), 1)
            rdraft = reorg_drafts[0]
            rdraft_id = int(rdraft["id"])
            self.assertEqual((rdraft["status"], rdraft["revision"], rdraft["created_by"], rdraft["proposal_id"]),
                             ("draft", 1, RUN_AGENT, None))
            saved_preview = json.loads(rdraft["preview_json"])
            self.assertIs(saved_preview["ready"], True, saved_preview.get("blocking"))
            self.assertEqual(saved_preview["trial"]["executed"], True, saved_preview.get("trial"))
            self.assertEqual(saved_preview["trial"]["status"], "benefited", saved_preview.get("trial"))

            # 所有模型动作之后、任何人工批准之前：正式知识/模板/记录/分类/审计均未写入。
            self.assertEqual(_rows(env.conn, "SELECT id,object_type,scope_id,status,version FROM objects WHERE id IN (?,?) ORDER BY id", (keep, absorb)),
                             original_objects)
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM field_templates").fetchone()[0], 0)
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM records").fetchone()[0], 0)
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM semantic_classes").fetchone()[0], 0)
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0], 0)
            self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM outbox_events").fetchone()[0], 0)
            self.assertEqual(_rows(env.conn, "SELECT * FROM messages ORDER BY msg_uid"), messages_before)

            cfg_raw = {
                "app": {"name": "r8-governance-chain", "environment": "test", "timezone": "Asia/Shanghai"},
                "paths": {"world_db": str(env.path), "index_db": str(env.path.parent / "index.db")},
                "admin": {"host": "127.0.0.1", "port": PORT, "access_token": "", "allowed_origins": [BASE]},
            }
            cfg = Config(raw=cfg_raw, sources=(), base_dir=env.path.parent)
            app = create_app(cfg, policy=AdminSecurityPolicy.from_config(cfg))
            client = TestClient(app, base_url=BASE)
            try:
                self.assertEqual(client.get("/views").status_code, 200)
                csrf = client.cookies.get(CSRF_COOKIE)
                self.assertTrue(csrf)

                def post(path, body):
                    return client.post(path, json=body, headers={
                        "Origin": BASE, CSRF_HEADER: csrf, "Accept": "application/json",
                    })

                def views(action, **body):
                    return post("/api/views/" + action, {"account": env.acct, "room": env.group, **body})

                def reorg_api(action, **body):
                    return post("/api/reorg/" + action, {"account": env.acct, "room": env.group, **body})

                def records_api(action, **body):
                    return post("/api/records/" + action, {"account": env.acct, "room": env.group, **body})

                def approve(pid, note="人工核对后批准"):
                    page = client.get("/inbox/" + str(pid))
                    self.assertEqual(page.status_code, 200, page.text[-800:])
                    response = post("/inbox/" + str(pid) + "/approve", {"note": note})
                    self.assertEqual(response.status_code, 200, response.text)
                    return response.json()

                # 真实分类 API 从治理工作稿读取：先只读预览重组前影响，不合入或写入正式分类。
                cat = views("classification_catalog")
                self.assertEqual(cat.status_code, 200, cat.text)
                catalog = cat.json()
                self.assertTrue(catalog["schema_ready"])
                self.assertEqual(catalog["classes"], [])
                self.assertEqual((catalog["settings"]["epoch"], catalog["settings"]["enabled"]), (0, False))
                self.assertIn(cdraft, [item["draft_id"] for item in catalog["drafts"]])
                outside = post("/api/views/classification_catalog", {"account": env.acct, "room": env.other}).json()
                self.assertEqual((outside["classes"], outside["drafts"]), ([], []))
                cross_preview = post("/api/views/classification_preview", {
                    "account": env.acct, "room": env.other, "draft_id": cdraft,
                })
                self.assertEqual(cross_preview.status_code, 404, cross_preview.text)

                pre = views("classification_preview", draft_id=cdraft)
                self.assertEqual(pre.status_code, 200, pre.text)
                preview_before = pre.json()
                self.assertEqual(preview_before["impact"]["total"], 2)
                self.assertEqual({int(m["object_id"]) for m in preview_before["impact"]["sample"]},
                                 {keep, absorb})
                self.assertEqual(preview_before["source"], {"draft_id": cdraft})

                # 真实工作区 API 接收治理草案；跨群授权会话既不能读也不能送审别群草稿。
                cross_get = post("/api/reorg/get", {"account": env.acct, "room": env.other, "changeset_id": rdraft_id})
                self.assertIn(cross_get.status_code, (403, 404), cross_get.text)
                cross_submit = post("/api/reorg/submit_draft", {
                    "account": env.acct, "room": env.other, "draft_id": rdraft_id, "expected_revision": 1,
                })
                self.assertIn(cross_submit.status_code, (403, 404), cross_submit.text)
                self.assertEqual(env.conn.execute("SELECT status FROM reorg_changesets WHERE id=?", (rdraft_id,)).fetchone()[0], "draft")

                submitted = reorg_api("submit_draft", draft_id=rdraft_id, expected_revision=1)
                self.assertEqual(submitted.status_code, 200, submitted.text)
                sub = submitted.json()
                self.assertTrue(sub.get("created"), sub)
                reorg_pid = int(sub["proposal_id"])
                applied_cs = int(sub["changeset_id"])
                self.assertNotEqual(applied_cs, rdraft_id)
                self.assertEqual(sub.get("review_status"), "pending")
                self.assertEqual(_rows(env.conn, "SELECT status,proposal_id FROM reorg_changesets WHERE id=?", (applied_cs,)),
                                 [{"status": "pending", "proposal_id": reorg_pid}])
                # 尚未人工批准：虽然待审提案已创建，正式对象/索引均保持原样。
                self.assertEqual(_rows(env.conn, "SELECT id,object_type,scope_id,status,version FROM objects WHERE id IN (?,?) ORDER BY id", (keep, absorb)),
                                 original_objects)
                self.assertEqual(recall_ids(MARKER), {absorb})
                self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0], 0)

                # 真实 /inbox 人工批准重组：由批准入口自动同步索引，不额外调用同步函数。
                approved_reorg = approve(reorg_pid, "人工核对合并影响后批准")
                self.assertTrue(approved_reorg["ok"], approved_reorg)
                self.assertEqual(approved_reorg.get("outcome"), "success", approved_reorg)
                self.assertEqual(approved_reorg.get("changeset_id"), applied_cs, approved_reorg)
                self.assertEqual((approved_reorg.get("sync") or {}).get("status"), "synced", approved_reorg)
                self.assertEqual(approved_reorg.get("sync_status"), "synced", approved_reorg)
                kept_after = _rows(env.conn, "SELECT canonical_name,summary FROM entities WHERE object_id=?", (keep,))
                self.assertEqual(kept_after, [{"canonical_name": KEEP_NAME, "summary": ABSORB_SUMMARY}])
                gone_after = _rows(env.conn, "SELECT id,status,version FROM objects WHERE id=?", (absorb,))
                self.assertEqual(gone_after, [{"id": absorb, "status": "archived", "version": 2}])
                self.assertEqual(recall_ids(MARKER), {keep}, "归档吸收对象不得在普通检索中复活")
                self.assertEqual(recall_ids(MARKER, scope=other_scope, room=env.other), {foreign})
                moved_sources = _rows(env.conn, "SELECT object_id,msg_uid,source_role FROM object_sources WHERE msg_uid IN (?,?) ORDER BY msg_uid,source_role", (KEEP_UID, ABSORB_UID))
                self.assertEqual(moved_sources, [
                    {"object_id": keep, "msg_uid": ABSORB_UID, "source_role": "evidence"},
                    {"object_id": keep, "msg_uid": KEEP_UID, "source_role": "evidence"},
                ])
                alias_rows = _rows(env.conn, "SELECT id,alias,target_object_id,scope_id FROM aliases ORDER BY id")
                self.assertEqual([(r["alias"], r["target_object_id"], r["scope_id"]) for r in alias_rows],
                                 [("交接补充蓝鲸", keep, env.group)])
                self.assertEqual(_rows(env.index, "SELECT parent_id FROM chunks WHERE parent_type='object' AND parent_id=?", (str(absorb),)), [])
                keep_chunks = _rows(env.index, "SELECT source_version FROM chunks WHERE parent_type='object' AND parent_id=?", (str(keep),))
                self.assertTrue(keep_chunks)
                self.assertTrue(all(int(c["source_version"]) == 2 for c in keep_chunks))
                self.assertEqual(env.index.execute("SELECT COUNT(*) FROM fts_chunks f JOIN chunks c ON c.chunk_id=f.rowid WHERE c.parent_id=?", (str(absorb),)).fetchone()[0], 0)
                event_rows = _rows(env.conn, "SELECT aggregate_id,event_type FROM outbox_events WHERE aggregate_type='object' AND aggregate_id IN (?,?) ORDER BY seq", (str(keep), str(absorb)))
                self.assertIn({"aggregate_id": str(keep), "event_type": "upsert"}, event_rows)
                self.assertIn({"aggregate_id": str(absorb), "event_type": "archive"}, event_rows)
                audit_reorg = _rows(env.conn, "SELECT target_object_id,action,actor_type,proposal_id FROM audit_logs WHERE proposal_id=? ORDER BY id", (reorg_pid,))
                self.assertTrue(audit_reorg, "重组批准必须写正式审计")
                self.assertTrue(all(r["actor_type"] == "owner" and r["proposal_id"] == reorg_pid for r in audit_reorg), audit_reorg)
                self.assertTrue({keep, absorb}.issubset({int(r["target_object_id"]) for r in audit_reorg}), audit_reorg)
                audit_first = _rows(env.conn, "SELECT * FROM audit_logs ORDER BY id")
                self.assertEqual(_rows(env.conn, "SELECT * FROM messages ORDER BY msg_uid"), messages_before)
                # 模板仍待审时无正式模板。真实 inbox 批准模板后，关联的第二次治理 run 才能用该版本。
                self.assertEqual(templates.list_templates(env.conn, env.acct, env.group), [])
                approved_template = approve(tpid, "人工核对字段模板后批准")
                self.assertTrue(approved_template["ok"], approved_template)
                self.assertEqual(approved_template.get("outcome"), "success", approved_template)
                self.assertEqual((approved_template["detail"]["template_id"], approved_template["detail"]["version"]), (1, 1))
                self.assertEqual(approved_template["flash"]["title"], "字段模板已发布")
                template = templates.get_template(env.conn, 1, env.acct, env.group)
                self.assertEqual((template["head_version"], template["status"]), (1, "active"))
                self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM records").fetchone()[0], 0)

                record_title = "12月21日发布交接记录"
                record_values = {"owner": "值班员甲", "verified": True, "status": "已核对"}
                second_script = [
                    tool("read_field_templates", template_id=1),
                    tool("read_records"),
                    tool("propose_record", mode="create", template_id=1, template_version=1,
                         title=record_title, summary="按已批准模板登记合成交接记录",
                         values=record_values, rationale="登记本轮交接核验结果", evidence_msg_uids=[KEEP_UID]),
                    tool("propose_record", mode="create", template_id=1, template_version=1,
                         title="跨群证据记录", summary="应拒绝", values=record_values,
                         rationale="尝试跨群证据", evidence_msg_uids=[OTHER_UID]),
                    agent_fixtures._done("记录草案等待人工批准"),
                ]
                second_llm = agent_fixtures.FakeLLM(second_script)
                second = agent.run(
                    env.conn, scope_set=env.scope, trigger="manual", group_scope_id=env.group,
                    time_range=(500, 5000), llm=second_llm, run_id=RUN_RECORD, now_ms=NOW_MS,
                    task_description="R8 模板批准后的关联治理记录 run", index=env.index,
                )
                self.assertEqual(second.status, "completed", (second.reason, second.steps))
                self.assertEqual(
                    [s.get("tool_name") or s["phase"] for s in second.steps],
                    ["read_field_templates", "read_records", "propose_record", "propose_record", "done"],
                )
                self.assertEqual([s["ok"] for s in second.steps[:4]], [True, True, True, False])
                self.assertEqual(second.steps[3]["code"], "evidence_missing")
                self.assertEqual(len(second.proposal_ids), 1)
                rpid = int(second.proposal_ids[0])
                rprop = _rows(env.conn, "SELECT id,action_type,review_status,run_id FROM proposals WHERE id=?", (rpid,))
                self.assertEqual(rprop, [{"id": rpid, "action_type": "create_object", "review_status": "pending", "run_id": RUN_RECORD}])
                linked_run = _rows(env.conn, "SELECT run_id,status FROM curator_runs WHERE run_id=?", (RUN_RECORD,))
                self.assertEqual(linked_run, [{"run_id": RUN_RECORD, "status": "completed"}])
                self.assertEqual(
                    [r["msg_uid"] for r in _rows(env.conn, "SELECT msg_uid FROM proposal_evidence WHERE proposal_id=? ORDER BY msg_uid", (rpid,))],
                    [KEEP_UID],
                )
                # 模板已批准，但记录提案尚未获批：正式记录与审计保持零新增。
                self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM records").fetchone()[0], 0)
                self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM objects WHERE object_type='record'").fetchone()[0], 0)
                empty_records = record_tools.call_tool(env.conn, "read_records", {}, scope_set=env.scope)
                self.assertTrue(empty_records["ok"], empty_records)
                self.assertEqual(empty_records["data"]["records"], [])
                audit_before_record = _rows(env.conn, "SELECT * FROM audit_logs ORDER BY id")
                self.assertTrue(all(int(r["proposal_id"]) != rpid for r in audit_before_record))

                approved_record = approve(rpid, "人工核对记录值与来源后批准")
                self.assertTrue(approved_record["ok"], approved_record)
                self.assertEqual(approved_record.get("outcome"), "success", approved_record)
                rid = int(approved_record["object_id"])
                self.assertEqual(_rows(env.conn, "SELECT id,object_type,scope_id,status,version FROM objects WHERE id=?", (rid,)),
                                 [{"id": rid, "object_type": "record", "scope_id": env.group, "status": "active", "version": 1}])
                self.assertEqual(_rows(env.conn, "SELECT object_id,template_id,template_version,title FROM records"),
                                 [{"object_id": rid, "template_id": 1, "template_version": 1, "title": record_title}])
                rec_catalog = records_api("catalog")
                self.assertEqual(rec_catalog.status_code, 200, rec_catalog.text)
                self.assertIn(rid, [int(r["id"]) for r in rec_catalog.json()["records"]])
                rec_api = records_api("record_get", record_id=rid)
                self.assertEqual(rec_api.status_code, 200, rec_api.text)
                self.assertEqual(rec_api.json()["values"], record_values)
                read_back = record_tools.call_tool(env.conn, "read_records", {"record_id": rid}, scope_set=env.scope)
                self.assertTrue(read_back["ok"], read_back)
                self.assertEqual(read_back["data"]["records"][0]["values"], record_values)
                audit_record = _rows(env.conn, "SELECT target_object_id,action,actor_type,proposal_id FROM audit_logs WHERE proposal_id=?", (rpid,))
                self.assertEqual(audit_record, [{"target_object_id": rid, "action": "create_object", "actor_type": "owner", "proposal_id": rpid}])
                self.assertEqual(_rows(env.conn, "SELECT * FROM audit_logs ORDER BY id")[:len(audit_before_record)], audit_before_record)

                # 跨群：同一授权账号切到另一群，经 HTTP 与真实记录工具都读不到本群记录或证据。
                self.assertEqual(record_tools.call_tool(env.conn, "read_records", {"record_id": rid}, scope_set=other_scope)["code"], "not_found")
                cross_record = post("/api/records/record_get", {"account": env.acct, "room": env.other, "record_id": rid})
                self.assertEqual(cross_record.status_code, 404, cross_record.text)
                other_records = post("/api/records/catalog", {"account": env.acct, "room": env.other})
                self.assertEqual(other_records.status_code, 200, other_records.text)
                self.assertEqual(other_records.json()["records"], [])
                # 重组获批后，正式分类重新预览：只命中合并后的保留对象，不含已归档吸收对象。
                fresh = views("classification_preview", draft_id=cdraft)
                self.assertEqual(fresh.status_code, 200, fresh.text)
                pv = fresh.json()
                self.assertEqual(pv["impact"]["total"], 1)
                self.assertEqual([int(m["object_id"]) for m in pv["impact"]["sample"]], [keep])
                self.assertTrue(pv["preview_token"])
                submitted_cls = views(
                    "classification_submit", draft_id=cdraft,
                    preview_token=pv["preview_token"], review=REVIEW,
                )
                self.assertEqual(submitted_cls.status_code, 200, submitted_cls.text)
                csub = submitted_cls.json()
                self.assertTrue(csub.get("created"), csub)
                cpid = int(csub["proposal_id"])
                self.assertEqual(_rows(env.conn, "SELECT action_type,review_status,run_id FROM proposals WHERE id=?", (cpid,)),
                                 [{"action_type": "publish_classification", "review_status": "pending", "run_id": RUN_AGENT}])
                self.assertEqual(env.conn.execute("SELECT COUNT(*) FROM semantic_classes").fetchone()[0], 0)
                self.assertEqual(registry.runtime_snapshot(env.conn, env.acct, env.group)["classes"], [])

                cls_ok = approve(cpid, "人工核对用途正反例与发布影响后批准")
                self.assertTrue(cls_ok["ok"], cls_ok)
                self.assertEqual(cls_ok.get("outcome"), "success", cls_ok)
                self.assertEqual(cls_ok["flash"]["title"], "分类已发布")
                class_id = int(cls_ok["detail"]["class_id"])
                self.assertEqual((cls_ok["detail"]["version"], cls_ok["detail"]["status"], cls_ok["detail"]["enabled"]),
                                 (1, "active", False))
                self.assertEqual(cls_ok["detail"]["epoch"], 1)
                snap = registry.runtime_snapshot(env.conn, env.acct, env.group)
                self.assertEqual((snap["available"], snap["enabled"], snap["epoch"], snap["classes"]),
                                 (True, False, 1, []))
                self.assertEqual(recall_ids(MARKER), {keep}, "分类发布但未启用不改变普通检索")

                on = views("classification_settings", enabled=True, expected_epoch=1, reason="开启分类辅助演练")
                self.assertEqual(on.status_code, 200, on.text)
                self.assertEqual((on.json()["epoch"], on.json()["enabled"]), (2, True))
                snap = registry.runtime_snapshot(env.conn, env.acct, env.group)
                self.assertEqual((snap["enabled"], snap["epoch"]), (True, 2))
                self.assertEqual([(c["class_id"], c["version"]) for c in snap["classes"]], [(class_id, 1)])
                self.assertEqual(recall_ids(MARKER), {keep})

                # 真实 run_turn（启用已批准类 v1）：规划/主回复是确定性替身，L1/L2/L3/L4 为真实实现。
                turn1, call1, trap1 = run_real_turn(
                    "enabled", [_turn_plan(class_id, 1, "alpha")],
                    "固定替身主回复：请按本轮资料逐项核对交接要点。",
                )
                self.assertEqual(turn1.status, "replied",
                                 (turn1.reason_code, turn1.error, turn1.trace.notes if turn1.trace else None))
                self.assertEqual(len([r for r in call1.requests if r.purpose == "router"]), 1)
                self.assertEqual(len(call1.reply_requests), 1)
                l1_visible1 = "\n".join(str(m.get("content") or "") for m in call1.router_inputs[0])
                self.assertIn("[类 " + str(class_id) + " · v1]", l1_visible1)
                info1 = turn1.trace.notes["classification"]
                self.assertEqual((info1["status"], info1["epoch"], info1["enabled"]),
                                 ("auxiliary_found", 2, True), info1)
                self.assertEqual(info1["selected"], [{"class_id": class_id, "version": 1, "need": "n1"}], info1)
                self.assertEqual(info1["base_candidates"], 0, info1)
                self.assertGreaterEqual(info1["aux_added"], 1, info1)
                self.assertTrue(info1["aux_used"], info1)
                self.assertTrue(any(e.get("classification_only") and
                                    e.get("classification_refs") == [{"class_id": class_id, "version": 1}]
                                    for e in info1["evidence"]), info1)
                self.assertGreaterEqual(turn1.candidates, 1, info1)
                hits1 = [item for item in turn1.packet.items if MARKER in item.content]
                self.assertEqual(len(hits1), 1, [item.content for item in turn1.packet.items])
                self.assertEqual(hits1[0].section, "background")
                self.assertIn(ABSORB_SUMMARY, hits1[0].content)
                prov1 = hits1[0].provenance
                self.assertEqual((prov1.get("parent_type"), str(prov1.get("parent_id")), prov1.get("source_version")),
                                 ("object", str(keep), 2))
                self.assertEqual(prov1.get("classification_refs"), [{"class_id": class_id, "version": 1}])
                self.assertIs(prov1.get("classification_only"), True)
                self.assertEqual(prov1.get("recent_sources"), [ABSORB_UID, KEEP_UID])
                integrity1 = prov1["classification_integrity"]
                self.assertEqual((integrity1["object_id"], integrity1["object_type"],
                                  integrity1["object_status"], integrity1["object_version"]),
                                 (keep, "entity", "active", 2))
                self.assertEqual(sorted((s["role"], s["message_ts_ms"]) for s in integrity1["sources"]),
                                 [("evidence", 1000), ("evidence", 2000)])

                reply_req1 = call1.reply_requests[0]
                reply_text1 = "\n".join(str(m.get("content") or "") for m in reply_req1.messages)
                self.assertIn(MARKER, reply_text1)
                self.assertIn(ABSORB_SUMMARY, reply_text1)
                self.assertIn("与原话同源", reply_text1)
                self.assertFalse(hasattr(reply_req1, "tools"))
                self.assertNotIn("tools", getattr(reply_req1, "extra", {}))
                self.assertIs(turn1.trace.notes["l4"]["tools"], False)
                self.assertEqual(turn1.trace.notes["l4"]["purpose"], "reply")
                for forbidden_catalog in ("可用分类目录", "[类 ", "补查词：", CLASS_DEF["definition"]):
                    self.assertNotIn(forbidden_catalog, reply_text1)
                self.assertEqual(trap1.calls, [])
                self.assertEqual(trap1.authorizations, [])
                self.assertEqual((turn1.trace.notes["web"]["requested"], turn1.trace.notes["web"]["calls"],
                                  turn1.trace.notes["web"]["hits"]), (False, 0, 0))

                off = views("classification_settings", enabled=False, expected_epoch=2, reason="关闭分类辅助演练")
                self.assertEqual(off.status_code, 200, off.text)
                self.assertEqual((off.json()["epoch"], off.json()["enabled"]), (3, False))
                snap = registry.runtime_snapshot(env.conn, env.acct, env.group)
                self.assertEqual((snap["enabled"], snap["epoch"], snap["classes"]), (False, 3, []))
                self.assertEqual(recall_ids(MARKER), {keep})
                retire_prev = views("classification_retire_preview", class_id=class_id, expected_head=1, reason="演练停用旧规则")
                self.assertEqual(retire_prev.status_code, 200, retire_prev.text)
                rp = retire_prev.json()
                self.assertEqual(rp["status_change"], {"from": "active", "to": "retired"})
                retire_sub = views(
                    "classification_retire_submit", class_id=class_id, expected_head=1,
                    preview_token=rp["preview_token"], rationale="人工核对后停用",
                )
                self.assertEqual(retire_sub.status_code, 200, retire_sub.text)
                retire_pid = int(retire_sub.json()["proposal_id"])
                self.assertEqual(_rows(env.conn, "SELECT review_status FROM proposals WHERE id=?", (retire_pid,)),
                                 [{"review_status": "pending"}])
                catalog_now = views("classification_catalog").json()
                self.assertEqual([(c["class_id"], c["status"], c["head_version"]) for c in catalog_now["classes"]],
                                 [(class_id, "active", 1)])
                retired = approve(retire_pid, "人工核对停用影响后批准")
                self.assertTrue(retired["ok"], retired)
                self.assertEqual(retired.get("outcome"), "success", retired)
                self.assertEqual((retired["detail"]["status"], retired["detail"]["version"]), ("retired", 2))
                self.assertEqual(retired["detail"]["epoch"], 4)
                self.assertEqual(retired["flash"]["title"], "分类已停用")
                catalog_now = views("classification_catalog").json()
                self.assertEqual((catalog_now["settings"]["epoch"], catalog_now["settings"]["enabled"]), (4, False))
                self.assertEqual([(c["class_id"], c["status"], c["head_version"]) for c in catalog_now["classes"]],
                                 [(class_id, "retired", 2)])
                self.assertEqual(registry.runtime_snapshot(env.conn, env.acct, env.group)["classes"], [])
                self.assertEqual(recall_ids(MARKER), {keep})

                # 停用已批准类后：旧类引用不再展示，也不得产生分类辅助或把旧目录带回主回复。
                turn2, call2, trap2 = run_real_turn(
                    "retired", [_turn_plan(class_id, 1, "retired")],
                    "固定替身主回复：停用后仅依据现有普通材料。",
                )
                self.assertEqual(turn2.status, "replied",
                                 (turn2.reason_code, turn2.error, turn2.trace.notes if turn2.trace else None))
                info2 = turn2.trace.notes["classification"]
                self.assertEqual((info2["status"], info2["enabled"], info2["epoch"]), ("disabled", False, 4), info2)
                self.assertEqual((info2["aux_added"], info2["aux_used"], info2["offered"]), (0, False, []), info2)
                self.assertEqual(turn2.candidates, 0, info2)
                self.assertFalse(info2.get("evidence"), info2)
                l1_visible2 = "\n".join(str(m.get("content") or "") for m in call2.router_inputs[0])
                self.assertNotIn("可用分类目录", l1_visible2)
                self.assertNotIn("[类 " + str(class_id) + " ·", l1_visible2)
                with self.subTest("停用后旧类引用不得仍记为已选"):
                    self.assertEqual(info2["selected"], [], info2)
                with self.subTest("停用后规划不得保留未展示的类引用"):
                    self.assertEqual(turn2.plan.needs[0].class_refs, ())
                with self.subTest("停用后未展示的类引用应记入失效诊断"):
                    self.assertTrue(info2["invalid_refs"], info2)
                    self.assertTrue(all(x["reason"] in ("invalid_class_ref", "version_mismatch")
                                        for x in info2["invalid_refs"]), info2)
                self.assertEqual(len(call2.reply_requests), 1)
                reply_req2 = call2.reply_requests[0]
                reply_text2 = "\n".join(str(m.get("content") or "") for m in reply_req2.messages)
                self.assertNotIn(MARKER, reply_text2)
                self.assertNotIn(ABSORB_SUMMARY, reply_text2)
                self.assertFalse(hasattr(reply_req2, "tools"))
                self.assertIs(turn2.trace.notes["l4"]["tools"], False)
                for forbidden_catalog in ("可用分类目录", "[类 ", "补查词：", CLASS_DEF["definition"]):
                    self.assertNotIn(forbidden_catalog, reply_text2)
                self.assertEqual(trap2.calls, [])
                self.assertEqual(trap2.authorizations, [])
                self.assertEqual((turn2.trace.notes["web"]["requested"], turn2.trace.notes["web"]["calls"],
                                  turn2.trace.notes["web"]["hits"]), (False, 0, 0))

                restore_prev = views("classification_restore_preview", class_id=class_id, source_version=1, expected_head=2)
                self.assertEqual(restore_prev.status_code, 200, restore_prev.text)
                rvp = restore_prev.json()
                self.assertEqual(rvp["status_change"], {"from": "retired", "to": "active"})
                self.assertEqual(rvp["restore_from_version"], 1)
                restore_sub = views(
                    "classification_restore_submit", class_id=class_id, source_version=1, expected_head=2,
                    preview_token=rvp["preview_token"], rationale="人工核对后恢复历史定义",
                    definition=rvp["definition"], review=REVIEW,
                )
                self.assertEqual(restore_sub.status_code, 200, restore_sub.text)
                restore_pid = int(restore_sub.json()["proposal_id"])
                self.assertEqual(_rows(env.conn, "SELECT review_status FROM proposals WHERE id=?", (restore_pid,)),
                                 [{"review_status": "pending"}])
                self.assertEqual([(c["status"], c["head_version"]) for c in views("classification_catalog").json()["classes"]],
                                 [("retired", 2)])
                restored = approve(restore_pid, "人工核对历史定义后批准恢复")
                self.assertTrue(restored["ok"], restored)
                self.assertEqual(restored.get("outcome"), "success", restored)
                self.assertEqual((restored["detail"]["status"], restored["detail"]["version"], restored["detail"]["epoch"]),
                                 ("active", 3, 5))
                self.assertEqual(restored["flash"]["title"], "分类已发布")
                catalog_now = views("classification_catalog").json()
                self.assertEqual((catalog_now["settings"]["epoch"], catalog_now["settings"]["enabled"]), (5, False))
                self.assertEqual([(c["class_id"], c["status"], c["head_version"]) for c in catalog_now["classes"]],
                                 [(class_id, "active", 3)])
                self.assertEqual(registry.runtime_snapshot(env.conn, env.acct, env.group)["classes"], [])

                reenable = views("classification_settings", enabled=True, expected_epoch=5, reason="恢复后重新开启辅助")
                self.assertEqual(reenable.status_code, 200, reenable.text)
                self.assertEqual((reenable.json()["epoch"], reenable.json()["enabled"]), (6, True))
                snap = registry.runtime_snapshot(env.conn, env.acct, env.group)
                self.assertEqual((snap["enabled"], snap["epoch"]), (True, 6))
                self.assertEqual([(c["class_id"], c["version"]) for c in snap["classes"]], [(class_id, 3)])
                self.assertEqual(recall_ids(MARKER), {keep})
                # 补偿批准：由真实工作区生成待审撤销，再走真实 inbox；仍不手工调用同步器。
                audit_before_revert = _rows(env.conn, "SELECT * FROM audit_logs ORDER BY id")
                comp = reorg_api("compensate", changeset_id=applied_cs, rationale="人工核对后补偿撤销合并")
                self.assertEqual(comp.status_code, 200, comp.text)
                comp_data = comp.json()
                rev_pid = int(comp_data["proposal_id"])
                rev_cs = int(comp_data["changeset_id"])
                self.assertNotEqual(rev_pid, reorg_pid)
                self.assertNotEqual(rev_cs, applied_cs)
                self.assertEqual(_rows(env.conn, "SELECT action_type,review_status FROM proposals WHERE id=?", (rev_pid,)),
                                 [{"action_type": "revert_reorganization", "review_status": "pending"}])
                self.assertEqual(_rows(env.conn, "SELECT id,status,version FROM objects WHERE id IN (?,?) ORDER BY id", (keep, absorb)),
                                 [{"id": keep, "status": "active", "version": 2}, {"id": absorb, "status": "archived", "version": 2}])
                self.assertEqual(recall_ids(MARKER), {keep}, "补偿未批准前不得提前回退")
                approved_revert = approve(rev_pid, "人工核对补偿范围后批准撤销")
                self.assertTrue(approved_revert["ok"], approved_revert)
                self.assertEqual(approved_revert.get("outcome"), "success", approved_revert)
                self.assertEqual(approved_revert.get("changeset_id"), rev_cs, approved_revert)
                self.assertEqual((approved_revert.get("sync") or {}).get("status"), "synced", approved_revert)
                self.assertEqual(approved_revert.get("sync_status"), "synced", approved_revert)
                # 补偿后恢复原对象、原来源/别名与原普通检索；归档对象重新生效，保留对象不再冒名吸收内容。
                self.assertEqual(_rows(env.conn, "SELECT id,object_type,scope_id,status,version FROM objects WHERE id IN (?,?) ORDER BY id", (keep, absorb)),
                                 [{"id": keep, "object_type": "entity", "scope_id": env.group, "status": "active", "version": 3},
                                  {"id": absorb, "object_type": "entity", "scope_id": env.group, "status": "active", "version": 3}])
                self.assertEqual(_rows(env.conn, "SELECT object_id,canonical_name,summary FROM entities WHERE object_id IN (?,?) ORDER BY object_id", (keep, absorb)),
                                 [{"object_id": keep, "canonical_name": KEEP_NAME, "summary": KEEP_SUMMARY},
                                  {"object_id": absorb, "canonical_name": ABSORB_NAME, "summary": ABSORB_SUMMARY}])
                self.assertEqual(_rows(env.conn, "SELECT object_id,msg_uid,source_role,source_order,sharing_approved,approved_by,approved_at,created_at FROM object_sources ORDER BY object_id,msg_uid,source_role"),
                                 sources_before)
                self.assertEqual(
                    [(r["id"], r["alias"], r["target_object_id"], r["scope_id"], r["match_mode"])
                     for r in _rows(env.conn, "SELECT id,alias,target_object_id,scope_id,match_mode FROM aliases ORDER BY id")],
                    [(r["id"], r["alias"], r["target_object_id"], r["scope_id"], r["match_mode"]) for r in aliases_before],
                )
                self.assertEqual(recall_ids(MARKER), {absorb}, "补偿批准后普通检索必须恢复原吸收对象")
                self.assertEqual(recall_ids(MARKER, scope=other_scope, room=env.other), {foreign})
                self.assertTrue(all(int(c["source_version"]) == 3 for c in _rows(env.index, "SELECT source_version FROM chunks WHERE parent_type='object' AND parent_id=?", (str(absorb),))))
                keep_final_chunks = _rows(env.index, "SELECT body,source_version FROM chunks WHERE parent_type='object' AND parent_id=?", (str(keep),))
                self.assertTrue(keep_final_chunks)
                self.assertTrue(all(int(c["source_version"]) == 3 and MARKER not in c["body"] for c in keep_final_chunks))
                self.assertGreater(env.index.execute("SELECT COUNT(*) FROM fts_chunks f JOIN chunks c ON c.chunk_id=f.rowid WHERE c.parent_id=?", (str(absorb),)).fetchone()[0], 0)
                audit_after = _rows(env.conn, "SELECT * FROM audit_logs ORDER BY id")
                self.assertEqual(audit_after[:len(audit_before_revert)], audit_before_revert, "既有审计行不得被补偿覆盖或删除")
                revert_audit = _rows(env.conn, "SELECT target_object_id,action,actor_type,proposal_id FROM audit_logs WHERE proposal_id=? ORDER BY id", (rev_pid,))
                self.assertTrue(revert_audit)
                self.assertTrue(all(r["actor_type"] == "owner" and r["proposal_id"] == rev_pid for r in revert_audit), revert_audit)
                self.assertTrue({keep, absorb}.issubset({int(r["target_object_id"]) for r in revert_audit}), revert_audit)
                self.assertEqual(_rows(env.conn, "SELECT id,object_type,status,version FROM objects WHERE id=?", (rid,)),
                                 [{"id": rid, "object_type": "record", "status": "active", "version": 1}])
                self.assertEqual(_rows(env.conn, "SELECT object_id,template_version,title FROM records"),
                                 [{"object_id": rid, "template_version": 1, "title": record_title}])
                final_catalog = records_api("catalog")
                self.assertEqual(final_catalog.status_code, 200, final_catalog.text)
                self.assertIn(rid, [int(r["id"]) for r in final_catalog.json()["records"]])
                self.assertEqual([(r["msg_uid"], r["content"]) for r in _rows(env.conn, "SELECT msg_uid,content FROM messages ORDER BY msg_uid")],
                                 [(ABSORB_UID, "发布交接新增要求：按新清单核对迁移、备份和恢复。"),
                                  (KEEP_UID, "发布交接基础流程：届时核对回滚与备份清单。"),
                                  (OTHER_UID, "别群原始消息，只属于别群。")])
                self.assertEqual(_rows(env.conn, "SELECT * FROM messages ORDER BY msg_uid"), messages_before)
                snap = registry.runtime_snapshot(env.conn, env.acct, env.group)
                self.assertEqual((snap["enabled"], snap["epoch"]), (True, 6))
                self.assertEqual([(c["class_id"], c["version"]) for c in snap["classes"]], [(class_id, 3)])

                # 补偿恢复后：正式类 v3 已重开，真实主回复只应继承恢复后的对象与来源。
                turn3, call3, trap3 = run_real_turn(
                    "restored", [_turn_plan(class_id, 3, "restored")],
                    "固定替身主回复：补偿后按已恢复资料核对。",
                )
                self.assertEqual(turn3.status, "replied",
                                 (turn3.reason_code, turn3.error, turn3.trace.notes if turn3.trace else None))
                info3 = turn3.trace.notes["classification"]
                self.assertEqual((info3["status"], info3["epoch"], info3["enabled"]),
                                 ("auxiliary_found", 6, True), info3)
                self.assertEqual(info3["selected"], [{"class_id": class_id, "version": 3, "need": "n1"}], info3)
                self.assertEqual((info3["base_candidates"], info3["aux_added"], info3["aux_used"]), (0, 2, True), info3)
                self.assertEqual(len(info3["evidence"]), 2, info3)
                self.assertTrue(all(e.get("classification_only") and
                                    e.get("classification_refs") == [{"class_id": class_id, "version": 3}]
                                    for e in info3["evidence"]), info3)
                l1_visible3 = "\n".join(str(m.get("content") or "") for m in call3.router_inputs[0])
                self.assertIn("[类 " + str(class_id) + " · v3]", l1_visible3)
                self.assertNotIn("[类 " + str(class_id) + " · v1]", l1_visible3)

                background3 = [item for item in turn3.packet.items if item.section == "background"]
                by_parent3 = {str(item.provenance.get("parent_id")): item for item in background3
                              if item.provenance.get("classification_only")}
                self.assertEqual(set(by_parent3), {str(keep), str(absorb)},
                                 [(item.content, item.provenance) for item in background3])
                keep_item3, absorb_item3 = by_parent3[str(keep)], by_parent3[str(absorb)]
                self.assertIn(KEEP_SUMMARY, keep_item3.content)
                self.assertNotIn(MARKER, keep_item3.content)
                self.assertIn(ABSORB_SUMMARY, absorb_item3.content)
                self.assertNotIn(KEEP_SUMMARY, absorb_item3.content)
                expected_sources3 = {str(keep): (KEEP_UID, 1000), str(absorb): (ABSORB_UID, 2000)}
                digests3 = set()
                for parent_key, item in by_parent3.items():
                    uid, ts_ms = expected_sources3[parent_key]
                    expected_parent = keep if parent_key == str(keep) else absorb
                    prov = item.provenance
                    self.assertEqual((prov.get("parent_type"), str(prov.get("parent_id")), prov.get("source_version")),
                                     ("object", parent_key, 3))
                    self.assertEqual(prov.get("classification_refs"), [{"class_id": class_id, "version": 3}])
                    self.assertIs(prov.get("classification_only"), True)
                    self.assertEqual(prov.get("recent_sources"), [uid])
                    integrity = prov["classification_integrity"]
                    self.assertEqual((integrity["object_id"], integrity["object_status"], integrity["object_version"]),
                                     (expected_parent, "active", 3))
                    self.assertEqual(len(integrity["sources"]), 1, integrity)
                    source = integrity["sources"][0]
                    self.assertEqual((source["role"], source["message_ts_ms"]), ("evidence", ts_ms))
                    self.assertTrue(source["source_digest"])
                    digests3.add(source["source_digest"])
                self.assertEqual(len(digests3), 2, "恢复后的两个对象必须各自绑定自己的原来源")

                self.assertEqual(len(call3.reply_requests), 1)
                reply_req3 = call3.reply_requests[0]
                reply_text3 = "\n".join(str(m.get("content") or "") for m in reply_req3.messages)
                self.assertIn(KEEP_SUMMARY, reply_text3)
                self.assertIn(ABSORB_SUMMARY, reply_text3)
                self.assertIn("与原话同源", reply_text3)
                self.assertFalse(hasattr(reply_req3, "tools"))
                self.assertNotIn("tools", getattr(reply_req3, "extra", {}))
                self.assertIs(turn3.trace.notes["l4"]["tools"], False)
                self.assertEqual(turn3.trace.notes["l4"]["purpose"], "reply")
                for forbidden_catalog in ("可用分类目录", "[类 ", "补查词：", CLASS_DEF["definition"]):
                    self.assertNotIn(forbidden_catalog, reply_text3)
                self.assertEqual(trap3.calls, [])
                self.assertEqual(trap3.authorizations, [])
                self.assertEqual((turn3.trace.notes["web"]["requested"], turn3.trace.notes["web"]["calls"],
                                  turn3.trace.notes["web"]["hits"]), (False, 0, 0))
            finally:
                client.close()


if __name__ == "__main__":
    unittest.main()
