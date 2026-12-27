"""Games use disposable Studio worlds and synthetic identities, never a sending channel."""

from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
import json
import random
import re
import unittest

from runtime_fixture import Fixture
from wxbot_studio.runtime.games import service, policy, cards
from wxbot_studio.runtime.inbox import Stale
from wxbot_studio.runtime import room_controls
from wxbot_studio.ontology import room_policy
from wxbot_studio.storage import worklog
from wxbot_studio.admin.data_games import dispatch
from wxbot_studio.admin.app import create_app
from wxbot_studio.admin.routers import games
from wxbot_studio.core.config import deep_merge
from fastapi.testclient import TestClient


class Games(unittest.TestCase):
    def setUp(self):
        self.f = Fixture(self)
        self.event = 0

    def play(self, command, *, actor="one", name="小禾", mode="practice", event=None, now=None):
        self.event += 1
        f = self.f
        return service.play(f.cfg, f.target.account, f.target.room, actor=actor, name=name,
            command=command, event_id=event or f"event-{self.event}", now_ms=now or f.clock,
            mode=mode, rng=random.Random(1))

    def status(self, mode="practice"):
        f=self.f
        return service.status(f.cfg, f.target.account, f.target.room, mode=mode, now_ms=f.clock)

    def enable(self):
        f=self.f
        current=self.status("runtime")
        return service.update(f.cfg, f.target.account, f.target.room, mode="runtime",
            revision=current["revision"], config=dict(current["config"], enabled=True, inherit=False), now_ms=f.clock)

    def test_defaults_disable_runtime_and_practice_is_separate(self):
        self.assertFalse(self.play("抽塔罗", mode="runtime")["handled"])
        self.assertTrue(self.play("抽塔罗")["handled"])
        self.assertEqual(self.status()["usage"]["tarot"]["today"], 1)
        self.assertEqual(self.status("runtime")["usage"]["tarot"]["today"], 0)

    def test_duplicate_message_does_not_redraw_or_recount(self):
        first=self.play("抽塔罗", event="same-message")
        second=self.play("抽塔罗", event="same-message", now=self.f.clock+10000)
        self.assertEqual(first["card"], second["card"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(self.status()["usage"]["tarot"]["today"], 1)
        with self.assertRaises(Stale):
            self.play("来张塔罗牌",event="same-message")

    def test_concurrent_duplicate_commits_once(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            values=list(pool.map(lambda _: self.play("抽塔罗", event="concurrent-one"), range(2)))
        self.assertEqual(values[0]["card"], values[1]["card"])
        self.assertEqual(self.status()["usage"]["tarot"]["today"], 1)

    def test_daily_limit_identity_and_next_day_history(self):
        first=self.play("抽塔罗")
        again=self.play("抽塔罗")
        self.assertTrue(again["repeated"])
        self.assertEqual(first["card"],again["card"])
        self.play("抽塔罗",actor="two",name="小禾")
        self.assertEqual(self.status()["usage"]["tarot"]["today"],2)
        self.f.clock+=86400000
        self.assertNotIn("repeated",self.play("抽塔罗"))
        self.assertEqual(self.status()["history_total"],3)

    def test_removed_commands_never_execute_even_with_old_enabled_config(self):
        self.enable()
        for command in ("来局21点","要牌","停牌","战绩","今日运势","签到","3d6","掷骰子"):
            self.assertFalse(self.play(command,mode="runtime")["handled"])
            self.assertFalse(self.play(command)["handled"])

    def test_late_previous_day_message_cannot_replace_today_draw(self):
        day_one=self.f.clock
        self.play("抽塔罗")
        self.f.clock+=86400000
        today=self.play("抽塔罗")
        self.assertTrue(self.play("抽塔罗",now=day_one)["repeated"])
        again=self.play("抽塔罗")
        self.assertTrue(again["repeated"])
        self.assertEqual(today["card"],again["card"])
        self.assertEqual(self.status()["history_total"],2)

    def test_old_game_state_and_usage_are_preserved(self):
        f=self.f
        key=service._bucket(f.world,f.target.account,f.target.room,"practice")
        old_config=dict(enabled=True,features=dict.fromkeys(("blackjack","tarot","fortune","checkin","dice"),True),daily_games=7)
        old_state=dict(kv={"bj:g:room":"old-hand"},names={},daily={},uses={"2000-01-01":{"dice":3}},feed=[{"text":"旧玩法历史"}])
        with worklog.open_work(f.path,write=True) as log:
            service._save(log,key,1,old_config,old_state,f.clock)
        self.play("抽塔罗")
        with worklog.open_work(f.path) as log:
            _,_,state=service._read(log,key)
        self.assertEqual(state["kv"],old_state["kv"])
        self.assertEqual(state["feed"],old_state["feed"])
        self.assertEqual(state["uses"]["2000-01-01"],{"dice":3})

    def test_runtime_only_accepts_archived_verified_message(self):
        self.enable();f=self.f
        f.begin();f.add("card","抽塔罗");f.poll()
        row=dict(f.world.execute("SELECT * FROM messages WHERE content='抽塔罗'").fetchone(),account_scope_id=f.target.account,is_own=0)
        self.assertTrue(service.is_enabled_command(f.world,row))
        self.assertTrue(service.for_message(f.cfg,f.world,row,now_ms=f.clock)["handled"])
        with self.assertRaises(Stale):
            service.for_message(f.cfg,f.world,dict(row,sender_wxid="another"),now_ms=f.clock)
        current,_,basis=room_policy.read(f.world,f.target.room)
        room_controls.save(f.world,f.target.account,f.target.room,dict(current,paused=True),basis,now=f.clock)
        self.assertFalse(service.is_enabled_command(f.world,row))

    def test_normal_chat_is_not_a_tarot_command(self):
        for text in ("塔罗牌多少钱","抽奖结果出来了吗","签合同要注意什么"):
            self.assertFalse(self.play(text)["handled"])

    def test_account_defaults_and_group_override_have_distinct_precedence(self):
        f=self.f
        defaults=json.loads(worklog.encode(policy.GLOBAL));defaults["allow"]=[f.target.room]
        policy.save(f.cfg,f.target.account,0,defaults,now_ms=f.clock)
        self.assertEqual(self.status("runtime")["origin"],"账号默认规则")
        self.assertTrue(self.status("runtime")["config"]["enabled"])
        current=self.status("runtime")
        service.update(f.cfg,f.target.account,f.target.room,mode="runtime",revision=current["revision"],config=dict(current["config"],inherit=False,enabled=False),now_ms=f.clock)
        self.assertFalse(self.status("runtime")["config"]["enabled"])
        with self.assertRaises(worklog.Conflict):
            policy.save(f.cfg,f.target.account,0,defaults,now_ms=f.clock)

    def test_new_group_default_and_invalid_foreign_group(self):
        f=self.f
        defaults=json.loads(worklog.encode(policy.GLOBAL));defaults.update(mode="denylist",new_default=True)
        policy.save(f.cfg,f.target.account,0,defaults,now_ms=f.clock)
        self.assertTrue(self.status("runtime")["config"]["enabled"])
        with self.assertRaises(ValueError):
            policy.save(f.cfg,f.target.account,1,dict(defaults,allow=[99999]),now_ms=f.clock)

    def test_scene_and_media_are_bound_to_current_account(self):
        from test_media_assets import picture
        from wxbot_studio.ontology import media_assets
        f=self.f;self.enable()
        item=media_assets.add(f.world,f.target.account,picture(),dict(name="测试牌面",tags=[],description="",enabled=True,kind="image",block="self"))
        config=self.status("runtime")["config"]
        config["tarot_assets"]={str(c["id"])+suffix:item["id"] for c in cards.CARDS for suffix in ("-up","-rev")}
        config["expressive"]=True
        current=self.status("runtime")
        service.update(f.cfg,f.target.account,f.target.room,mode="runtime",revision=current["revision"],config=config,now_ms=f.clock)
        result=self.play("抽塔罗",mode="runtime",event="mapped-card")
        self.assertTrue(result["scene"]["allow_polish"])
        self.assertEqual(result["scene"]["facts"]["name"],result["card"]["name"])
        self.assertEqual(result["media_asset"]["id"],item["id"])
        row=media_assets.asset(f.world,f.target.account,item["id"])
        media_assets.bulk(f.world,f.target.account,[dict(id=item["id"],version=row["version"])],False)
        again=self.play("抽塔罗",mode="runtime",event="mapped-card")
        self.assertIsNone(again["media_asset"])
        with self.assertRaises(ValueError):
            service.update(f.cfg,f.target.account,f.target.room,mode="runtime",revision=self.status("runtime")["revision"],config=config,now_ms=f.clock)

    def test_http_surface_csrf_and_runtime_config_confirmation(self):
        f=self.f
        cfg=replace(f.cfg,raw=deep_merge(f.cfg.raw,dict(admin=dict(host="127.0.0.1",port=8897,show_examples=True))))
        app=create_app(cfg)
        if not any(getattr(r,"path","")=="/rooms/games" for r in app.routes):
            app.include_router(games.router)
        with TestClient(app,base_url="http://127.0.0.1:8897") as client:
            page=client.get("/rooms/games")
            self.assertEqual(page.status_code,200)
            csrf=re.search(r'name="csrf-token" content="([^"]+)"',page.text)[1]
            headers={"x-csrf-token":csrf,"origin":"http://127.0.0.1:8897"}
            payload=dict(account=f.target.account,room=f.target.room,mode="practice")
            self.assertEqual(client.post("/api/games/status",json=payload).status_code,403)
            result=client.post("/api/games/status",json=payload,headers=headers)
            self.assertEqual(result.status_code,200)
            result=client.post("/api/games/play",json=dict(account=f.target.account,room=f.target.room,player="one",command="抽塔罗",event="test-browser-event"),headers=headers)
            self.assertEqual(result.status_code,200)
            self.assertTrue(result.json()["handled"])


if __name__ == "__main__":
    unittest.main()
