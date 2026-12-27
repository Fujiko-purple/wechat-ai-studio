"""R1 F04：规划材料必须覆盖按各备用模型窗口重建后真正发出的每一次请求。"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(Path(__file__).parent))

from test_planner_privacy import PolicyProbe, web_plan
from test_turn import (
    TS, TS_MS, _cfg, _fresh_world, _history, _message, _recall_ok, _run,
)
from wxbot_studio.context.router import build_l1_messages
from wxbot_studio.llm.failover import FailoverChain
from wxbot_studio.llm.types import CompletionResult, ProviderSpec, ProviderUnavailable, Usage
from wxbot_studio.search import indexer
from wxbot_studio.storage import db, schema_index
from _scratch import scratch_dir


PRIMARY = {"provider": "primary", "model_id": "primary-1", "context_window": 60000,
           "max_output_tokens": 512, "timeout_s": 1}
BACKUP = {"provider": "backup", "model_id": "backup-1", "context_window": 2700,
          "max_output_tokens": 256, "timeout_s": 1}


class _WindowClient:
    def __init__(self, spec, seen, plan_text):
        self.spec = spec; self.seen = seen; self._plan = plan_text

    def complete(self, request):
        self.seen.append((self.spec.name, request))
        if request.purpose == "router" and self.spec.name == "primary":
            raise ProviderUnavailable("primary unavailable after receiving planner input", provider="primary")
        text = self._plan if request.purpose == "router" else "已核对公开资料。"
        return CompletionResult(text=text, spec=request.spec, usage=Usage(
            provider=self.spec.name, model_id=self.spec.model_id, prompt_tokens=10,
            completion_tokens=5, total_tokens=15, latency_ms=1))


class PlannerMaterial(unittest.TestCase):
    def _fixture(self, marker):
        conn, scopes = _fresh_world()
        index = db.connect(scratch_dir(prefix="wxbot-material-index-") / "index.db")
        schema_index.init(index)
        old_body = marker + " 七号方案后续按原计划安排，" + "补充说明" * 20
        _history(conn, scopes, "old-private", old_body, 30)
        _history(conn, scopes, "new-chatter", "刚吃完饭", 2)
        indexer.upsert_message_doc(index, msg_uid="old-private", group_scope_id=scopes["group"],
                                   ts_ms=TS_MS - 30, content=old_body, now=TS)
        indexer.upsert_message_doc(index, msg_uid="new-chatter", group_scope_id=scopes["group"],
                                   ts_ms=TS_MS - 2, content="刚吃完饭", now=TS)
        return conn, scopes, index

    def test_prepared_requests_for_every_failover_window_are_material(self):
        marker = "PRIMARY7QX"
        conn, scopes, index = self._fixture(marker)
        try:
            cfg = _cfg(llm={"providers": [PRIMARY, BACKUP], "failover_order": ["primary", "backup"]},
                       router={"recent_message_count": 1}, context={"recent_message_count": 1})
            # 仅按每个候选自己的 context_window/output 决定预算，避免公共硬顶掩盖重建差异。
            cfg["router"].pop("max_input_tokens", None)
            cfg["web_search"] = {"enabled": True, "mode": "public_policy",
                                 "approved_queries": {str(scopes["group"]): []},
                                 "max_calls": 1, "timeout_ms": 3000}
            seen = []
            specs = {item["provider"]: ProviderSpec.from_mapping(item) for item in (PRIMARY, BACKUP)}
            plan_text = json.dumps(web_plan(marker + " 公开资料"), ensure_ascii=False)
            chain = FailoverChain(specs, ["primary", "backup"],
                                  client_factory=lambda spec: _WindowClient(spec, seen, plan_text))
            probe = PolicyProbe()
            msg = _message("@示例助手 七号方案后续安排？", group_scope_id=scopes["group"])
            result = _run(conn, scopes, cfg=cfg, call=chain, recall=_recall_ok(scopes["group"]),
                          message=msg, index=index, web_search=probe)
            router_seen = [(name, req) for name, req in seen if req.purpose == "router"]
            self.assertEqual([name for name, _ in router_seen], ["primary", "backup"], result.trace.notes)
            primary_text = "\n".join(str(m.get("content") or "") for m in router_seen[0][1].messages)
            backup_text = "\n".join(str(m.get("content") or "") for m in router_seen[1][1].messages)
            self.assertIn(marker, primary_text)
            self.assertNotIn(marker, backup_text, "备用窗口已裁掉该线索，不能把它算成备用实际看到")
            self.assertEqual(result.status, "replied", (result.reason_code, result.trace.notes))
            self.assertTrue(probe.authorized)
            _, material, decision = probe.authorized[-1]
            self.assertEqual(decision.status, "contains_private_fragment", (decision, material.texts))
            self.assertTrue(material.complete)
            self.assertEqual(probe.calls, [])
            self.assertEqual(result.trace.notes["web"]["calls"], 0)
        finally:
            index.close(); conn.close()


if __name__ == "__main__":
    unittest.main()
