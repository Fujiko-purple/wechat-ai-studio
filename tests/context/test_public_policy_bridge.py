"""W6 策略模式接入 L2：只外发经 authorize 的公开最小词，材料交执行端检查。"""
from __future__ import annotations
import sys, unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2];sys.path.insert(0,str(ROOT/'src'));sys.path.insert(0,str(ROOT/'tests'))
from wxbot_studio.context.web_search import search_public
from wxbot_studio.search.plan import SearchPlan
from wxbot_studio.search.public_policy import Decision, PrivateMaterial
from wxbot_studio.search.public_providers import Chain

class FakePolicy(Chain):
    def __init__(self, allowed=True):
        self.timeout_ms=3000; self.allowed=allowed; self.last={}; self.calls=[]; self.authorized=[]; self.diagnostics=0
    def authorize(self, query, material=None):
        self.authorized.append((query,material))
        if not self.allowed:
            return Decision(False,"needs_confirmation","需确认",query,True)
        return Decision(True,"allowed","ok",query,False)
    def __call__(self,query,*,timeout_ms=None,guard=None,material=None):
        self.calls.append((query,timeout_ms,material)); self.last={"status":"ok","hits":1,"vendors":[{"id":"stub","status":"ok","hits":1}],"elapsed_ms":1}
        return [{"url":"https://example.org/weather","title":"天气","snippet":"晴，适合出门。"}]
    def diagnostic(self):
        self.diagnostics+=1; return {"mode":"public_policy","status":"ok","vendors":self.last.get("vendors",[])}

def plan():
    return SearchPlan.model_validate({"intent":"weather","standalone_query":"天气","need_web":True,"needs":[{"key":"w1","subject":"杭州","question":"天气","sources":["web"],"public_query":"杭州天气","edition":None,"exclude_collections":[]}]})
class Bridge(unittest.TestCase):
    def test_allowed_policy_mode_forwards_only_authorized_query_with_material(self):
        fake=FakePolicy(); mat=PrivateMaterial(texts=("群内私事",),complete=True); cfg={"enabled":True,"mode":"public_policy","approved_queries":{"5":[]},"max_calls":1,"timeout_ms":3000}
        items,rep=search_public(plan(),group=5,config=cfg,search=fake,material=mat)
        self.assertEqual(fake.authorized,[("杭州天气",mat)]);self.assertEqual(fake.calls,[("杭州天气",3000,mat)])
        self.assertEqual(len(items),1);self.assertEqual(rep["results"]["w1"],"ok");self.assertEqual(rep["policy"]["mode"],"public_policy");self.assertIn("stub",[v["id"] for v in rep["policy"]["vendors"]])
    def test_needs_confirmation_blocks_before_any_provider_call(self):
        fake=FakePolicy(allowed=False);items,rep=search_public(plan(),group=5,config={"enabled":True,"mode":"public_policy","approved_queries":{},"max_calls":1,"timeout_ms":3000},search=fake,material=None)
        self.assertEqual(fake.calls,[]);self.assertEqual(items,[]);self.assertEqual(rep["results"]["w1"],"needs_confirmation");self.assertEqual(rep["calls"],0)
    def test_old_exact_mode_still_rejects_unapproved_query(self):
        # 未替换为策略模式时，旧 allowed 列表仍是硬门；非 Chain 假传输不可被误当策略入口。
        class Fake:
            def __call__(self,*a,**k): raise AssertionError("must not send")
        items,rep=search_public(plan(),group=5,config={"enabled":True,"approved_queries":{"5":["其它词"]},"max_calls":2,"timeout_ms":3000},search=Fake())
        self.assertEqual(rep["results"]["w1"],"not_approved");self.assertEqual(items,[])
if __name__=="__main__": unittest.main()
