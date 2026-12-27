"""Historical group utterances are not fabricated turns. Test only in temporary databases."""

import json
import re
import unittest
from unittest.mock import patch

from test_admin_app import db, NOW
from test_studio import fixture
from wxbot_studio.search.indexer import upsert_message_doc
from wxbot_studio.search.engine import RecallRequest, run_recall
from wxbot_studio.search.plan import SearchPlan
from wxbot_studio.context.grounding import resolve_scopes
from wxbot_studio.storage import worklog
from wxbot_studio.core.message_text import visible
from wxbot_studio.pipeline.gate import evaluate_incoming
from wxbot_studio.curator import manifest, ordered_sources
from wxbot_studio.search import indexer


BASE = 1700000000000
TEXT = "夜里的老车站还有一盏灯。翻过那本被雨打湿的册子，云帆看到末行写着等到潮水退去再回来。"


class DiscussionTests(unittest.TestCase):
    def setUp(self):
        temp, self.client, _ = fixture()
        self.addCleanup(self.client.close)
        self.path = temp / "world.db"
        self.world = db.connect(self.path)
        self.idx = db.connect(temp / "index.db")
        self.addCleanup(self.world.close)
        self.addCleanup(self.idx.close)
        html = self.client.get("/studio").text
        for name in ("discussions.js", "discussions.css"):
            self.assertIn("/static/" + name, html)
            self.assertEqual(self.client.get("/static/" + name).status_code, 200)
        self.headers = {
            "origin": str(self.client.base_url).rstrip("/"),
            "x-csrf-token": re.search('name="csrf-token" content="([^"]+)"', html)[1],
        }
        self.world.execute(
            "UPDATE messages SET content='《示例作品05》里有个老车站' WHERE msg_uid='m:test:1'"
        )
        self.world.execute("UPDATE chapters SET content=? WHERE object_id=3", (TEXT,))

    def add(
        self,
        uid,
        stamp,
        text,
        *,
        sender="原提问人",
        wxid="wxid_testuser",
        quote="",
        room=2,
    ):
        self.world.execute(
            "INSERT INTO messages(msg_uid,group_scope_id,ts_ms,sender_name,sender_wxid,content,quote_uid,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (uid, room, stamp, sender, wxid, text, quote, NOW),
        )
        upsert_message_doc(
            self.idx,
            msg_uid=uid,
            group_scope_id=room,
            ts_ms=stamp,
            content=text,
            now=NOW,
        )

    def call(self, action, *, status=200, department="discussions", **kw):
        response = self.client.post(
            "/api/" + department + "/" + action,
            json={"account": 3, "room": 2, **kw},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, status, response.text[:260])
        self.assertIn("no-store", response.headers["cache-control"])
        return response.json()

    def find(self, value):
        rows = self.call("find", query=value)["rows"]
        return next(r["ref"] for r in rows if r["text"] == value)

    def test_packet_rendering_preserves_position_and_a_verified_reference(self):
        group = self.world.execute(
            "select wx_group_id from groups where scope_id=2"
        ).fetchone()[0]
        media = (
            '<msg><emoji fromusername="wxid_hidden" cdnurl="private-address" /></msg>'
        )
        self.add("quoted", BASE + 1300, "第二个呢")
        self.add("decoy", BASE + 2000, media)
        xml = f"""<?xml version="1.0"?><msg><appmsg><title><![CDATA[原来的那一段 & 后来呢]]></title><type>57</type>
                <refermsg><type>1</type><fromusr>{group}</fromusr><chatusr>wxid_testuser</chatusr><createtime>{BASE // 1000 + 1}</createtime>
                <content>第二个呢</content><msgsource>private-address</msgsource></refermsg></appmsg></msg>"""
        self.add("question", BASE + 4000, xml)
        ref = self.find("原来的那一段 & 后来呢")
        shown = self.call("open", ref=ref)
        self.assertEqual(
            [row["text"] for row in shown["rows"][-2:]], ["第二个呢", "[表情]"]
        )
        self.assertTrue(shown["rows"][-2]["quoted"])
        self.assertIsNone(shown["rows"][-1]["ref"])
        self.assertNotIn("private-address", str(shown))
        self.assertNotIn("<appmsg>", str(shown))
        self.assertEqual(self.call("find", query="private-address")["rows"], [])
        replay = self.call("replay", ref=ref, window=shown["window"])
        self.assertIn("原来的那一段 & 后来呢", replay["past"]["context"])
        self.assertNotIn("wxid_", str(replay))
        self.assertNotIn("private-address", str(replay))
        q = self.call("open", department="cases", trace=ref)
        self.assertEqual(q["question"], "原来的那一段 & 后来呢")
        self.assertEqual(
            self.world.execute(
                "SELECT content FROM messages WHERE msg_uid='question'"
            ).fetchone()[0],
            xml,
        )
        self.assertEqual(
            self.world.execute(
                "SELECT quote_uid FROM messages WHERE msg_uid='question'"
            ).fetchone()[0],
            "",
        )
        # Two plausible originals cannot turn a quotation into an authoritative match.
        self.add("ambiguous", BASE + 1700, "第二个呢")
        rows = self.call("open", ref=ref)["rows"]
        self.assertFalse(any(row["quoted"] for row in rows))
        self.assertEqual(
            self.idx.execute(
                "SELECT tokenized_content FROM message_docs WHERE msg_uid='decoy'"
            ).fetchone()[0],
            "",
        )
        self.assertNotIn(
            "private",
            self.idx.execute(
                "SELECT tokenized_content FROM message_docs WHERE msg_uid='question'"
            ).fetchone()[0],
        )
        resolution = resolve_scopes(self.world, account_scope_id=3, group_scope_id=2)
        seen, _ = manifest.collect(
            self.world,
            resolution.scope_set,
            {"begin": BASE + 2000, "end": BASE + 5000, "batches": 2},
            set(),
        )
        self.assertEqual(
            [p.text for group in seen for p in group],
            ["[表情]", "原来的那一段 & 后来呢"],
        )
        for batch in seen:
            manifest.verify_batch(self.world, resolution.scope_set, batch)

    def test_only_visible_title_can_trigger_a_reply(self):
        xml = "<msg><appmsg><title>其他事情</title><type>57</type><refermsg><content>@助手 隐藏文字</content></refermsg></appmsg></msg>"
        self.assertFalse(
            evaluate_incoming({"content": xml}, reply_names=("助手",)).should_reply
        )
        good = xml.replace("其他事情", "@助手 后面的呢")
        answer = evaluate_incoming({"content": good}, reply_names=("助手",))
        self.assertTrue(answer.should_reply)
        self.assertEqual(answer.question, "后面的呢")
        for frame in [
            '<msg><emoji id="tag">',
            '<?xml version="1.0"?><msg><appmsg/>',
            "<!DOCTYPE msg><msg><appmsg/></msg>",
            '<msg><emoji desc="@助手 说话"/></msg>',
            "<msg><appmsg><title>暴露</title><title>内容</title><type>57</type></appmsg></msg>",
            "<msg>" + "x" * 300000 + "</msg>",
        ]:
            self.assertFalse(visible(frame).spoken)
            self.assertFalse(
                evaluate_incoming(
                    {"content": frame}, require_mention=False
                ).should_reply
            )
        plain = "  这行文字保留 <msg> 符号和空格。  "
        self.assertEqual(visible(plain).text, plain)

    def test_hidden_payload_hit_in_a_stale_index_cannot_enter_a_reply(self):
        packet = "<msg><appmsg><title>可见问题</title><type>57</type><refermsg><content>元数据巧合</content></refermsg></appmsg></msg>"
        self.add("packet", BASE + 11, packet)
        upsert_message_doc(
            self.idx,
            msg_uid="packet",
            group_scope_id=2,
            ts_ms=BASE + 11,
            content="元数据巧合 可见问题",
        )
        scope = resolve_scopes(
            self.world, account_scope_id=3, group_scope_id=2
        ).scope_set

        def probe(q):
            request = RecallRequest(
                SearchPlan(intent="test", standalone_query=q),
                scope,
                2,
                before_ms=BASE + 30,
                trigger_msg_uid="ask",
                messages_only=True,
            )
            return [
                c
                for c in run_recall(
                    request, world=self.world, index=self.idx
                ).candidates
                if c.msg_uid == "packet"
            ]

        self.assertEqual(probe("元数据巧合"), [])
        self.assertEqual(probe("可见问题")[0].snippet, "可见问题")
        self.assertEqual(probe("可见问题")[0].provenance["span_field"], "appmsg.title")

    def numbered(self, actor="wxid_testuser"):
        texts = {}
        for i, term in enumerate(("花箱", "桌布", "手册"), 1):
            texts[i] = (
                str(i)
                + "故乡旧市集的"
                + term
                + "，"
                + "".join(
                    f"第{n}天，颜色各异的小{term}放在南边第{n + i}间铺子里，旁人经过总是要停下脚步。"
                    for n in range(1, 12)
                )
            )
            self.add(f"seq{i}", BASE + 100 * i, texts[i], wxid=actor)
        for n, oid in ((1, 2), (3, 3)):
            content = texts[n]
            if n == 1:
                content = content[:127] + content[107:]
            self.world.execute(
                "UPDATE chapters SET order_no=?,content=? WHERE object_id=?",
                (n, content, oid),
            )
            indexer.write_object_chunks(
                self.idx,
                object_id=oid,
                scope_id=2,
                source_version=1,
                header=f"第{n}章",
                body=content,
                now=NOW,
            )
        self.add("ask", BASE + 420, "你刚刚没有说全")
        self.add("bot-answer", BASE + 510, "不应当用在之前的检索里", wxid="wxid_bot")
        self.add("ask2", BASE + 620, "那另一件呢")
        self.add("other-ask", BASE + 820, "另一个人的话", wxid="wxid_other")
        self.add("outside", BASE + 1210000, "二十分钟以后")
        return texts

    def test_ordered_posts_are_checked_in_memory_then_replayed_on_later_utterances(
        self,
    ):
        texts = self.numbered()
        topic = self.call("catalogue", target=1)["items"][0]
        self.assertTrue(topic["ordered"])
        run = self.call("series", target=1)["runs"][0]
        self.assertEqual([r["order"] for r in run["rows"]], [1, 2, 3])
        self.assertEqual(
            [r["status"] for r in run["rows"]], ["repeat", "missing", "exact"]
        )
        self.assertEqual([r["eligible"] for r in run["rows"]], [False, True, False])
        self.assertNotIn(texts[2], str(run))
        initial = self.world.total_changes, self.idx.total_changes
        with patch(
            "wxbot_studio.admin.data_studio._ai_plan", side_effect=AssertionError
        ):
            result = self.call("test-order", target=1, version=run["version"], number=2)
            self.assertEqual(len(result["tests"]), 4)
            self.assertNotIn(texts[2], str(result))
            natural = self.call(
                "replay-series", target=1, version=run["version"], recent=150
            )
        self.assertEqual(
            (natural["posts"], natural["missing"], natural["cleaned"]), (3, 1, 1)
        )
        self.assertEqual(
            [r["post"]["text"] for r in natural["rows"]],
            ["你刚刚没有说全", "那另一件呢"],
        )
        self.assertEqual([r["inside"] for r in natural["rows"]], [3, 3])
        self.assertEqual(natural["rows"][1]["recent"] - natural["rows"][0]["recent"], 2)
        self.assertEqual((self.world.total_changes, self.idx.total_changes), initial)
        self.assertEqual(
            self.world.execute(
                "SELECT count(*) FROM chapters WHERE order_no=2"
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.world.execute(
                "SELECT length(content) FROM chapters WHERE object_id=2"
            ).fetchone()[0],
            len(texts[1]) + 20,
        )
        self.assertEqual(
            self.world.execute("SELECT count(*) FROM proposals").fetchone()[0], 0
        )
        self.call("test-order", target=1, number=1, version=run["version"], status=409)
        self.world.execute(
            "UPDATE messages SET content=content||'更正' WHERE msg_uid='seq2'"
        )
        self.call("test-order", target=1, number=2, version=run["version"], status=409)
        self.call("replay-series", target=1, version=run["version"], status=409)

    def sequence_task(self, verdict="support"):
        from wxbot_studio.curator.manual import Manual
        from wxbot_studio.core.config import Config

        texts = self.numbered()
        stream = self.call("series", target=1)["runs"][0]
        cfg = Config(
            raw=dict(
                paths=dict(
                    world_db=str(self.path), index_db=str(self.path.parent / "index.db")
                )
            ),
            base_dir=self.path.parent,
            sources=(),
        )
        calls = []

        def model(messages):
            self.assertNotIn("不应当用在之前的检索里", str(messages))
            self.assertNotIn("wxid_testuser", str(messages))
            calls.append(messages)
            if len(calls) == 1:
                response = dict(
                    decision=verdict,
                    basis="三段均围绕市集与铺子延续，序号相邻。",
                    positives=["市集的桌布放在哪边", "桌布出现在哪个铺子"]
                    if verdict == "support"
                    else [],
                    negatives=["手册在哪一间"] if verdict == "support" else [],
                )
            else:
                response = {"matches": [False for _ in range(3)]}
            return dict(
                content=json.dumps(response, ensure_ascii=False),
                usage=dict(total_tokens=100),
            )

        visit = Manual(cfg, llm=model, spawn=lambda fn: fn())
        body = dict(
            account=3,
            room=2,
            model=manifest.MODEL,
            mode="range",
            sequence=dict(work=1, order=2, version=stream["version"]),
        )
        return visit, body, texts, calls

    def create_sequence(self, verdict="support"):
        visit, body, texts, calls = self.sequence_task(verdict)
        pre = visit.request("preview", body)
        self.assertEqual(pre["selected"], 3)
        self.assertFalse(calls)
        self.assertEqual([p["order"] for p in pre["sequence"]["posts"]], [1, 2, 3])
        self.assertNotIn("wxid_testuser", str(pre))
        start = dict(body, token=pre["token"], consent=True)
        job = visit.request("start", start)
        self.assertEqual(job, visit.request("start", start))
        ref = dict(account=3, room=2, id=job["id"])
        h = visit.request("detail", ref)
        self.assertEqual(h["status"], "completed", h["summary"])
        self.assertEqual(h["processed"], 3)
        with worklog.open_work(self.path) as c:
            self.assertEqual(
                c.execute("SELECT count(*) FROM receipts").fetchone()[0], 0
            )
        return visit, ref, h, texts, calls

    def test_sequence_draft_preserves_exact_text_and_attaches_only_middle(self):
        from wxbot_studio.ontology import approval

        visit, ref, h, texts, calls = self.create_sequence()
        self.assertLessEqual(len(calls), 4)
        self.assertEqual(len(h["drafts"]), 1)
        draft = h["drafts"][0]
        self.assertEqual(draft["after"]["content"], texts[2])
        self.assertEqual([x["uid"] for x in draft["evidence"]], ["seq2"])
        self.assertIn("whole", draft["trial"])
        self.assertFalse(
            self.world.execute(
                "SELECT id FROM proposals WHERE run_id=?", (ref["id"],)
            ).fetchall()
        )
        pid = visit.request("submit", dict(ref, index=0))["proposal_id"]
        self.assertEqual(
            pid, visit.request("submit", dict(ref, index=0))["proposal_id"]
        )
        result = approval.approve(self.world, pid, allowed_scope_ids=[2])
        self.assertTrue(result.ok, result)
        oid, body = self.world.execute(
            "SELECT object_id,content FROM chapters WHERE work_object_id=1 AND order_no=2"
        ).fetchone()
        self.assertEqual(body, texts[2])
        self.assertEqual(
            [
                r[0]
                for r in self.world.execute(
                    "SELECT msg_uid FROM object_sources WHERE object_id=?", (oid,)
                )
            ],
            ["seq2"],
        )

    def test_sequence_prevents_wrong_scope_changed_sides_and_mixed_inputs(self):
        visit, body, _, calls = self.sequence_task()
        pre = visit.request("preview", body)
        for changes in (
            dict(room=1),
            dict(model="local"),
            dict(task="随意处理"),
            dict(batches=5),
            dict(sequence=dict(body["sequence"], order=True)),
            dict(sequence=dict(body["sequence"], order=1)),
        ):
            with self.assertRaises(manifest.Problem):
                visit.request("preview", dict(body, **changes))
        self.world.execute(
            "UPDATE messages SET content=content||'已修改' WHERE msg_uid='seq1'"
        )
        with self.assertRaises(manifest.Problem):
            visit.request("start", dict(body, consent=True, token=pre["token"]))
        self.assertFalse(calls)

    def test_sequence_refuses_uncertain_or_stale_membership_before_submit(self):
        visit, ref, h, _, _ = self.create_sequence("unsure")
        self.assertFalse(h["drafts"])
        with self.assertRaises(manifest.Problem):
            visit.request("submit", dict(ref, index=0))

    def test_changed_sequence_context_is_blocked_at_submission(self):
        visit, ref, h, _, _ = self.create_sequence()
        self.world.execute(
            "UPDATE messages SET sender_name='更正' WHERE msg_uid='seq3'"
        )
        self.assertTrue(visit.request("detail", ref)["source_stale"])
        with self.assertRaises(manifest.Problem):
            visit.request("submit", dict(ref, index=0))

    def test_changed_sequence_context_is_blocked_at_approval(self):
        from wxbot_studio.ontology import approval

        visit, ref, h, _, _ = self.create_sequence()
        pid = visit.request("submit", dict(ref, index=0))["proposal_id"]
        self.world.execute(
            "UPDATE messages SET sender_name='更正' WHERE msg_uid='seq1'"
        )
        self.assertFalse(approval.approve(self.world, pid, allowed_scope_ids=[2]).ok)
        self.assertFalse(
            self.world.execute(
                "SELECT 1 FROM chapters WHERE work_object_id=1 AND order_no=2"
            ).fetchone()
        )

    def test_changed_neighbor_version_blocks_approval(self):
        from wxbot_studio.ontology import approval

        visit, ref, h, _, _ = self.create_sequence()
        pid = visit.request("submit", dict(ref, index=0))["proposal_id"]
        self.world.execute("UPDATE objects SET version=version+1 WHERE id=2")
        self.assertFalse(approval.approve(self.world, pid, allowed_scope_ids=[2]).ok)

    def test_nickname_non_authority_archived_orders_and_duplicate_messages(self):
        self.numbered("原提问人")
        self.assertFalse(self.call("series", target=1)["runs"])
        self.world.execute(
            "UPDATE messages SET sender_wxid='wxid_person' WHERE msg_uid IN ('seq1','seq2','seq3')"
        )
        self.world.execute(
            "INSERT INTO objects (id,object_type,scope_id,status,version,created_at,updated_at) VALUES(88,'chapter',2,'archived',1,?,?)",
            (NOW, NOW),
        )
        self.world.execute(
            "INSERT INTO chapters (object_id,scope_id,work_object_id,order_no,title,content) VALUES(88,2,1,2,'旧版','历史片段')"
        )
        record = self.call("series", target=1)["runs"][0]["rows"][1]
        self.assertEqual(record["status"], "archived")
        self.assertFalse(record["eligible"])
        self.call("series", target=3, status=404)
        self.call("series", target=1, room=1, status=403)

    def test_manual_followup_can_be_later_or_from_someone_else_without_future_evidence(
        self,
    ):
        self.numbered()
        version = self.call("series", target=1)["runs"][0]["version"]
        for question in ("另一个人的话", "二十分钟以后"):
            ref = self.find(question)
            opened = self.call("open", ref=ref)
            compared = self.call(
                "replay-series",
                target=1,
                version=version,
                recent=100,
                ref=ref,
                window=opened["window"],
            )
            self.assertEqual(len(compared["rows"]), 1)
            actual = compared["rows"][0]
            self.assertEqual(actual["post"]["text"], question)
            for step in ("base", "gap", "clean"):
                self.assertEqual(
                    len(actual[step]["passages"]), actual[step]["selected"]
                )
                self.assertNotIn(question, str(actual[step]["passages"]))
            self.call(
                "replay-series",
                target=1,
                version=version,
                recent=100,
                ref=ref,
                window="wrong",
                status=409,
            )
        prior_ref = self.find("纸飞机记录2")
        opened = self.call("open", ref=prior_ref)
        self.call(
            "replay-series",
            target=1,
            version=version,
            recent=100,
            ref=prior_ref,
            window=opened["window"],
            status=409,
        )
        self.call(
            "replay-series", target=1, version=version, recent=100, ai=True, status=400
        )
        fake = self.call("series", target=1)["runs"][0]["rows"][2]["ref"]
        self.call(
            "replay-series",
            target=1,
            version=version,
            ref=fake,
            window=self.call("open", ref=fake)["window"],
            status=409,
        )

    def test_same_timestamp_and_bot_leads_are_not_explicit_matches(self):
        self.add("bot", BASE + 200, "半小时后还要讲示例作品05", wxid="wxid_bot")
        self.add("tie", BASE + 200, "这两句同时到")
        self.add("untitled", BASE + 300, "然后呢")
        self.add("named", BASE + 400, "示例作品05里谁先走")
        self.world.execute(
            "UPDATE messages SET content='无关' WHERE msg_uid='m:test:1'"
        )
        data = self.call("find", target=1, match="prior")
        self.assertEqual([r["text"] for r in data["rows"]], ["然后呢"])
        self.assertTrue(data["rows"][0]["lead"]["bot"])
        self.assertEqual(data["rows"][0]["lead"]["distance"], 2)
        self.assertEqual(
            self.call("open", ref=data["rows"][0]["ref"])["question"]["text"], "然后呢"
        )
        self.assertEqual(
            [r["text"] for r in self.call("find", target=1)["rows"]],
            ["示例作品05里谁先走"],
        )

    def test_repeated_text_is_a_lead_only_after_complete_alignment(self):
        base = "1 前半段，" + TEXT * 5 + "完结"
        self.assertEqual(
            ordered_sources.classify(base, base.replace("，", ",")), ("format", 0)
        )
        self.assertEqual(
            ordered_sources.repeated_chars("prefixABCtail", "prefixABCABCtail"), 3
        )
        self.assertEqual(
            ordered_sources.repeated_chars("prefixABCtail", "prefixABCABCother"), 0
        )
        self.assertEqual(
            ordered_sources.repeated_chars("prefixABCtail", "prefixXYABCtail"), 0
        )
        self.assertNotEqual(
            ordered_sources.classify(base, base + "接下来是另一版的补记")[0], "repeat"
        )

    def test_arbitrary_statement_excludes_later_and_simultaneous_content(self):
        self.add("ask", BASE + 100, "那后面呢")
        self.add("same", BASE + 100, "同刻不能提前出现")
        self.add("ref", BASE + 101, "后文拿来对答案")
        self.add("bot", BASE + 102, "机器人的回话", wxid="wxid_bot")
        ref = self.find("那后面呢")
        self.assertNotIn("机器人的回话", str(self.call("find")))
        original = self.call("open", ref=ref)
        self.assertEqual(original["same"], 1)
        self.assertEqual(len(original["rows"]), 3)
        for phrase in ["后文拿来对答案", "同刻不能提前出现", "wxid_", "m:test:"]:
            self.assertNotIn(phrase, str(original))
        later = self.call("later", ref=ref)["rows"]
        self.assertEqual([r["text"] for r in later], ["后文拿来对答案", "机器人的回话"])
        self.assertIsNone(later[-1]["ref"])
        self.assertEqual(
            self.call("open", ref=later[0]["ref"])["question"]["text"], "后文拿来对答案"
        )
        with patch(
            "wxbot_studio.admin.data_studio._ai_plan", side_effect=AssertionError
        ):
            preview = self.call(
                "replay", ref=ref, window=original["window"], cue="老车站"
            )
        for name in ("past", "current", "assisted"):
            self.assertIn("那后面呢", preview[name]["context"])
            self.assertNotIn("后文拿来对答案", str(preview[name]))
            self.assertNotIn("同刻不能提前出现", str(preview[name]))
            self.assertEqual(preview[name]["recent"], 3)
        self.call(
            "replay",
            ref=ref,
            window=original["window"],
            cue="后文拿来对答案",
            status=400,
        )
        self.call("replay", ref=ref, window=original["window"], ai=True, status=400)

    def test_raw_history_has_no_catalogue_data_or_later_messages(self):
        self.add("before", BASE + 10, "过去的示例作品05旧讨论")
        self.add("ask", BASE + 11, "《示例作品05》第二章")
        self.add("after", BASE + 12, "后来才说的示例作品05第二章内容")
        ref = self.find("《示例作品05》第二章")
        detail = self.call("open", ref=ref)
        result = self.call("replay", ref=ref, window=detail["window"])
        self.assertTrue(any(c["object"] == 3 for c in result["current"]["cards"]))
        self.assertTrue(result["past"]["cards"])
        self.assertTrue(
            all(
                c["kind"] == "群聊" and c["object"] is None and c["at"] < BASE + 11
                for c in result["past"]["cards"]
            )
        )
        self.assertNotIn("后来才说", str(result))
        self.assertNotIn(TEXT, str(result["past"]))

    def test_manual_exclusion_has_matched_baseline_and_preserves_literal_chat(self):
        name = "示例作品05"
        # Shared fixture has a placeholder chunk without its FTS row. Match the real write precondition.
        self.idx.execute("INSERT INTO fts_chunks(fts_chunks) VALUES('rebuild')")
        self.world.execute(
            "UPDATE works SET overview='示例作品05 车站的蓝色指示灯' WHERE object_id=1"
        )
        indexer.write_object_chunks(
            self.idx,
            object_id=1,
            scope_id=2,
            header=name,
            body="示例作品05 车站的蓝色指示灯",
            now=NOW,
        )
        self.world.execute(
            "UPDATE entities SET domain='南岸',summary='车站还有橙色的时钟' WHERE object_id=4"
        )
        indexer.write_object_chunks(
            self.idx,
            object_id=4,
            scope_id=2,
            header="南岸",
            body="车站还有橙色的时钟",
            now=NOW,
        )
        self.add("before", BASE + 10, "刚才在聊示例作品05")
        question = "除了示例作品05，其他车站还有什么？"
        self.add("ask", BASE + 90, question)
        self.add("later", BASE + 100, "后来才提到的车站")
        ref = self.find(question)
        before = self.call("open", ref=ref)
        with patch(
            "wxbot_studio.admin.data_studio._ai_plan", side_effect=AssertionError
        ):
            compared = self.call(
                "replay", ref=ref, window=before["window"], exclude=name
            )
        self.assertEqual(compared["exclude"], name)
        self.assertIsNone(compared["assisted"])
        self.assertIn(1, [c["object"] for c in compared["current"]["cards"]])
        self.assertNotIn(1, [c["object"] for c in compared["excluded"]["cards"]])
        self.assertIn(4, [c["object"] for c in compared["excluded"]["cards"]])
        for arm in ("past", "current", "excluded"):
            content = compared[arm]["context"]
            self.assertIn("刚才在聊示例作品05", content)
            self.assertIn(question, content)
            self.assertNotIn("后来才提到", content)
            self.assertEqual(compared[arm]["recent"], len(before["rows"]))
        self.assertFalse(worklog.location(self.path).exists())

    def test_exclusion_must_match_the_current_utterance_and_authorized_collection(self):
        self.add("ask", BASE + 90, "除了示例作品05和不认识的名称，还有别的吗？")
        ref = self.find("除了示例作品05和不认识的名称，还有别的吗？")
        params = dict(ref=ref, window=self.call("open", ref=ref)["window"])
        for bad in (
            "不存在",
            "不认识的名称",
            "当时",
            "只在后文出现",
            ["示例作品05"],
            "字" * 129,
        ):
            self.call("replay", **params, exclude=bad, status=400)
        self.call("replay", **params, exclude="示例作品05", cue="老车站", status=400)
        self.call("replay", **params, exclude="示例作品05", ai=True, status=400)
        self.call("replay", **params, exclude="示例作品05", recent=150, status=409)
        self.world.execute("UPDATE account_groups SET state='inactive'")
        self.call("replay", **params, exclude="示例作品05", status=403)

    def test_scope_forgery_window_content_and_deleted_anchors(self):
        ref = self.find("纸飞机记录2")
        self.call("find", room=1, status=403)
        self.call("open", ref=ref[:-1] + "Z", status=404)
        self.call("open", ref=ref, recent=120, status=400)
        self.call("find", target=True, status=400)
        self.call("find", target=9999, status=404)
        self.call("find", day="2026-13-44", status=400)
        self.call("find", sender=[], status=400)
        self.call("open", ref=ref, ts_ms=BASE + 20, status=400)
        self.assertEqual(
            self.client.post("/api/discussions/find", json={}).status_code, 403
        )
        window = self.call("open", ref=ref)["window"]
        self.world.execute(
            "UPDATE messages SET content='新补录的字' WHERE msg_uid='m:test:0'"
        )
        self.call("replay", ref=ref, window=window, status=409)
        self.world.execute(
            "UPDATE messages SET content='不同的原问题' WHERE msg_uid='m:test:2'"
        )
        self.call("open", ref=ref, status=404)
        self.call("later", ref=ref, status=404)

    def test_context_and_former_questions_are_not_model_inputs(self):
        self.add("secret", BASE + 10, "请看密码 password=private-value 和 wxid_abc")
        self.add("long", BASE + 20, "x" * 2001)
        self.add("redacted", BASE + 21, "别漏了 api_key=private-value 和 wxid_testuser")
        self.add("normal", BASE + 22, "看看这行")
        found = self.call("find")
        self.assertNotIn("private-value", str(found))
        self.assertNotIn("wxid_", str(found))
        for row in found["rows"][1:3]:
            opened = self.call("open", ref=row["ref"])
            self.assertTrue(opened["blocked"])
            self.call("replay", ref=row["ref"], window=opened["window"], status=400)
        ref = self.find("看看这行")
        window = self.call("open", ref=ref)["window"]
        result = self.call("replay", ref=ref, window=window)
        for hidden in ("private-value", "wxid_testuser", "wxid_abc"):
            self.assertNotIn(hidden, json.dumps(result, ensure_ascii=False))

    def test_discovery_includes_unnamed_chapter_text_and_parent_but_never_asserts_authorship(
        self,
    ):
        self.add("copied", BASE + 6, "这是开头：" + TEXT[:21] + "  " + TEXT[21:])
        self.add("same-name", BASE + 7, "示例作品05我记得，另一本呢", sender="旁白")
        self.add("direct", BASE + 8, "全靠引用才知道这一条讲什么。")
        self.world.execute(
            "INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(3,'direct','chapter_part',?)",
            (NOW,),
        )
        stats = self.call("catalogue")["inventory"]
        self.assertEqual(
            (stats["directly_linked"], stats["containers"], stats["children"]),
            (1, 1, 2),
        )
        result = self.call("find", target=1)["rows"]
        self.assertEqual([r["via"] for r in result[:3]], ["linked", "name", "overlap"])
        self.assertEqual(len(self.call("find", target=3, match="overlap")["rows"]), 1)
        self.assertEqual(len(self.call("find", target=1, match="linked")["rows"]), 1)
        self.assertEqual(
            len(self.call("find", sender="旁白", day="2023-11-15")["rows"]), 1
        )
        self.assertEqual(self.call("find", day="2023-11-14")["rows"], [])
        self.assertEqual(
            self.world.execute("SELECT count(*) FROM object_sources").fetchone()[0], 1
        )
        self.world.execute("UPDATE objects SET status='archived' WHERE id=1")
        self.call("find", target=3, status=404)

    def test_reuse_case_worklog_without_turn_or_message_contents(self):
        self.add("untraced", BASE + 8, "《示例作品05》第二章")
        ref = self.find("《示例作品05》第二章")

        def cases(action, **kw):
            if action != "list":
                kw["trace"] = ref
            return self.call(action, department="cases", **kw)

        base = cases("open", object=3)
        self.assertTrue(base["historical"])
        saved = cases(
            "save",
            origin=base["origin"],
            revision=0,
            reason="baseline",
            targets=[dict(id=3, want=True, stamp=base["focus"]["stamp"])],
        )
        with patch(
            "wxbot_studio.admin.data_studio._ai_plan", side_effect=AssertionError
        ):
            run = cases("run", revision=saved["revision"])
        self.assertTrue(run["base"]["matched"])
        with worklog.open_work(self.path, write=False) as log:
            raw = [tuple(row) for row in log.execute("SELECT * FROM studio_cases")]
        self.assertNotIn("示例作品05", str(raw))
        self.assertNotIn("untraced", str(raw))
        self.assertFalse(cases("list")["rows"][0]["stale"])
        self.world.execute(
            "UPDATE messages SET sender_name='已更正' WHERE msg_uid='untraced'"
        )
        self.assertTrue(cases("list")["rows"][0]["stale"])
        cases("run", revision=1, status=404)
        cases("archive", revision=1)

    def test_window_projection_matches_original_positions_with_priority_and_no_model(
        self,
    ):
        self.client.app.state.cfg.raw.update(
            router=dict(recent_message_count=3),
            llm=dict(
                providers=[
                    dict(
                        provider="test",
                        model_id="unused",
                        context_window=64000,
                        max_output_tokens=2048,
                    )
                ]
            ),
        )
        for i in range(1, 6):
            self.add(f"post{i}", BASE + 100 + i, f"第{i}章" + TEXT * 5)
        self.add("old-robot", BASE + 120, "机器人的上句话", wxid="wxid_bot")
        for i in range(6):
            self.add(f"talk{i}", BASE + 150 + i, f"插话{i}")
        self.add("ask", BASE + 180, "接着刚才的呢", quote="post1")
        self.add("tied", BASE + 180, "同刻不进入")
        self.add("later", BASE + 181, "回答不会倒灌")
        ref = self.find("接着刚才的呢")
        before = self.call("open", ref=ref)
        with (
            patch("wxbot_studio.pipeline.turn.route", side_effect=AssertionError),
            patch(
                "wxbot_studio.admin.data_studio._ai_plan", side_effect=AssertionError
            ),
        ):
            report = self.call("windows", ref=ref, window=before["window"])
        self.assertTrue(report["model_configured"])
        self.assertFalse(report["overflow"])
        self.assertEqual(
            report["numbered_posts"], dict(reply=5, planner=1, hinted=True)
        )
        self.assertEqual(report["extra"], 0)
        self.assertEqual(
            [before["rows"][i]["text"][:6] for i in report["included"]],
            [("第1章" + TEXT)[:6], "机器人的上句", "插话5"],
        )
        for private in (
            "原提问人",
            "post1",
            "wxid_",
            "同刻",
            "回答",
            "unused",
            TEXT[:15],
            "接着刚才",
        ):
            self.assertNotIn(private, str(report))
        self.assertFalse(worklog.location(self.path).exists())

    def test_window_projection_has_no_writable_or_out_of_date_inputs(self):
        self.add("old", BASE + 40, "只在这一轮出现")
        self.add("ask", BASE + 50, "要不要也看看")
        ref = self.find("要不要也看看")
        params = dict(ref=ref, window=self.call("open", ref=ref)["window"])
        self.assertFalse(self.call("windows", **params)["model_configured"])
        for param in ("cue", "question", "include", "ai", "after"):
            self.call("windows", **params, **{param: "干扰"}, status=400)
        self.call("windows", recent=150, **params, status=409)
        self.world.execute("UPDATE messages SET content='已变化' WHERE msg_uid='old'")
        self.call("windows", **params, status=409)
        self.world.execute("UPDATE account_groups SET state='inactive'")
        self.call("windows", **params, status=403)

    def test_more_planning_rows_never_leak_into_reply_projection(self):
        self.client.app.state.cfg.raw["router"] = dict(recent_message_count=108)
        for i in range(110):
            self.add(f"msg{i}", BASE + 40 + i, f"话题{i}")
        self.add("ask", BASE + 160, "下一步应该怎么做", quote="msg5")
        ref = self.find("下一步应该怎么做")
        before = self.call("open", ref=ref)
        report = self.call("windows", ref=ref, window=before["window"])
        self.assertEqual(len(before["rows"]), 101)
        self.assertEqual(report["included"], list(range(101)))
        self.assertEqual(report["extra"], 7)
        self.assertNotIn("话题", str(report))

    def test_three_ordered_windows_direct_quote_and_paging(self):
        for i in range(211):
            self.add(f"p{i}", BASE + 20 + i, f"插话{i}")
        self.add("last", BASE + 300, "这句是怎么回事", quote="m:test:0")
        ref = self.find("这句是怎么回事")
        for count in (100, 150, 200):
            rows = self.call("open", ref=ref, recent=count)["rows"]
            self.assertEqual(len(rows), count + 1)
            self.assertTrue(rows[0]["quoted"] and rows[0]["outside"])
            self.assertEqual(
                [r["text"] for r in rows[1:]],
                [f"插话{i}" for i in range(211 - count, 211)],
            )
        a = self.call("find", query="插话")
        b = self.call("find", query="插话", page=2)
        self.assertTrue(a["more"])
        self.assertFalse(
            set(r["ref"] for r in a["rows"]) & set(r["ref"] for r in b["rows"])
        )

    def test_message_only_requires_a_cutoff_and_suppresses_non_message_channels(self):
        check = resolve_scopes(self.world, account_scope_id=3, group_scope_id=2)
        plan = SearchPlan(
            intent="test",
            standalone_query="示例作品05",
            filters={"work_title": "示例作品05"},
        )
        for options in (
            {},
            {"before_ms": BASE + 3},
            {"trigger_msg_uid": "x"},
            {"before_ms": BASE + 3, "trigger_msg_uid": "x", "catalogue_ids": (1,)},
        ):
            q = RecallRequest(plan, check.scope_set, 2, messages_only=True, **options)
            self.assertFalse(run_recall(q, world=self.world, index=self.idx).ok)
        q = RecallRequest(
            plan,
            check.scope_set,
            2,
            messages_only=True,
            before_ms=BASE + 3,
            trigger_msg_uid="m:test:2",
        )
        with (
            patch(
                "wxbot_studio.search.engine.recall_ontology", side_effect=AssertionError
            ),
            patch(
                "wxbot_studio.search.engine.recall_episodes", side_effect=AssertionError
            ),
        ):
            result = run_recall(q, world=self.world, index=self.idx)
        self.assertTrue(result.ok)
        self.assertFalse(result.notes.get("channel_error"))


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    failures = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - failures} passed, {failures} failed")
    raise SystemExit(bool(failures))
