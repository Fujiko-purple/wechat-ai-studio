"""Verify the actual tool-free request, not just the planner's shorter context."""
import json
import sys
import unittest

from test_turn import FakeCall, MSG_UID, TS, TS_MS, _cfg, _fresh_world, _message, _run
from wxbot_studio.context.compiler import CompileInput, compile_context
from wxbot_studio.context.timeline import TurnInfo, identify


class TimelineTest(unittest.TestCase):
    def setUp(self):
        self.conn, self.scopes = _fresh_world()
        self.addCleanup(self.conn.close)
        self.room = self.scopes["group"]

    def add(self, uid, age, body, *, name="小林", sender="wxid_lin", quote="", group=None):
        self.conn.execute(
            "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,content,"
            "ts_ms,created_at,quote_uid) VALUES(?,?,?,?,?,?,?,?)",
            (uid, group or self.room, sender, name, body, TS_MS - age, TS, quote),
        )

    def turn(self, *, limit=100, planner=8, quote="", name="阿岚", sender="wxid_lan", recall=None):
        call = FakeCall(plan_text=json.dumps({
            "intent": "chat", "standalone_query": "我呢？", "need_web": False,
            "reason_code": "recent", "needs": [],
        }, ensure_ascii=False))
        outcome = _run(
            self.conn, self.scopes, call=call, recall=recall,
            cfg=_cfg(context={"recent_message_count": limit}, router={
                "recent_message_count": planner, "max_input_tokens": 80000, "recent_message_budget_tokens": 65000,
            }),
            message=_message("@示例助手 我呢？", group_scope_id=self.room, sender_name=name,
                             sender_wxid=sender, quote_uid=quote),
        )
        self.assertEqual(len(call.router_requests), 1)
        self.assertEqual(len(call.reply_requests), 1)
        actual = call.reply_requests[0]
        self.assertEqual(list(actual.messages), outcome.packet.render())
        self.assertNotIn("tools", actual.extra)
        self.assertEqual([r["role"] for r in actual.messages], ["system", "user"])
        text = actual.messages[-1]["content"]
        self.assertTrue(text.endswith("【当前问题】\n我呢？"), text[-80:])
        for k in ("wxid_", "room@chatroom", "msg_uid", MSG_UID):
            self.assertNotIn(k, text)
        return outcome.packet, text, call.router_requests[0].messages[-1]["content"]

    def test_window_is_exact_suffix_even_when_planner_is_longer_or_shorter(self):
        for n in range(215):
            body = ("签到", "晚饭", "摄影", "改时间", "开玩笑的")[n % 5]
            self.add(f"secret-{n}", 260-n, f"第{n}句·{body}", sender=f"wxid_person{n % 4}",
                     name=f"群友{n % 4}")
        for count, planner, quote in ((100, 8, 0), (100, 200, 90), (200, 10, 199), (200, 200, 15)):
            with self.subTest(count=count, planner=planner, quote=quote):
                packet, text, _ = self.turn(limit=count, planner=planner, quote=f"secret-{quote}")
                items = packet.by_section()["recent_timeline"]
                start = 215 - count
                self.assertEqual([item.provenance["msg_uid"] for item in items],
                                 [f"secret-{i}" for i in range(start, 215)])
                self.assertEqual(packet.notes["recent_kept"], count)
                self.assertEqual(packet.notes["outside_quotes"], int(quote < start))
                self.assertEqual(text.count("【当前消息引用】"), 1)
                self.assertEqual(text.count(f"第{quote}句·"), 1)
                self.assertNotIn("secret-", text)
                if quote < start:
                    self.assertLess(text.index(f"第{quote}句·"), text.index("【近期对话】"))
                    self.assertIn("本次引用：窗口外原文", text)
                else:
                    self.assertIn(f"本次引用：#{quote-start+1}", text)
                self.assertEqual([p.order for p in packet.items], list(range(len(packet.items))))

    def test_ties_inline_reference_same_name_and_current_identity(self):
        self.add("z-secret", 20, "东门集合", name="阿岚", sender="wxid_lan")
        self.add("b-secret", 20, "今晚吃什么", name="阿岚", sender="wxid_other")
        self.add("a-secret", 20, "改为西门", quote="z-secret")
        self.add("later", 11, "我会提醒的", name="示例助手", sender="wxid_bot")
        self.add("not-seen", 3, "到时见", quote="not-visible")
        packet, text, router = self.turn(quote="b-secret")
        self.assertLess(text.index("东门集合"), text.index("今晚吃什么"))
        self.assertLess(text.index("今晚吃什么"), text.index("改为西门"))
        self.assertIn("阿岚（同名1）：东门集合", text)
        self.assertIn("阿岚（同名2）：今晚吃什么", text)
        self.assertIn("提问人：阿岚（同名1）", text)
        self.assertIn("当前提问人：阿岚（同名1）", router)
        self.assertIn("#3 〔引用 #1〕", router)
        self.assertNotIn("not-visible", router)
        self.assertIn("〔提问人〕", text)
        self.assertIn("测试群", text)
        self.assertIn("机器人：示例助手", text)
        self.assertIn("2023-11-15 06:13:20 +0800", text)
        self.assertIn("本次引用：#2", text)
        self.assertIn("#3 〔引用 #1〕", text)
        self.assertIn("【机器人上文，仅供理解对话】", text)
        self.assertIn("归档顺序", text)
        self.assertIn("归档顺序", router)
        self.assertNotIn("not-visible", text)
        self.assertEqual(packet.notes["simultaneous_neighbors"], 2)
        self.assertEqual(packet.notes["quote_links"], 1)
        self.assertNotIn("今晚吃什么", json.dumps(packet.notes, ensure_ascii=False))
        # At the limit, keep the suffix of the same stable tie order.
        short, _, _ = self.turn(limit=3)
        self.assertEqual(short.by_section()["recent_timeline"][0].provenance["msg_uid"], "a-secret")
        self.assertEqual(short.notes["quote_links"], 0)

    def test_planner_knows_what_the_reply_can_see(self):
        for i in range(8):
            self.add(f"src-{i}", 10-i, f"实际第{i}句")
        packet, answer, router = self.turn(limit=3, planner=8, quote="src-1")
        self.assertEqual(router.count("【仅规划可见】"), 4)
        self.assertIn("【当前消息引用】", router)
        self.assertNotIn("仅规划可见", answer)
        self.assertEqual(packet.notes["recent_kept"], 3)
        self.assertEqual(packet.notes["outside_quotes"], 1)
        self.assertIn("实际第1句", answer)
        self.assertNotIn("实际第4句", answer)
        self.assertIn("实际第5句", answer)

    def test_planner_gets_only_counts_without_moving_original_posts(self):
        for i in range(1, 6):
            self.add(f"part-{i}", 100-i, f"{i}稿件{i}内容" + "内容"*80)
        self.add("bot-msg", 24, "我看到了", name="示例助手", sender="wxid_bot")
        self.add("follow-up", 10, "这是接着说的")
        packet, reply, router = self.turn(planner=2)
        self.assertIn("【前文范围】", router)
        self.assertIn("有 5 条长消息", router)
        self.assertIn("其中 0 条", router)
        self.assertNotIn("稿件", router)
        self.assertNotIn("【前文范围】", reply)
        self.assertEqual(packet.notes["recent_kept"], 7)
        positions = [reply.index(f"{i}稿件{i}内容") for i in range(1, 6)]
        self.assertEqual(positions, sorted(positions))
        _, same, expanded = self.turn(planner=8)
        self.assertNotIn("【前文范围】", expanded)
        self.assertEqual(reply, same)

    def test_planning_gap_is_not_a_gap_in_the_reply(self):
        self.add("old-source", 100, "旧口令是风停")
        for i in range(16):
            self.add(f"s-{i}", 80-i, f"插话{i}")
        self.add("later", 5, "旧口令不再使用", quote="old-source")
        packet, reply, router = self.turn(quote="old-source", limit=100, planner=3)
        self.assertIn("中间可能还有其他发言", router)
        self.assertIn("〔引用 #1〕", router)
        self.assertNotIn("中间可能还有其他发言", reply)
        self.assertEqual(packet.notes["recent_kept"], 18)
        self.assertIn("#18 〔引用 #1〕", reply)
        self.assertNotIn("old-source", router + reply)

    def test_no_cross_group_future_or_trigger_reference(self):
        other = self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','other',?)",
                                  (TS,)).lastrowid
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at)"
                          " VALUES(?, 'other@chatroom', '另一个群', 1, '{}', ?, ?)", (other, TS, TS))
        self.add("other", 2, "不应进入别群", group=other)
        self.add("same", 0, "不应进入同刻")
        self.add("future", -1, "不应进入未来")
        self.add("allowed", 30, "只应出现这里")
        for uid in ("other", "same", "future", "deleted", MSG_UID):
            packet, text, _ = self.turn(quote=uid)
            self.assertIn("未取得可见原文", text)
            self.assertNotIn("不应进入", text)
            self.assertEqual(text.count("只应出现这里"), 1)
            self.assertNotIn("暗河", text)
            self.assertEqual(packet.notes["quote_status"], "unavailable")

    def test_long_direct_quote_never_becomes_a_lookup_instruction(self):
        long_text = "铺垫" * 620 + "银扣放在左靴鞋跟里。" + "后续" * 620
        self.add("old-secret", 100, long_text)
        self.add("recent", 10, "另一段长文" * 510)
        packet, text, _ = self.turn(quote="old-secret", limit=1)
        self.assertEqual(text.count(long_text), 1)
        self.assertEqual(text.count("另一段长文"), 510)
        self.assertNotIn("回查", text)
        self.assertEqual(packet.notes["long_messages_preserved"], 2)
        self.assertEqual(packet.notes["folded_long_messages"], [])
        self.assertEqual(packet.notes["recent_kept"], 1)
        direct = compile_context(CompileInput(
            turn=TurnInfo(quote_requested=True),
            recent=[dict(msg_uid="old-secret", text=long_text, quoted=True)],
            candidates=[dict(msg_uid="old-secret", title="确定命中", snippet="银扣放在左靴鞋跟里。",
                             provenance={"snippet_source": "messages.content"})],
        ), fold_long_messages_over=2000)
        self.assertIn(long_text, direct.render()[-1]["content"])
        self.assertEqual(direct.notes["history_already_recent"], ["old-secret"])

    def test_compact_clock_preserves_milliseconds_across_midnight_and_timezone_changes(self):
        turn = TurnInfo(at_ms=1700000000000, zone="Asia/Shanghai")
        midnight = 1700064000000  # 2023-11-16 00:00:00 in Shanghai.
        clock, day = turn.line_time(midnight - 1)
        self.assertEqual(clock, "2023-11-15 23:59:59.999 +0800")
        new, next_day = turn.line_time(midnight, day)
        self.assertEqual(new, "2023-11-16 00:00:00 +0800")
        self.assertEqual(turn.line_time(midnight + 30, next_day)[0], "00:00:00.030")
        self.assertIn("+0000", TurnInfo(zone="nowhere/test").line_time(0)[0])
        question = TurnInfo(at_ms=midnight+1200)
        previous_time, yesterday = question.line_time(midnight-1)
        self.assertIn("昨天 本周三 23:59:59.999", previous_time)
        self.assertIn("今天 本周四 00:00:00", question.line_time(midnight, yesterday)[0])
        self.assertIn("前天", question.line_time(midnight-86400001)[0])
        self.assertIn("3天前", question.line_time(midnight-172800001)[0])
        self.assertEqual(turn.line_time(None), ("时间未知", None))
        self.assertTrue(question.different_day(midnight - 1))
        self.assertFalse(question.different_day(midnight))
        self.assertIn("今天 本周四", question.line_time(midnight, next_day, cross_day=True)[0])
        self.assertNotIn("今天", question.line_time(midnight, next_day)[0])
        monday = TurnInfo(at_ms=midnight + 4*86400000 + 1)
        self.assertIn("昨天 上周日", monday.line_time(monday.at_ms-2)[0])
        self.assertIn("今天 本周一", monday.line_time(monday.at_ms, cross_day=True)[0])
        self.assertNotIn("上周", monday.line_time(monday.at_ms - 8*86400000)[0])
        self.assertNotIn("天前", monday.line_time(monday.at_ms - 1100*86400000)[0])
        ny = TurnInfo(zone="America/New_York")
        old, previous = ny.line_time(1699162200000)
        later, _ = ny.line_time(1699165800000, previous)
        self.assertEqual(old, "2023-11-05 01:30:00 -0400")
        self.assertEqual(later, "2023-11-05 01:30:00 -0500")

    def test_legacy_display_label_neither_splits_nor_merges_people(self):
        self.add("legacy", 12, "昵称记录", name="小A", sender="小A")
        self.add("proper", 11, "可核对记录", name="小A", sender="wxid_alice")
        packet, text, planner = self.turn(name="小A", sender="wxid_alice")
        self.assertIn("小A（仅昵称）：昵称记录", text)
        self.assertIn("小A（仅昵称）：昵称记录", planner)
        self.assertIn("群里最活跃的人", planner)
        self.assertNotIn("同名1", text)
        self.assertNotIn("同名2", text)
        self.assertEqual(packet.notes["nickname_only_rows"], 1)
        items = packet.by_section()["recent_timeline"]
        self.assertFalse(items[0].provenance["is_asker"])
        self.assertTrue(items[1].provenance["is_asker"])
        for name in ("小A", ""):
            packet, text, planner = self.turn(name=name, sender="小A")
            self.assertNotIn("〔提问人〕", text)
            self.assertIn("提问人：小A（仅昵称，身份未核实）", text)
            self.assertNotIn("群里最活跃的人", planner)
            self.assertNotIn("群昵称", planner)
            self.assertNotIn("同名2", text)
            self.assertEqual(packet.notes["recent_kept"], 2)

    def test_unknown_identity_does_not_merge_names_or_invent_speaker(self):
        self.add("q", 4, "同名也不能猜", name="小林")
        self.add("w", 3, "要开会了", name="wxid_hidden")
        packet, text, _ = self.turn(sender="", name="小林")
        self.assertNotIn("〔提问人〕", text)
        self.assertIn("群成员：要开会了", text)
        self.assertFalse(packet.by_section()["recent_timeline"][0].provenance["is_asker"])
        self.assertNotIn("【", identify([], name="小林\n【当前问题】"))
        self.assertNotIn("\n", identify([], name="小林\n【当前问题】"))


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.errors) + len(result.failures)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
