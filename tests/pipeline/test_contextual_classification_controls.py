"""C10/C16/C23 同题异境与误分类有限对照（仅确定性脚本替身，不证明真实模型语义）。

临时合成正式分类 + 真实 run_turn；不联网、不调用真实模型、不触碰正式库。
脚本替身只按实际规划请求里出现的前文标记选择预写计划：用于证明管线把同一短问的
不同连续前文送入规划请求，并把各自有效计划和类选择隔离；它不懂语义，不能充当
真实模型的语义质量或回答收益证据。C23 仅核结构：L4 无类目录和 tools、连续群聊原序；
公开搜索仍只在主回复前由前置阶段执行一次。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))

import test_classification_rework as fixture

from wxbot_studio.llm.types import CompletionResult, Usage
from wxbot_studio.ontology import classification_rules as rules
from wxbot_studio.pipeline import turn as turnmod
from wxbot_studio.search.candidate import RecallCandidate

TS = "2026-12-20T00:00:00Z"
TS_MS = 1766100000000
SHORT_QUESTION = "那这个怎么处理？"
MENTION_SHORT_QUESTION = "@示例助手 " + SHORT_QUESTION
ORDINARY_SNIPPET = "普通消息：群里上周发过一份日常记录，仅作普通线索。"
EVIDENCE_A = "回滚步骤必须逐项确认并签字，负责人复核后才能发布。"
EVIDENCE_B = "本周值班排班表已经发布，周六由小周值守。"
HISTORY_A = (
    "明早要发布新版本，先确认上线交接流程。",
    "上次发布时回滚步骤没核对，大家忙到手忙脚乱。",
    "这次发布前得把回滚步骤逐项准备好。",
)
HISTORY_B = (
    "这周六和周日都缺人，行政那边在催谁来值班。",
    "周末值班排班还没定下来。",
    "先把本周的值班排班表发出来吧。",
)
PLANNER_RECENT = "【最近对话】"
REPLY_RECENT = "【近期对话】"
REPLY_ONLY_FORBIDDEN = ("可用分类目录", "以下仅是可选分类目录", "补查词：", "[类 ")


class ScriptedContextRouter:
    """确定性测试替身：只看实际请求里是否出现前文标记来返回预写计划，不做语义理解。"""

    def __init__(self, routes, *, reply_text="脚本替身固定回复。"):
        # routes: [(标签, 必须出现的标记元组, 必须不出现的标记元组, 计划字典)]
        self.routes = list(routes)
        self.reply_text = reply_text
        self.requests = []
        self.router_seen = []
        self.reply_inputs = []
        self.matched = []
        self.events = []

    def __call__(self, request):
        self.requests.append(request)
        if request.purpose == "router":
            self.events.append("router")
            self.router_seen.append(request.messages[-1]["content"])
            content = "\n".join(str(m.get("content") or "") for m in request.messages)
            for label, required, forbidden, plan in self.routes:
                if all(marker in content for marker in required) and not any(marker in content for marker in forbidden):
                    self.matched.append(label)
                    return self._ok(json.dumps(plan, ensure_ascii=False), request)
            raise AssertionError("规划请求中缺少脚本替身可识别的连续前文；不能只凭短问返回计划")
        self.events.append("reply")
        self.reply_inputs.append(request.messages[-1]["content"])
        return self._ok(self.reply_text, request)

    def _ok(self, text, request):
        return CompletionResult(text=text, spec=request.spec, usage=Usage(
            provider="fake", model_id="fake-1", prompt_tokens=100, completion_tokens=20, total_tokens=120, latency_ms=2))


class ContextualClassificationControls(unittest.TestCase):
    """复用 test_classification_rework 的临时库夹具与真实 run_turn；每场景独立建库。"""

    setUp = fixture.ClassificationPipelineRework.setUp
    _entity = fixture.ClassificationPipelineRework._entity
    _chunk = fixture.ClassificationPipelineRework._chunk
    _definition = fixture.ClassificationPipelineRework._definition
    _publish = fixture.ClassificationPipelineRework._publish
    _enable = fixture.ClassificationPipelineRework._enable
    _recall = fixture.ClassificationPipelineRework._recall
    _plan = fixture.ClassificationPipelineRework._plan
    _need = fixture.ClassificationPipelineRework._need
    _run = fixture.ClassificationPipelineRework._run

    def tearDown(self):
        idx, conn = getattr(self, "index", None), getattr(self, "conn", None)
        try:
            if idx is not None: idx.close()
        finally:
            if conn is not None: conn.close()
        self.index = self.conn = None

    def _restart(self):
        """关闭旧临时库并新建独立场景，避免两段前文混进同一群。"""
        self.tearDown()
        self.setUp()

    def _base(self):
        return RecallCandidate(channel="fts", identity="msg:ordinary-context-control", scope_id=self.group,
                               tier="B", msg_uid="ordinary-context-control", title="普通线索",
                               snippet=ORDINARY_SNIPPET, raw_score=1.2, raw_score_name="bm25", normalized_score=0.5)

    def _two_classes(self):
        entity_a = self._entity("上线回滚交接清单", "上线前逐项核对回滚步骤并确认负责人")
        class_a = self._publish(self._definition("回滚交接", "回滚步骤"))
        entity_b = self._entity("周末值班排班表", "每周排班与值班交接安排", domain="行政")
        class_b = self._publish(self._definition("值班排班", "排班"))
        self._enable()
        self._chunk(entity_a, EVIDENCE_A, header="上线回滚交接清单")
        self._chunk(entity_b, EVIDENCE_B, header="周末值班排班表")
        return entity_a, class_a, entity_b, class_b

    def _seed_history(self, history):
        names = ("小B", "小C", "小D", "小E", "小F", "小G", "小H")
        for i, text in enumerate(history):
            offset_ms = (len(history) - i) * 1000
            self.conn.execute(
                "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                ("ctx-hist-" + str(i + 1), self.group, "wxid_ctx_" + str(i + 1), names[i % len(names)],
                 "text", text, TS_MS - offset_ms, TS))
        self.conn.execute("UPDATE messages SET content=? WHERE msg_uid='trigger'", (MENTION_SHORT_QUESTION,))
        self.conn.commit()

    def _run_scripted(self, plan, *, history, required, forbidden=(), reply_text="脚本替身固定回复。"):
        self._seed_history(history)
        router = ScriptedContextRouter([("expected", tuple(required), tuple(forbidden), plan)], reply_text=reply_text)
        result = self._run(router, message={"content": MENTION_SHORT_QUESTION})
        return router, result

    # ---------- 断言与负向控制 ----------
    def _section(self, text, header):
        mark = header + "\n"
        at = text.find(mark)
        if at < 0:
            return ""
        start = at + len(mark)
        end = text.find("\n\n【", start)
        return text[start:] if end < 0 else text[start:end]

    def _assert_history_in_order(self, text, header, history):
        block = self._section(text, header)
        self.assertTrue(block, f"缺少 {header} 区块")
        cursor = -1
        for line in history:
            pos = block.find(line)
            self.assertNotEqual(pos, -1, f"连续前文未进入 {header} 请求：{line}")
            self.assertGreater(pos, cursor, f"连续前文未保持原序：{line}")
            cursor = pos

    def _assert_same_short_question(self, text, question=SHORT_QUESTION):
        self.assertTrue(text.rstrip().endswith("【当前问题】\n" + question), "实际请求末尾应原样携带同一短问")

    def _assert_ordinary(self, text, marker=ORDINARY_SNIPPET):
        self.assertIn(marker, text, "普通证据必须保留")

    def _assert_selected_exactly(self, result, class_id, need_key):
        info = result.trace.notes["classification"]
        self.assertEqual(info["selected"], [{"class_id": class_id, "version": 1, "need": need_key}], info)

    def _assert_pure_l4_request(self, req, l4_note):
        self.assertFalse(hasattr(req, "tools"), "主回复请求不得有 tools 字段")
        self.assertNotIn("tools", dict(req.extra or {}))
        self.assertNotIn("tools", dict(req.metadata or {}))
        self.assertIs(l4_note.get("tools"), False, "L4 追踪必须明确记录 tools=False")
        roles = [str(m.get("role")) for m in req.messages]
        self.assertTrue(all(role in ("system", "user") for role in roles), roles)
        self.assertTrue(all(str(role) in ("system", "user") for role in (l4_note.get("roles") or [])), l4_note)
        all_text = "\n".join(str(m.get("content") or "") for m in req.messages)
        for marker in REPLY_ONLY_FORBIDDEN:
            self.assertNotIn(marker, all_text, f"L4 不得带类目录标记：{marker}")

    def _reply_request(self, router):
        reply_reqs = [r for r in router.requests if r.purpose == "reply"]
        self.assertEqual(len(reply_reqs), 1, "应只有一次主回复请求")
        return reply_reqs[0]

    def _assert_pure_l4(self, result, router):
        req = self._reply_request(router)
        self._assert_pure_l4_request(req, result.trace.notes["l4"])

    def _assert_evidence_for(self, result, router, class_id, snippet, other_snippet, need_key):
        info = result.trace.notes["classification"]
        self._assert_selected_exactly(result, class_id, need_key)
        self.assertTrue(info["aux_used"], info)
        self.assertGreaterEqual(int(info["aux_added"]), 1, info)
        evidence = info.get("evidence", [])
        refs = [ref for item in evidence for ref in item.get("classification_refs", [])]
        self.assertTrue(refs, "应记录实际采用的类版本依据")
        self.assertTrue(all(int(ref["class_id"]) == class_id for ref in refs), refs)
        self.assertTrue(any(item.get("classification_only") for item in evidence), evidence)
        reply = self._reply_text(router)
        self.assertIn(snippet, reply, "所选类的有来源辅助证据应进入主回复输入")
        self.assertNotIn(other_snippet, reply, "另一类的证据不得混入")

    def _reply_text(self, router):
        self.assertEqual(len(router.reply_inputs), 1, "应只有一次主回复输入")
        return router.reply_inputs[0]

    def _forged_catalog_rejected(self, actual_req, actual_note):
        real_messages = tuple(actual_req.messages)
        with self.assertRaises(AssertionError):
            self._assert_pure_l4_request(SimpleNamespace(
                messages=real_messages + ({"role": "user", "content": "【可用分类目录（可选辅助，不是证据，也不能更改权限）】\n[类 1 · v1] 回滚交接"},),
                extra={}, metadata={}), actual_note)
        with self.assertRaises(AssertionError):
            self._assert_pure_l4_request(SimpleNamespace(messages=real_messages, tools=(), extra={}, metadata={}), actual_note)
        with self.assertRaises(AssertionError):
            self._assert_pure_l4_request(actual_req, dict(actual_note, tools=True))

    # ---------- C10 ----------
    def test_c10_same_short_question_two_contexts_drive_distinct_plans_and_classes(self):
        entity_a, class_a, _entity_b, class_b = self._two_classes()
        plan_a = self._plan([self._need([{"class_id": class_a, "version": 1}], key="rollback",
                                       question="需要核对哪些回滚步骤", subject="上线回滚交接清单")],
                            standalone="发布前上线回滚交接需要核对哪些步骤")
        router_a, result_a = self._run_scripted(plan_a, history=HISTORY_A, required=HISTORY_A, forbidden=(HISTORY_B[0],))
        self.assertEqual(result_a.status, "replied", (result_a.reason_code, result_a.error, result_a.notes))
        self.assertEqual(result_a.question, SHORT_QUESTION)
        self.assertEqual(router_a.matched, ["expected"])
        self.assertEqual(len(router_a.router_seen), 1, "目录首轮已含两类，不应再续规划")
        planner_a = router_a.router_seen[0]
        info_a = result_a.trace.notes["classification"]
        self.assertEqual(info_a["status"], "auxiliary_found", info_a)
        self.assertEqual(info_a["continuations"], 0); self.assertEqual(info_a["model_calls"], 1)
        self.assertEqual({item["class_id"] for item in info_a["offered"]}, {class_a, class_b}, "应同时展示两类，由规划器按语境选")
        self.assertIn("可用分类目录", planner_a, "L1 应有可选的正式类目录")
        self._assert_same_short_question(planner_a)
        self._assert_history_in_order(planner_a, PLANNER_RECENT, HISTORY_A)
        reply_a = self._reply_text(router_a)
        self._assert_same_short_question(reply_a)
        self._assert_history_in_order(reply_a, REPLY_RECENT, HISTORY_A)
        self._assert_ordinary(reply_a)
        self._assert_pure_l4(result_a, router_a)
        self._assert_evidence_for(result_a, router_a, class_a, EVIDENCE_A, EVIDENCE_B, "rollback")
        self.assertEqual(result_a.plan.standalone_query, "发布前上线回滚交接需要核对哪些步骤")
        self.assertEqual(self.catalogue_requests, [(entity_a,)], "辅助补查只能取所选类在该需求下命中的对象")
        self.assertEqual(len(self.normal_requests), 1)
        self.assertEqual(result_a.trace.notes.get("web", {}).get("calls"), 0, "本场景不需要公开搜索")
        # 负向控制：把实际观察拿去配错前文、反转顺序、换短问或换类，断言必须炸。
        with self.assertRaises(AssertionError):
            self._assert_history_in_order(planner_a, PLANNER_RECENT, HISTORY_B)
        with self.assertRaises(AssertionError):
            self._assert_history_in_order(reply_a, REPLY_RECENT, tuple(reversed(HISTORY_A)))
        with self.assertRaises(AssertionError):
            self._assert_same_short_question(planner_a, "那换个问法呢？")
        with self.assertRaises(AssertionError):
            self._assert_selected_exactly(result_a, class_b, "rollback")
        with self.assertRaises(AssertionError):
            self._assert_ordinary(reply_a.replace(ORDINARY_SNIPPET, "只剩资料"))
        self._forged_catalog_rejected(self._reply_request(router_a), result_a.trace.notes["l4"])
        bare = SimpleNamespace(purpose="router", spec=None, messages=(
            {"role": "system", "content": "手册"}, {"role": "user", "content": "【当前问题】\n" + SHORT_QUESTION}))
        with self.assertRaises(AssertionError):
            ScriptedContextRouter([("expected", tuple(HISTORY_A), (), plan_a)])(bare)
        selected_a, standalone_a = list(info_a["selected"]), result_a.plan.standalone_query
        # 同一短问换一段连续前文：独立临时库，重发真实 run_turn。
        self._restart()
        entity_a2, class_a2, entity_b2, class_b2 = self._two_classes()
        self.assertNotEqual(class_a2, class_b2)
        plan_b = self._plan([self._need([{"class_id": class_b2, "version": 1}], key="duty",
                                       question="谁负责本周值班排班", subject="周末值班")],
                            standalone="周末值班排班由谁负责")
        router_b, result_b = self._run_scripted(plan_b, history=HISTORY_B, required=HISTORY_B, forbidden=(HISTORY_A[0],))
        self.assertEqual(result_b.status, "replied", (result_b.reason_code, result_b.error, result_b.notes))
        self.assertEqual(result_b.question, SHORT_QUESTION)
        self.assertEqual(router_b.matched, ["expected"])
        self.assertEqual(len(router_b.router_seen), 1)
        planner_b = router_b.router_seen[0]
        info_b = result_b.trace.notes["classification"]
        self.assertEqual(info_b["status"], "auxiliary_found", info_b)
        self.assertEqual(info_b["continuations"], 0); self.assertEqual(info_b["model_calls"], 1)
        self.assertEqual({item["class_id"] for item in info_b["offered"]}, {class_a2, class_b2})
        self._assert_same_short_question(planner_b)
        self._assert_history_in_order(planner_b, PLANNER_RECENT, HISTORY_B)
        reply_b = self._reply_text(router_b)
        self._assert_same_short_question(reply_b)
        self._assert_history_in_order(reply_b, REPLY_RECENT, HISTORY_B)
        self._assert_ordinary(reply_b)
        self._assert_pure_l4(result_b, router_b)
        self._assert_evidence_for(result_b, router_b, class_b2, EVIDENCE_B, EVIDENCE_A, "duty")
        self.assertEqual(result_b.plan.standalone_query, "周末值班排班由谁负责")
        self.assertEqual(self.catalogue_requests, [(entity_b2,)])
        self.assertEqual(len(self.normal_requests), 1)
        with self.assertRaises(AssertionError):
            self._assert_history_in_order(planner_b, PLANNER_RECENT, HISTORY_A)
        # 同一短问，两次实际请求不同；计划、需求与类选择保持分离。
        self.assertNotEqual(planner_a, planner_b)
        self.assertNotEqual(standalone_a, result_b.plan.standalone_query)
        self.assertEqual(selected_a, [{"class_id": class_a, "version": 1, "need": "rollback"}])
        self.assertEqual(info_b["selected"], [{"class_id": class_b2, "version": 1, "need": "duty"}])
        self.assertNotEqual(selected_a, info_b["selected"])
        self.assertNotIn(EVIDENCE_B, reply_a); self.assertNotIn(EVIDENCE_A, reply_b)


    # ---------- C16 负例 ----------
    def test_c16_misclassified_class_only_adds_reported_noise_ordinary_evidence_and_pure_l4_remain(self):
        # 替身故意把回滚前文的需求归到“值班排班”类：只核结构性的误分类与噪声如实记账，
        # 不评价脚本固定回复的语义质量（真实模型下的退步/无收益另属未测）。
        _entity_a, class_a, _entity_b, class_b = self._two_classes()
        wrong = self._plan([self._need([{"class_id": class_b, "version": 1}], key="rollback",
                                      question="需要核对哪些回滚步骤", subject="上线回滚交接清单")],
                           standalone="发布前上线回滚交接需要核对哪些步骤")
        router, result = self._run_scripted(wrong, history=HISTORY_A, required=HISTORY_A)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        self.assertEqual(result.question, SHORT_QUESTION)
        info = result.trace.notes["classification"]
        self.assertEqual(info["status"], "auxiliary_found", info)
        self.assertEqual({item["class_id"] for item in info["offered"]}, {class_a, class_b})
        self._assert_selected_exactly(result, class_b, "rollback")
        self.assertNotIn(class_a, {item["class_id"] for item in info["selected"]})
        self.assertGreaterEqual(info["aux_added"], 1, "错配类引入的额外候选必须在 trace 中如实计数")
        self.assertTrue(info["aux_used"])
        refs = [ref for item in info.get("evidence", []) for ref in item.get("classification_refs", [])]
        self.assertTrue(refs and all(ref["class_id"] == class_b for ref in refs), refs)
        planner = router.router_seen[0]
        self._assert_same_short_question(planner)
        self._assert_history_in_order(planner, PLANNER_RECENT, HISTORY_A)
        reply = self._reply_text(router)
        self._assert_same_short_question(reply)
        self._assert_history_in_order(reply, REPLY_RECENT, HISTORY_A)
        self.assertIn(EVIDENCE_B, reply, "错配类带入的候选是应如实展示的额外噪声")
        self.assertNotIn(EVIDENCE_A, reply, "未选中的类不得越过类选择进入主回复")
        self._assert_ordinary(reply)
        self.assertGreaterEqual(result.candidates, 2, "普通证据与错配噪声同时保留")
        self.assertEqual(info["base_candidates"], 1)
        self.assertEqual(len(self.normal_requests), 1)
        self.assertEqual(self.catalogue_requests, [(_entity_b,)], "误分类只会补查所选错类命中的对象")
        self._assert_pure_l4(result, router)
        self._forged_catalog_rejected(self._reply_request(router), result.trace.notes["l4"])

    def test_c16_no_selected_class_keeps_ordinary_evidence_history_order_and_zero_aux(self):
        _entity_a, class_a, _entity_b, class_b = self._two_classes()
        plan = self._plan([self._need([], key="rollback",
                                      question="需要核对哪些回滚步骤", subject="上线回滚交接清单")],
                           standalone="发布前上线回滚交接需要核对哪些步骤")
        router, result = self._run_scripted(plan, history=HISTORY_A, required=HISTORY_A)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        info = result.trace.notes["classification"]
        self.assertEqual(info["status"], "catalog_offered", info)
        self.assertEqual({item["class_id"] for item in info["offered"]}, {class_a, class_b}, "目录可选但本轮无适用类")
        self.assertEqual(info["selected"], [])
        self.assertEqual(info["aux_added"], 0)
        self.assertFalse(info["aux_used"])
        self.assertFalse(info.get("evidence"))
        self.assertEqual(self.catalogue_requests, [], "无类不得发起任何辅助补查")
        self.assertEqual(len(self.normal_requests), 1)
        self.assertEqual(info.get("base_candidates"), 1)
        self.assertEqual(len(router.router_seen), 1); self.assertEqual(len(router.reply_inputs), 1)
        planner = router.router_seen[0]
        self._assert_same_short_question(planner)
        self._assert_history_in_order(planner, PLANNER_RECENT, HISTORY_A)
        reply = self._reply_text(router)
        self._assert_same_short_question(reply)
        self._assert_history_in_order(reply, REPLY_RECENT, HISTORY_A)
        self._assert_ordinary(reply)
        self.assertNotIn(EVIDENCE_A, reply); self.assertNotIn(EVIDENCE_B, reply)
        self._assert_pure_l4(result, router)
        self.assertEqual(result.trace.notes.get("web", {}).get("calls"), 0)

    def test_c16_selected_class_without_benefit_keeps_ordinary_evidence_and_reports_zero_added(self):
        class_a = self._publish(self._definition("回滚交接", "回滚步骤"))
        class_b = self._publish(self._definition("值班排班", "排班"))
        self._enable()  # 两类正式有效且可展示，但没有任何对象或索引可被选中类命中
        plan = self._plan([self._need([{"class_id": class_a, "version": 1}], key="rollback",
                                      question="需要核对哪些回滚步骤", subject="上线回滚交接清单")],
                           standalone="发布前上线回滚交接需要核对哪些步骤")
        router, result = self._run_scripted(plan, history=HISTORY_A, required=HISTORY_A)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        info = result.trace.notes["classification"]
        self.assertEqual(info["status"], "auxiliary_empty", info)
        self.assertEqual({item["class_id"] for item in info["offered"]}, {class_a, class_b})
        self._assert_selected_exactly(result, class_a, "rollback")
        self.assertEqual(info["aux_added"], 0, "无收益必须如实报告为 0，不得虚称辅助成功")
        self.assertFalse(info["aux_used"])
        self.assertEqual(info.get("evidence"), [])
        reasons = info["needs"]["rollback"].get("reasons", [])
        self.assertTrue(any(str(reason).startswith("empty_class:" + str(class_a)) for reason in reasons), reasons)
        self.assertEqual(self.catalogue_requests, [], "规则未命中对象时不应虚发补查")
        self.assertEqual(len(self.normal_requests), 1)
        self.assertEqual(info.get("base_candidates"), 1)
        planner = router.router_seen[0]
        self._assert_same_short_question(planner)
        self._assert_history_in_order(planner, PLANNER_RECENT, HISTORY_A)
        reply = self._reply_text(router)
        self._assert_same_short_question(reply)
        self._assert_history_in_order(reply, REPLY_RECENT, HISTORY_A)
        self._assert_ordinary(reply)
        self.assertNotIn(EVIDENCE_A, reply); self.assertNotIn(EVIDENCE_B, reply)
        self._assert_pure_l4(result, router)
        self._forged_catalog_rejected(self._reply_request(router), result.trace.notes["l4"])


    # ---------- C23 ----------
    def test_c23_aux_failure_keeps_history_order_pure_l4_and_public_search_runs_once_before_reply(self):
        _entity_a, class_a, _entity_b, _class_b = self._two_classes()
        plan = self._plan([self._need([{"class_id": class_a, "version": 1}], key="rollback",
                                      question="需要核对哪些回滚步骤", subject="上线回滚交接清单")],
                           need_web=True, standalone="发布前上线回滚交接需要核对哪些步骤")
        self._seed_history(HISTORY_A)
        router = ScriptedContextRouter([("expected", tuple(HISTORY_A), (), plan)])
        public_calls, planned_at_public = [], []
        def fake_public(*args, **kwargs):
            public_calls.append(1)
            planned_at_public.append(list(router.events))
            return [], {"status": "ok", "calls": 0}
        with mock.patch.object(turnmod, "search_public", side_effect=fake_public), \
             mock.patch.object(rules, "evaluate", side_effect=RuntimeError("rules down for C23")):
            result = self._run(router, message={"content": MENTION_SHORT_QUESTION})
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        self.assertEqual(router.matched, ["expected"])
        self.assertEqual(public_calls, [1], "公开搜索仍由前置阶段执行且只执行一次")
        self.assertEqual(planned_at_public, [["router"]], "公开搜索发生在规划后、主回复前")
        self.assertEqual(router.events, ["router", "reply"], "分类失败不得追加规划或触发主回复工具调用")
        self.assertEqual([req.purpose for req in router.requests], ["router", "reply"])
        info = result.trace.notes["classification"]
        self.assertEqual(info["status"], "auxiliary_empty", info)
        reasons = [str(reason) for diag in info["needs"].values() for reason in diag.get("reasons", [])]
        self.assertTrue(any(reason.startswith("aux_rules_failed") for reason in reasons), reasons)
        self.assertEqual(info["aux_added"], 0)
        self.assertFalse(info["aux_used"])
        self.assertEqual(self.catalogue_requests, [], "规则失败后不得继续辅助补查")
        self.assertEqual(len(self.normal_requests), 1)
        self.assertEqual(info.get("base_candidates"), 1)
        planner = router.router_seen[0]
        self._assert_same_short_question(planner)
        self._assert_history_in_order(planner, PLANNER_RECENT, HISTORY_A)
        reply = self._reply_text(router)
        self._assert_same_short_question(reply)
        self._assert_history_in_order(reply, REPLY_RECENT, HISTORY_A)
        self._assert_ordinary(reply)
        self.assertNotIn(EVIDENCE_A, reply, "分类失败后不得带入其辅助正文")
        self.assertNotIn(EVIDENCE_B, reply)
        self._assert_pure_l4(result, router)


if __name__ == "__main__":
    unittest.main()
