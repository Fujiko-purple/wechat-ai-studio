"""End-to-end evidence diagnostics, on synthetic world and index snapshots."""
import sys
import unittest

from test_engine import ACCOUNT_ID, GROUP_A, GROUP_B, TS, build_index, build_world, plan, readable
from wxbot_studio.context.compiler import CompileInput, compile_context
from wxbot_studio.context.timeline import TurnInfo
from wxbot_studio.curator import semantic_trial, view_trials
from wxbot_studio.search.candidate import RecallCandidate
from wxbot_studio.search.engine import RecallRequest, link_visible_sources, run_recall
from wxbot_studio.search.plan import SearchNeed, SearchPlan
from wxbot_studio.search.selection import select_for_need


def exact(oid=4, text="简介", *, title="星桥", reasons=("entity_name:exact", "entity_name:prefix")):
    return RecallCandidate(channel="ontology", identity=f"object:entity:{oid}", object_id=str(oid),
                           object_type="entity", scope_id=GROUP_A, title=title, snippet=text, tier="A",
                           provenance=dict(source_type="entity", source_version=2, matched=list(reasons)))


def excerpt(body, a, b, *, uid="a", key="k", actor="小鱼", stamp=9, order=1):
    return RecallCandidate(channel="fts", identity="msg:"+uid, msg_uid=uid, scope_id=GROUP_A,
                           title=actor, snippet=body[a:b], provenance=dict(
                               snippet_source="messages.content", ts_ms=stamp, archive_order=order,
                               source_chars=len(body), span_start=a, span_end=b,
                               complete=a == 0 and b == len(body), need_keys=[key]))


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        self.w, self.index = build_world(), build_index()
        self.addCleanup(self.w.close)
        self.addCleanup(self.index.close)
        self.scope = readable()

    def recall(self, p, before=9000):
        req = RecallRequest(p, self.scope, GROUP_A, before_ms=before)
        batch = run_recall(req, world=self.w, index=self.index)
        self.assertFalse(batch.notes.get("source_check_error"), batch.notes)
        return batch.candidates

    def test_background_origin_and_revision_do_not_become_chat_instructions(self):
        p = plan(filters={"entity_name": "龙族"}, target_types=("entity",))
        self.w.execute("UPDATE objects SET version=7, updated_at='2026-12-13T10:05:00+08:00' WHERE id=104")
        c = next(c for c in self.recall(p) if c.object_id == "104")
        self.assertEqual(c.provenance["source_version"], 7)
        self.assertEqual(c.provenance["source_type"], "entity")
        rows = [dict(msg_uid="q", text=c.snippet, sender_display="小鱼", ts_ms=6)]
        for uid, sid, at in [("q", GROUP_A, 6), ("elsewhere", GROUP_B, 5), ("future", GROUP_A, 9)]:
            self.w.execute("INSERT INTO messages(msg_uid,group_scope_id,content,ts_ms,created_at)"
                           " VALUES(?,?,?,?,?)", (uid, sid, c.snippet, at, TS))
            self.w.execute("INSERT INTO object_sources(object_id,msg_uid,created_at) VALUES(104,?,?)", (uid, TS))
        linked = link_visible_sources(self.w, self.scope, rows+[dict(msg_uid="elsewhere"), dict(msg_uid="future")],
                                      [c], before_ms=9)
        self.assertEqual(linked[0].provenance["recent_sources"], ["q"])
        turn = TurnInfo(asker="桐桐", at_ms=9)
        packet = compile_context(CompileInput(turn=turn, recent=rows, candidates=linked, scope_set=self.scope))
        user = packet.render()[-1]["content"]
        self.assertEqual(user.count(c.snippet), 1)
        self.assertIn("同一原文已在#1展示", user)
        self.assertEqual(packet.notes["shared_recent_sources"], 1)
        self.assertEqual(packet.notes["repeated_source_text"], 1)
        self.assertEqual(packet.notes["revisions_after_question"], 1)
        self.assertNotIn("库内修订", user)
        self.assertNotIn("2026-12-13", user)
        self.assertLess(user.index("【相关背景"), user.index("【近期对话】"))
        alternate = [dict(rows[0], text="我还没定，先等等")]
        packet = compile_context(CompileInput(turn=turn, recent=alternate, candidates=linked))
        self.assertIn("与原话同源", packet.render()[-1]["content"])
        self.assertIn(c.snippet, packet.render()[-1]["content"])
        self.assertEqual(packet.notes["repeated_source_text"], 0)
        self.w.execute("UPDATE objects SET version=8 WHERE id=104")
        again = link_visible_sources(self.w, self.scope, rows, [c], before_ms=9)
        self.assertNotIn("recent_sources", again[0].provenance)
        self.assertNotIn("recent_sources", c.provenance)

    def test_legacy_nickname_only_remains_an_unconfirmed_attribution_in_history(self):
        from wxbot_studio.search import indexer
        self.w.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_name,sender_wxid,content,ts_ms,created_at)"
                       " VALUES('name-only',?,'安安','安安','周末带望远镜',7000,?)", (GROUP_A, TS))
        indexer.upsert_message_doc(self.index, msg_uid="name-only", group_scope_id=GROUP_A,
                                   content="周末带望远镜", ts_ms=7000, now=TS)
        hits = self.recall(plan(standalone_query="望远镜"))
        self.assertEqual(len(hits), 1)
        self.assertTrue(hits[0].provenance["nickname_only"])
        packet = compile_context(CompileInput(question="谁带望远镜", candidates=hits))
        self.assertIn("仅昵称，身份未核实", packet.render()[-1]["content"])
        self.assertIn("安安：周末带望远镜", packet.render()[-1]["content"])

    def _say(self, uid, stamp, body, *, parent="", sid=GROUP_A, actor="wxid_bean", indexed=False):
        from wxbot_studio.search import indexer
        self.w.execute(
            "INSERT INTO messages(msg_uid,group_scope_id,sender_name,sender_wxid,content,ts_ms,quote_uid,created_at)"
            " VALUES(?,?,?,?,?,?,?,?)", (uid, sid, "豆沙", actor, body, stamp, parent, TS))
        if indexed:
            indexer.upsert_message_doc(self.index, msg_uid=uid, group_scope_id=sid, content=body, ts_ms=stamp, now=TS)

    def _quoted_batch(self, **overrides):
        query = plan(standalone_query="山雀海报", filters=overrides.pop("filters", {}))
        args = dict(reply_subject="山雀海报", before_ms=9000, trigger_msg_uid="trigger")
        args.update(overrides)
        result = run_recall(RecallRequest(query, self.scope, GROUP_A, **args), world=self.w, index=self.index)
        self.assertFalse(result.notes.get("reply_check_error") or result.notes.get("source_check_error"), result.notes)
        return result

    def test_new_search_words_cannot_substitute_for_the_asked_subject(self):
        def message(uid, text):
            return excerpt(text, 0, len(text), uid=uid)

        need = SearchNeed(key="n", subject="北廊咖啡馆与九月手工课上课地址",
                          question="北廊咖啡馆是上课地址吗？", sources=("message",))
        target = message("question", "九月手工课还没订到地方。")
        guess = message("unrelated", "在北廊咖啡馆，已经订好。")
        batch = [target, guess]
        audit = {}
        kept = select_for_need(need, batch, question="九月手工课在哪儿？", audit=audit)
        self.assertEqual([c.msg_uid for c in kept], ["question"])
        self.assertEqual(audit.get("unanchored_expansions"), 1)
        for row in ({"quoted": False}, {"quoted": True, "is_self": True}):
            # 插话和机器人自己的推测不会变成提问人的依据。
            kept = select_for_need(need, batch, question="九月手工课在哪儿？",
                                   recent=[dict(row, text="难道是北廊咖啡馆？")])
            self.assertEqual([c.msg_uid for c in kept], ["question"])
        quoted = [{"text":"九月手工课的事。", "quoted":True}]
        self.assertEqual(len(select_for_need(need, batch, question="订到了？", recent=quoted)), 1)
        # 如果用户自己明确问了两个对象，或候选有显式引用，可以核对两者。
        self.assertEqual(len(select_for_need(need, batch, question="九月手工课去北廊咖啡馆？")), 2)
        linked = guess.model_copy(update={"provenance": dict(guess.provenance, reply_anchor="question")})
        self.assertEqual(len(select_for_need(need, [target,linked], question="九月手工课呢？")), 2)
        self.assertEqual(len(select_for_need(need, [guess], question="九月手工课呢？")), 1)

    def test_generic_confirmation_and_no_subject_cannot_bridge_different_events(self):
        need = SearchNeed(key="n", subject="风铃展排练最终安排", question="是否最终确定地点", sources=("message",))
        def sample(uid, text):
            return excerpt(text, 0, len(text), uid=uid)
        parent = sample("parent", "风铃展排练最终放在哪里，还没消息。")
        no_subject = sample("bare", "确定地点了，在门口。")
        common = sample("common", "最终确定了，北门。")
        hits = select_for_need(need, [parent, no_subject, common], question="风铃展排练最终确定没？")
        self.assertEqual([m.msg_uid for m in hits], ["parent"])
        self.assertEqual(len(select_for_need(need, [no_subject, common], question="有回复吗？")), 2)
        linked = common.model_copy(update={"provenance": dict(common.provenance, reply_anchor="parent")})
        self.assertEqual(len(select_for_need(need, [parent,linked], question="风铃展排练最终确定没？")), 2)

    def test_weak_message_overlap_retains_named_people_corrections_and_independent_details(self):
        def message(uid, text, actor="同学"):
            return excerpt(text, 0, len(text), uid=uid, actor=actor)

        need = SearchNeed(key="n", subject="南风码头布景帐篷",
                          question="小杏说存放地点怎么变更的", sources=("message",))
        matches = [
            message("old", "南风码头布景帐篷一开始存放在旧库"),
            message("new", "南风码头布景帐篷已经移走了"),
            message("owner", "南风码头的东西我带走了", actor="小杏"),
            message("details", "存放地点在二楼"),
            message("other", "南风码头的汽水不错"),
            message("related", "最终敲定在北门"),
            message("coincidence", "车票怎么退"),
        ]
        linked = matches[5]
        matches[5] = linked.model_copy(update={"provenance":dict(linked.provenance, reply_anchor="old")})
        audit = {}
        chosen = select_for_need(need, matches, audit=audit)
        self.assertEqual({c.msg_uid for c in chosen}, {"old","new","owner","details","related"})
        self.assertEqual(audit["weak_message_matches_dropped"], 2)
        self.assertEqual(len(select_for_need(need, matches[5:])), 2, "弱匹配之间不能互相排斥")
        multi = need.model_copy(update={"sources":("message","member")})
        self.assertEqual(len(select_for_need(multi, matches)), len(matches))

    def test_historical_replies_require_an_explicit_visible_target(self):
        self._say("secret-parent", 4800, "山雀海报要挂在哪？", indexed=True)
        self._say("neighbor", 4801, "南边。")
        self._say("secret-child", 5500, "东墙。", parent="secret-parent")
        self._say("deeper", 5600, "下层回复", parent="secret-child")
        for key, stamp, options in (
            ("foreign", 5700, {"sid": GROUP_B}), ("bot", 5800, {"actor": "wxid_owner"}),
            ("trigger", 6000, {}), ("same", 9000, {}), ("later", 9100, {}),
            ("earlier", 4700, {}), ("tied", 4800, {}),
        ):
            self._say(key, stamp, "不应入选", parent="secret-parent", **options)
        result = self._quoted_batch()
        self.assertEqual({c.msg_uid for c in result.candidates}, {"secret-parent", "secret-child"})
        self.assertEqual(result.channel_counts["reply"], 1)
        self.assertEqual(result.notes["direct_replies"], 1)
        packet = compile_context(CompileInput(question="具体呢？", candidates=result.candidates))
        text = packet.render()[-1]["content"]
        self.assertIn("引用回复 历史1", text)
        self.assertLess(text.index("山雀海报"), text.index("东墙"))
        self.assertNotIn("secret-", text)
        self.assertNotIn("南边", text)
        self.assertNotIn("不应入选", text)
        only_reply = [c for c in result.candidates if c.msg_uid == "secret-child"]
        packet = compile_context(CompileInput(question="具体呢？", candidates=only_reply))
        self.assertEqual(packet.notes["unpaired_replies"], 1)
        self.assertNotIn("东墙", packet.render()[-1]["content"])

    def test_historical_reply_never_broadens_a_bounded_query_or_literal_lookup(self):
        self._say("root", 4800, "山雀海报送哪？", indexed=True)
        self._say("child", 5200, "门口。", parent="root")
        for settings in ({"reply_subject": ""}, {"reply_subject":"完全不同"}, {"locate_literal":True},
                         {"filters": {"time_to_ms":5199}}, {"filters": {"time_from_ms":4801}},
                         {"catalogue_ids": ()}, {"before_ms":None}):
            batch = self._quoted_batch(**settings)
            self.assertNotIn("child", {c.msg_uid for c in batch.candidates}, settings)
        self.assertEqual(SearchNeed(key="n1", subject="山雀海报", question="送哪？", sources=("chapter",)).reply_subject, "")
        self.assertEqual(SearchNeed(key="n1", subject="山雀海报", question="送哪？", sources=("message",),
                                    edition="1.0").reply_subject, "")

    def test_historical_reply_can_also_match_fts_without_duplication(self):
        self._say("top", 4000, "谁做了山雀海报？", indexed=True)
        self._say("answer", 4400, "山雀海报是小宇做的。", parent="top", indexed=True)
        batch = self._quoted_batch()
        self.assertEqual([c.msg_uid for c in batch.candidates].count("answer"), 1)
        hit = next(c for c in batch.candidates if c.msg_uid == "answer")
        self.assertEqual(hit.provenance["reply_anchor"], "top")
        self.assertEqual(hit.channel.value, "fts")
        self.assertEqual(hit.raw_score_name, "bm25")
        self.assertEqual(batch.channel_counts["reply"], 0)
        n = SearchNeed(key="n1", subject="山雀海报", question="谁做的", sources=("message",))
        p = SearchPlan(intent="lookup", standalone_query="谁做的", needs=(n,))
        result, = view_trials.collect(self.w, self.index, self.scope, p, 9000)
        self.assertEqual(result[2].notes["direct_replies"], 1)

    def test_reply_lookup_is_bounded_even_in_long_conversations(self):
        self._say("root", 3000, "山雀海报什么时候到？", indexed=True)
        for i in range(1, 515):
            self._say(f"child-{i}", 3000+i, "消息", parent="root" if i in {1,4,512,513} else "")
        batch = self._quoted_batch()
        self.assertEqual({c.msg_uid for c in batch.candidates}, {"root", "child-1", "child-512"})
        self.assertEqual(batch.notes["reply_overflow"], 1)

    def test_episodes_use_actual_summary_and_entire_interval(self):
        self.w.execute("UPDATE episodes SET summary='原库里带标点，讨论已结束。' WHERE object_id=107")
        def find(**bounds):
            return [c for c in self.recall(plan(standalone_query="龙王传说", filters=bounds,
                                                target_types=("episode",))) if c.object_id == "107"]
        active = find(time_from_ms=5000, time_to_ms=6000)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0].snippet, "原库里带标点，讨论已结束。")
        text = compile_context(CompileInput(episodes=active)).render()[0]["content"]
        self.assertIn("情景摘要", text)
        self.assertIn("00:00:05.000Z", text)
        self.assertIn("00:00:06.000Z", text)
        self.assertFalse(find(time_from_ms=5001))
        self.assertFalse(find(time_to_ms=5999))

    def test_exact_prefix_is_only_a_locator_and_compatible_alias_is_retained(self):
        need = SearchNeed(key="n", subject="星桥", question="报名时间", sources=["entity"])
        wrong = exact(9, title="星桥纪事", reasons=("entity_name:prefix",))
        alias = exact(10, title="天桥", reasons=("entity_name:alias",))
        kept = select_for_need(need, [wrong, exact(), alias])
        self.assertEqual({i.title for i in kept}, {"星桥", "天桥"})
        self.assertEqual(select_for_need(need, [wrong])[0].title, "星桥纪事")
        relevant = wrong.model_copy(update={"snippet": "星桥报名时间是周五"})
        self.assertEqual(len(select_for_need(need, [relevant, exact()])), 2)

    def test_exact_name_does_not_displace_original_or_fill_a_missing_quote(self):
        first = SearchNeed(key="n", subject="星桥", question="报名时间", sources=["message"])
        second = first.model_copy(update={"key": "m"})
        p = SearchPlan(intent="lookup", standalone_query="谁说的", needs=(first, second))
        self.assertEqual(len(p.local_plans()), 1)
        msg = "星桥报名时间是明早"
        audit = {}
        selected = select_for_need(first, [exact(), excerpt(msg, 0, len(msg))], peers=p.needs, audit=audit)
        self.assertEqual(len(selected), 1)
        self.assertEqual(audit, dict(exact_reviewed=1, exact_excluded=1))
        packet = compile_context(CompileInput(candidates=selected, plan=p), max_assets=1)
        self.assertFalse(packet.notes["missing_need_positions"])
        self.assertFalse(packet.notes["missing_originals"])
        self.assertEqual(packet.notes["selected_need_keys"], ["m", "n"])
        only = select_for_need(first, [exact()], peers=p.needs)
        packet = compile_context(CompileInput(candidates=only, plan=p))
        self.assertIn("【原文缺口】", packet.render()[-1]["content"])
        self.assertEqual(len(packet.notes["missing_originals"]), 2)
        self.assertEqual(len(packet.by_section()["background"]), 1)

    def test_no_record_of_a_change_cannot_confirm_a_new_version(self):
        need = SearchNeed(key="n", subject="星桥", question="新版报名时间改了吗", sources=["entity"])
        p = SearchPlan(intent="lookup", standalone_query="星桥新版是否变了", needs=(need,))
        before = exact(text="去年星桥的报名时间为周六")
        packet = compile_context(CompileInput(question="那今年还是这样？", plan=p,
                                              candidates=select_for_need(need, [before])))
        prompt = packet.render()[-1]["content"]
        self.assertIn("去年星桥的报名时间为周六", prompt)
        self.assertIn("先说新情况尚未确认", prompt)
        self.assertNotIn("【原文范围】", compile_context(CompileInput(question="嗨")).render()[0]["content"])

    def test_message_hits_combine_disjoint_windows_and_coalesce_overlap(self):
        raw = "北门签到，中间一段，南门散场"
        a = excerpt(raw, 0, 4, key="join")
        b = excerpt(raw, len(raw)-4, len(raw), key="end")
        overlap = excerpt(raw, 2, 5)
        pkt = compile_context(CompileInput(candidates=[b, a, overlap]), max_assets=1)
        self.assertEqual(len(pkt.items), 1)
        item = pkt.items[0]
        self.assertEqual(item.provenance["source_ranges"], [[0, 5], [len(raw)-4, len(raw)]])
        self.assertEqual(item.content.count("签到"), 1)
        self.assertLess(item.content.index("北门"), item.content.index("南门"))
        self.assertIn("中间有省略", item.content)
        self.assertNotIn("中间一段", item.content)
        self.assertNotIn("span_start", item.provenance)
        self.assertEqual(pkt.notes["selected_need_keys"], ["end", "join", "k"])
        full = compile_context(CompileInput(candidates=[a, b, excerpt(raw, 3, len(raw)-3)]))
        self.assertIn(raw, full.items[0].content)
        self.assertTrue(full.items[0].provenance["complete"])
        self.assertNotIn("中间有省略", full.items[0].content)
        # Equal text from independent messages is not evidence of a common origin.
        tied = compile_context(CompileInput(candidates=[excerpt(raw, 0, 4, uid="b", actor="小林", order=0), a]))
        self.assertEqual(len(tied.items), 2)
        self.assertIn("小林", tied.items[0].content)
        self.assertIn("同刻先后不明", tied.items[1].content)

    def test_governance_review_has_final_say_over_a_name_only_match(self):
        first, second = exact(), exact(9, text="时间待定")
        source = view_trials.Trial({c.identity:c for c in (first, second)}, [], {},
                                   compile_context(CompileInput()), False)
        def review(action, picks):
            decision = semantic_trial.Review(action, picks)
            return semantic_trial.compile_selection(source, [first, second], decision, question="时间？",
                plan=plan(), scope=self.scope, recent=[])
        for action in ("gap", "clarify", "skip"):
            result = review(action, ())
            self.assertEqual(result.included, [])
            self.assertEqual(result.packet.notes["exact_excluded"], 2)
        result = review("partial", ((2, "correction"),))
        self.assertEqual(result.included, [second.identity])
        self.assertIn("更正线索", result.packet.items[0].content)
        both = review("use", ((1, "conflict"), (2, "conflict")))
        self.assertEqual(both.packet.render()[0]["content"].count("有冲突"), 2)
        self.assertNotIn("review_reason", first.provenance)

    def test_approved_data_and_web_are_unaffected_by_future_revisions(self):
        src = exact().model_copy(update={"scope_id": ACCOUNT_ID})
        outsider = exact(9, text="不能跨群").model_copy(update={"scope_id": GROUP_B})
        web = RecallCandidate(channel="web", identity="web:x", scope_id=GROUP_A,
                              title="外网", snippet="仅供参考")
        pkt = compile_context(CompileInput(
            question="现在呢", turn=TurnInfo(asker="阿岚"), scope_set=self.scope, candidates=[src, outsider, web],
            plan=plan(need_web=True), recent=[dict(text="聊天中", ts_ms=7, msg_uid="r")]))
        self.assertEqual(pkt.sections_present(), ("persona","background","recent_timeline","web_evidence","turn_info"))
        self.assertEqual(pkt.notes["scope_dropped"], 1)
        self.assertNotIn("不能跨群", pkt.render()[-1]["content"])
        self.assertTrue(pkt.has_untrusted())
        self.assertTrue(all("tools" not in m for m in pkt.render()))


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.errors) + len(result.failures)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
