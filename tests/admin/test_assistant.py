"""Studio account settings and model preview on an isolated fixture."""

import os
import re
import sys
import unittest
from contextlib import closing
from unittest.mock import patch

from test_admin_app import _fixture, NOW, db
from wxbot_studio.admin import data_assistant
from wxbot_studio.llm.types import Usage, CompletionResult
from wxbot_studio.storage import worklog


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.path, self.cfg, _, self.client, base = _fixture()
        self.addCleanup(self.client.close)
        self.cfg.raw.update(
            dict(
                bot={"persona": "测试机器人。"},
                llm={
                    "providers": [
                        dict(
                            provider="alpha",
                            model_id="a",
                            context_window=10000,
                            base_url="http://private.invalid",
                            api_key="SECRET_SENTINEL",
                            max_output_tokens=800,
                        ),
                        dict(
                            provider="beta",
                            model_id="b",
                            context_window=70000,
                            max_output_tokens=1000,
                        ),
                    ]
                },
            )
        )
        self.world = self.path / "world.db"
        with closing(db.connect(self.world)) as w:
            w.execute(
                "INSERT INTO account_groups(account_scope_id, group_scope_id, updated_at) VALUES(3,2,?)",
                (NOW,),
            )
        self.headers = {
            "origin": base,
            "x-csrf-token": re.search(
                r'name="csrf-token" content="([^"]+)"',
                self.client.get("/assistant").text,
            )[1],
        }
        state = self.post("open", account=3).json()
        self.form = dict(
            account=3,
            basis=state["basis"],
            revision=0,
            value=dict(
                state["latest"]["value"],
                persona="测试白鲸，只用中文。",
                guidance="优先核实时间。",
                router=["beta", "alpha"],
                reply=["alpha"],
                capture=1,
            ),
        )

    def post(self, action, **payload):
        return self.client.post(
            "/api/assistant/" + action, headers=self.headers, json=payload
        )

    def service(self,action,**kwargs):
        payload=dict(account=3,name="一号服务",version=0,confirm=True)
        return self.client.post("/api/services/"+action,headers=self.headers,json={**payload,**kwargs})

    def test_stage_provider_settings_are_pinned_per_account(self):
        from wxbot_studio.llm import catalog
        from wxbot_studio.storage import local_secrets
        settings=dict(address="http://127.0.0.1:17863/v1",timeout=100,window=25000,output=2000,model="a")
        point=dict(settings=settings,enabled=True,secret="testing-personal-api" if local_secrets.available() else "")
        self.assertEqual(self.client.post("/api/services/save",json={}).status_code,403)
        self.assertEqual(self.service("save",**point,confirm=False).status_code,400)
        self.assertEqual(self.service("save",**point).status_code,200)
        self.assertEqual(self.service("save",**point).status_code,409)
        self.assertEqual(self.post("draft",**self.form).status_code,409)
        state=self.post("open",account=3)
        self.assertNotIn("testing-personal-api",state.text)
        setup=state.json()["setup"]
        self.assertEqual({r["key"] for r in setup["roles"]}, {"router","reply","curator","classify","screen","archive","member","memo"})
        self.assertEqual(setup["router"],["alpha"])
        self.assertEqual(setup["models"][-1]["auth"],bool(point["secret"]))
        self.assertEqual(setup["registry"][0]["version"],1)
        owner=None
        with closing(db.connect(self.world)) as world:
            owner=worklog.identity(world,3)
        with worklog.open_work(self.world) as log:
            self.assertIs(catalog.overlay(self.cfg,log,"other"),self.cfg)
            result=catalog.overlay(self.cfg,log,owner,decrypt={"一号服务"})
            self.assertEqual(result.get("llm.providers")[-1]["api_key"],point["secret"])
            self.assertNotIn(b"testing-personal-api", log.execute("SELECT protected FROM studio_services").fetchone()[0])
        self.assertEqual(self.service("save",version=1,settings=dict(settings,address="https://example.org/v1"),
                                      enabled=True,secret="").status_code,400)
        row=dict(provider="一号服务",model="server:model_B",window=50000,output=3000,timeout=123,effort="low")
        proposal={**self.form,"basis":state.json()["basis"],"mode":"activate",
                  "value":dict(self.form["value"],router=[row],classify=[row],reply=[dict(row,model="m_C")])}
        review=self.post("review",**proposal)
        self.assertIn("server:model_B",review.text)
        self.assertIn("123 秒",review.text)
        self.assertEqual(self.post("apply",**proposal,ticket=review.json()["ticket"],confirm=True).status_code,200)
        self.assertEqual(self.service("save",version=1,settings=None,enabled=False,secret="").status_code,400)
        self.assertEqual(self.post("open").json()["active"]["value"]["classify"],[row])

    def test_model_listing_and_connection_are_separate_and_test_does_not_include_chat(self):
        from wxbot_studio.admin import data_services
        from wxbot_studio.llm import catalog
        from types import SimpleNamespace
        self.cfg.raw["llm"]["providers"][0]["base_url"]=catalog.LOCAL
        with patch.object(catalog,"discover",return_value=["test:one","test:two"]) as listing:
            response=self.service("models",name="alpha")
            self.assertEqual(response.json(),dict(models=["test:one","test:two"]))
            self.assertEqual(listing.call_count,1)
            self.assertFalse(worklog.location(self.world).exists())
        choice=dict(provider="alpha",model="test:one",timeout=8,window=5000,output=1200,effort="off")
        with patch.object(data_services,"OpenAICompatClient") as cls:
            client=cls.return_value
            client.complete.return_value=SimpleNamespace(text="OK SECRET_SENTINEL",usage=None)
            checked=self.service("check",name="alpha",choice=choice)
            self.assertEqual(client.complete.call_count,0)
            ticket=checked.json()["ticket"]
            self.assertEqual(self.service("test",name="alpha",choice=dict(choice,model="test:two"),ticket=ticket).status_code,409)
            tested=self.service("test",name="alpha",choice=choice,ticket=ticket)
            self.assertEqual(tested.status_code,200,tested.text)
            self.assertNotIn("SECRET_SENTINEL",tested.text)
            self.assertEqual(self.service("test",name="alpha",choice=choice,ticket=ticket).status_code,409)
            self.assertEqual(client.complete.call_count,1)
            request=client.complete.call_args[0][0]
            self.assertEqual(request.messages,({"role":"user","content":data_services.SAMPLE},))
            self.assertEqual(request.spec.model_id,"test:one")

    def test_model_input_validation_and_legacy_profiles(self):
        from wxbot_studio.pipeline import preferences
        from wxbot_studio.llm import catalog
        import httpx
        row=dict(provider="alpha",model="vendor:cn/name",timeout=8,window=5000,output=1200,effort="off")
        old={k:v for k,v in self.form["value"].items() if k in preferences.PRE_ROLES}
        self.assertEqual(preferences.normalize(old,self.cfg,saved=True),self.form["value"])
        for invalid in (dict(timeout=0),dict(timeout=True),dict(window=1200),dict(model="SECRET_SENTINEL"),
                        dict(provider="absent"),dict(extra={}),dict(effort="garbage"),dict(model="http://example.org")):
            value=dict(self.form["value"],archive=[dict(row,**invalid)])
            self.assertEqual(self.post("draft",**dict(self.form,value=value)).status_code,400)
        for url in ("http://127.0.0.1:8789/v1","http://127.0.0.1:30001/v1","https://x@y.com",
                    "https://example.org?x=1","https://example.org/../v1","https://192.168.1.23"):
            with self.assertRaises(ValueError):
                catalog.endpoint(url)
        self.cfg.raw["llm"]["providers"][0]["base_url"]=catalog.LOCAL
        spec=preferences.providers(self.cfg)["alpha"]
        def receive(req):
            self.assertEqual(req.method,"GET")
            self.assertEqual(req.url.path,"/v1/models")
            self.assertEqual(req.headers["authorization"],"Bearer SECRET_SENTINEL")
            self.assertEqual(req.content,b"")
            return httpx.Response(200,json={"data":[{"id":v} for v in
                      ("cn:one","cn:one","two","bad\\nname","SECRET_SENTINEL","https://x.org",None)]})
        self.assertEqual(catalog.discover(spec,transport=httpx.MockTransport(receive)),["cn:one","two"])
        with self.assertRaises(catalog.CatalogError):
            catalog.discover(spec,transport=httpx.MockTransport(lambda r:httpx.Response(302,headers={"Location":"https://example.org"})))

    def test_linked_route_confirmation_includes_downstream_changes(self):
        value=dict(self.form["value"],router=[],links={"router":"primary","curator":"follow"})
        body=dict(self.form,mode="activate",value=value)
        review=self.post("review",**body).json()
        self.assertIn("只用主回复首选",str(review["changes"]))
        self.assertEqual(self.post("apply",**body,confirm=True,ticket=review["ticket"]).status_code,200)
        body=dict(body,value=dict(value,reply=["alpha","beta"]),revision=1)
        changed=self.post("review",**body).json()["changes"]
        self.assertEqual(set(c["key"] for c in changed),{"reply","curator"})
        for links in ({"reply":"follow"},{"member":"append"},{"curator":"other"},{"bad":"follow"}):
            self.assertEqual(self.post("review",**dict(body,value=dict(value,links=links))).status_code,400)

    def test_no_secret_or_auto_create(self):
        self.assertEqual(
            self.client.post("/api/assistant/open", json={}).status_code, 403
        )
        state = self.post("open")
        self.assertEqual(state.headers["cache-control"], "no-store")
        self.assertEqual(state.json()["account"], 3)
        self.assertNotIn("private.invalid", state.text)
        self.assertNotIn("SECRET_SENTINEL", state.text)
        self.assertEqual(self.post("open", account=True).status_code, 400)
        self.assertEqual(self.post("open", account=100).status_code, 400)
        self.assertEqual(self.post("open", endpoint="anything").status_code, 400)
        self.assertFalse(worklog.location(self.world).exists())
        self.cfg.raw["bot"] = dict(persona_path=str(self.path.parent / "outside"))
        self.assertTrue(self.post("open").json()["setup"]["masked"])

    def test_draft_confirm_conflict_and_history(self):
        self.assertEqual(self.post("draft", **self.form).json()["revision"], 1)
        self.assertEqual(self.post("draft", **self.form).status_code, 409)
        loaded = self.post("open").json()
        self.assertEqual(loaded["active"]["revision"], 0)
        self.assertEqual(loaded["latest"]["value"], self.form["value"])
        proposal = dict(self.form, revision=1, mode="activate")
        review = self.post("review", **proposal).json()
        self.assertEqual(len(review["account"]["rooms"]), 1)
        self.assertEqual(len(review["changes"]), 5)
        commit = dict(proposal, ticket=review["ticket"], confirm=True)
        self.assertEqual(
            self.post("apply", **dict(commit, confirm=False)).status_code, 400
        )
        self.assertEqual(
            self.post("apply", **dict(commit, mode="reset")).status_code, 409
        )
        changed = dict(commit, value=dict(commit["value"], capture=7))
        self.assertEqual(self.post("apply", **changed).status_code, 409)
        self.assertEqual(self.post("apply", **commit).json()["revision"], 2)
        self.assertEqual(self.post("apply", **commit).status_code, 409)
        proposal.update(revision=2, mode="reset")
        revert = self.post("review", **proposal).json()
        self.assertTrue(revert["clears"])
        self.assertEqual(
            self.post(
                "apply", **proposal, confirm=True, ticket=revert["ticket"]
            ).status_code,
            200,
        )
        self.assertEqual(self.post("open").json()["active"]["action"], "reset")
        self.assertEqual(
            self.post("version", account=3, number=2).json()["value"],
            self.form["value"],
        )
        self.assertEqual(
            len(self.post("history", account=3, before=3).json()["history"]), 2
        )
        self.assertEqual(self.post("version", account=3, number=77).status_code, 404)

    def test_stale_and_changed_scope(self):
        review = dict(self.form, mode="activate")
        ticket = self.post("review", **review).json()["ticket"]
        with patch.object(data_assistant, "time") as timer:
            timer.time.return_value = 9999999999
            self.assertEqual(
                self.post("apply", **review, confirm=True, ticket=ticket).status_code,
                409,
            )
        with closing(db.connect(self.world)) as w:
            w.execute("UPDATE account_groups SET state='inactive'")
        self.assertEqual(
            self.post("apply", **review, confirm=True, ticket=ticket).status_code, 409
        )
        self.assertFalse(worklog.location(self.world).exists())

    def test_disabled_model_does_not_hide_deletion_warning_when_resetting(self):
        proposal = dict(self.form, mode="activate")
        check = self.post("review", **proposal).json()
        self.assertEqual(
            self.post(
                "apply", **proposal, ticket=check["ticket"], confirm=True
            ).status_code,
            200,
        )
        self.cfg.raw["llm"]["providers"].pop()
        state = self.post("open").json()
        self.assertTrue(state["active"]["invalid"])
        check = self.post(
            "review",
            account=3,
            basis=state["basis"],
            revision=1,
            mode="reset",
            value=state["latest"]["value"],
        )
        self.assertTrue(check.json()["clears"])

    def test_window_preview_is_bound_to_account_and_to_confirmation(self):
        self.assertEqual(self.post("open").json()["setup"]["reply_recent"], 100)
        for n in (True, "200", None, 99, 201, 2500):
            bad = dict(self.form, value=dict(self.form["value"], reply_recent=n))
            self.assertEqual(self.post("draft", **bad).status_code, 400)
        recent = [f"来宾：测试消息第{i}条" for i in range(200)]
        recent[-2] = "我：上次我是签到。"
        recent[-1] = "小林：我负责摄影。"
        for n in (0, 100, 150, 200):
            opt = dict(self.form, value=dict(self.form["value"], reply_recent=n))
            preview = dict(opt, recent="\n".join(recent), asker="阿岚", question="我呢？")
            out = self.post("preview", **preview).json()
            expected = n or 100
            self.assertEqual(out["lines"], 200)
            self.assertEqual(out["reply_recent"], expected)
            user = out["reply"][-1]["content"]
            self.assertIn(f"来宾：测试消息第{200-expected}条", user)
            self.assertEqual(user.count("来宾："), expected-2)
            self.assertIn("提问人：阿岚", user)
            self.assertIn("〔提问人〕", user)
            self.assertIn("阿岚：上次我是签到。", user)
            self.assertIn("小林：我负责摄影。", user)
            self.assertIn("当前提问人：阿岚", out["router"][-1]["content"])
            tamper = dict(preview, ticket=out["ticket"], confirm=True, asker="小林")
            self.assertEqual(self.post("trial", **tamper).status_code, 409)
        self.assertFalse(worklog.location(self.world).exists())
        self.assertEqual(self.post("preview", **dict(preview, asker="SECRET_SENTINEL")).status_code, 400)
        proposal = dict(opt, mode="activate")
        review = self.post("review", **proposal).json()
        change = next(c for c in review["changes"] if c["key"] == "reply_recent")
        self.assertEqual(change["before"], "沿用 · 100 条")
        self.assertEqual(change["after"], "200 条")
        tamper = dict(proposal, value=dict(opt["value"], reply_recent=150), ticket=review["ticket"], confirm=True)
        self.assertEqual(self.post("apply", **tamper).status_code, 409)
        self.assertEqual(self.post("apply", **proposal, ticket=review["ticket"], confirm=True).status_code, 200)
        self.assertEqual(self.post("open").json()["active"]["value"]["reply_recent"], 200)
        self.assertEqual(self.post("version", account=3, number=1).json()["value"]["reply_recent"], 200)

    def test_input_and_local_preview(self):
        for extra in [
            dict(persona="SECRET_SENTINEL"),
            dict(capture=True),
            dict(reply=["other"]),
            dict(tools=[]),
        ]:
            bad = dict(self.form, value=dict(self.form["value"], **extra))
            self.assertEqual(self.post("draft", **bad).status_code, 400)
        with patch.dict(os.environ, STUDIO_EVAL_KEY=""):
            preview = dict(self.form, recent="我们周末八点见。", question="周末几点？")
            out = self.post("preview", **preview).json()
            self.assertIn("我们周末八点见。", str(out["reply"]))
            self.assertIn("我们周末八点见。", str(out["router"]))
            self.assertIn("优先核实时间", str(out["router"]))
            self.assertNotIn("优先核实时间", str(out["reply"]))
            self.assertIn("测试白鲸", str(out["reply"]))
            self.assertEqual(
                self.post(
                    "trial", **preview, ticket=out["ticket"], confirm=True
                ).status_code,
                503,
            )
            self.assertFalse(worklog.location(self.world).exists())

    @patch.dict(os.environ, STUDIO_EVAL_KEY="unit-key")
    @patch.object(data_assistant, "OpenAICompatClient")
    def test_only_exact_approved_input_and_no_retry(self, model):
        preview = dict(self.form, recent="不保存试验内容。", question="几点集合？")
        out = self.post("preview", **preview).json()
        trial = dict(preview, ticket=out["ticket"], confirm=True)
        self.assertEqual(
            self.post("trial", **dict(trial, recent="变动")).status_code, 409
        )

        def complete(req):
            self.assertEqual(list(req.messages), out["reply"])
            self.assertEqual(req.spec.model_id, "cn:deepseek-v4.1-flash")
            self.assertEqual(req.spec.base_url, "http://127.0.0.1:7863/v1")
            self.assertNotIn("tools", req.extra)
            return CompletionResult(
                text="<think>private</think>答案。unit-key",
                spec=req.spec,
                usage=Usage(total_tokens=12),
            )

        model.return_value.complete.side_effect = complete
        result = self.post("trial", **trial)
        self.assertEqual(result.status_code, 200)
        self.assertNotIn("private", result.text)
        self.assertNotIn("unit-key", result.text)
        self.assertEqual(self.post("trial", **trial).status_code, 409)
        self.assertEqual(model.return_value.complete.call_count, 1)
        with worklog.open_work(self.world) as log:
            row = log.execute("SELECT state,meta FROM studio_trials").fetchone()
            self.assertEqual(row[0], "completed")
            self.assertIn('"total_tokens":12', row[1])
            self.assertNotIn("集合", row[1])
            self.assertNotIn("不保存", row[1])

    @patch.dict(os.environ, STUDIO_EVAL_KEY="unit-key")
    @patch.object(data_assistant, "OpenAICompatClient")
    def test_trial_failure_is_safe_and_terminal(self, model):
        model.return_value.complete.side_effect = RuntimeError("private model error")
        preview = dict(self.form, recent="", question="测试")
        trial = dict(
            preview,
            ticket=self.post("preview", **preview).json()["ticket"],
            confirm=True,
        )
        result = self.post("trial", **trial)
        self.assertEqual(result.status_code, 502)
        self.assertNotIn("private", result.text)
        self.assertEqual(self.post("trial", **trial).status_code, 409)
        with worklog.open_work(self.world) as log:
            self.assertEqual(
                log.execute("SELECT state FROM studio_trials").fetchone()[0], "failed"
            )


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.errors) + len(result.failures)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
