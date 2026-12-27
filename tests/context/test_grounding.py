"""tests.context · L0 grounding：作用域解析、说话人卡、目录、近邻窗口与「能否跳过 L1」。

覆盖母文档 §10.1、§3.4、§3.5；每个用例自建临时 world.db（不碰 data/ 下的真库）。
可直接运行：python tests/context/test_grounding.py
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.context import grounding as g  # noqa: E402
from wxbot_studio.ontology.repo import ScopeDenied  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

NOW = "2026-12-10T00:00:00Z"
ACCOUNT_SCOPE = 100
GROUP_SCOPE = 200
SELF_WXID = "wx_self"
SENDER_WXID = "wx_sender"
SENDER_OBJECT = 1000


def _open_world():
    """临时目录里建一份完整 world Schema；返回 (连接, global_scope_id)。"""
    root = scratch_dir(prefix="wxbot-l0-")
    conn = db.connect(root / "world.db")
    result = schema_world.init(conn)
    assert result.created is True, "测试夹具必须从空库建起"
    return conn, schema_world.ensure_global_scope(conn)


def _seed(conn, gid):
    """最小可用世界：1 账号 + 1 群 + 授权关系 + 成员 + 作品/实体 + 4 条消息。"""
    conn.execute(
        "INSERT INTO scopes(id, scope_type, scope_key, created_at) VALUES(?, ?, ?, ?)",
        (ACCOUNT_SCOPE, "account", "acct:1", NOW),
    )
    conn.execute(
        "INSERT INTO scopes(id, scope_type, scope_key, created_at) VALUES(?, ?, ?, ?)",
        (GROUP_SCOPE, "group", "grp:1", NOW),
    )
    conn.execute(
        "INSERT INTO accounts(scope_id, scope_type, account_id, subject_wxid, display_name, enabled, "
        "created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (ACCOUNT_SCOPE, "account", "acc-1", SELF_WXID, "机器人号", 1, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO groups(scope_id, scope_type, wx_group_id, name, enabled, settings_json, "
        "created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (GROUP_SCOPE, "group", "group@chatroom", "书友会", 1, "{}", NOW, NOW),
    )
    conn.execute(
        "INSERT INTO account_groups(account_scope_id, group_scope_id, state, version, updated_at) "
        "VALUES(?, ?, ?, ?, ?)",
        (ACCOUNT_SCOPE, GROUP_SCOPE, "active", 1, NOW),
    )
    conn.execute(
        "INSERT INTO objects(id, object_type, scope_id, status, version, created_at, updated_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?)",
        (SENDER_OBJECT, "member", gid, "active", 1, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO members(object_id, object_type, scope_id, scope_type, wxid, display_name, "
        "profile_summary) VALUES(?, ?, ?, ?, ?, ?, ?)",
        (SENDER_OBJECT, "member", gid, "global", SENDER_WXID, "张三", "老书友，爱读长篇。"),
    )
    conn.execute(
        "INSERT INTO group_members(group_scope_id, member_object_id, group_nickname, "
        "group_profile_summary, recent_status, active, version, updated_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (GROUP_SCOPE, SENDER_OBJECT, "三哥", "群内简介：" + "常写书评。" * 60, "最近在读《暗河》", 1, 1, NOW),
    )
    # 群内作品 / 全局作品：用来验证目录的「越近越先」优先级。
    conn.execute(
        "INSERT INTO objects(id, object_type, scope_id, status, version, created_at, updated_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?)",
        (2001, "work", GROUP_SCOPE, "active", 1, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO works(object_id, object_type, scope_id, title, work_type) VALUES(?, ?, ?, ?, ?)",
        (2001, "work", GROUP_SCOPE, "暗河", "novel"),
    )
    conn.execute(
        "INSERT INTO objects(id, object_type, scope_id, status, version, created_at, updated_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?)",
        (2002, "work", gid, "active", 1, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO works(object_id, object_type, scope_id, title, work_type) VALUES(?, ?, ?, ?, ?)",
        (2002, "work", gid, "全局作品", "novel"),
    )
    conn.execute(
        "INSERT INTO objects(id, object_type, scope_id, status, version, created_at, updated_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?)",
        (3001, "entity", GROUP_SCOPE, "active", 1, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO entities(object_id, object_type, scope_id, canonical_name, entity_type) "
        "VALUES(?, ?, ?, ?, ?)",
        (3001, "entity", GROUP_SCOPE, "林教授", "person"),
    )
    conn.execute(
        "INSERT INTO objects(id, object_type, scope_id, status, version, created_at, updated_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?)",
        (3002, "entity", gid, "active", 1, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO entities(object_id, object_type, scope_id, canonical_name, entity_type) "
        "VALUES(?, ?, ?, ?, ?)",
        (3002, "entity", gid, "出版社A", "org"),
    )
    rows = [
        ("m1", 1000, "wx_a", "甲", "第一句"),
        ("m2", 2000, SENDER_WXID, "张三", "第二句"),
        ("m3", 3000, SELF_WXID, "机器人号", "第三句"),
        ("m4", 4000, "wx_a", "甲", "第四句"),
    ]
    for uid, ts, wxid, name, content in rows:
        conn.execute(
            "INSERT INTO messages(msg_uid, group_scope_id, sender_wxid, sender_name, msg_type, "
            "content, ts_ms, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (uid, GROUP_SCOPE, wxid, name, "text", content, ts, NOW),
        )


def _world():
    conn, gid = _open_world()
    _seed(conn, gid)
    return conn, gid


def _scope_set(conn):
    res = g.resolve_scopes(conn, account_scope_id=ACCOUNT_SCOPE, group_scope_id=GROUP_SCOPE)
    assert res.allowed, res.code
    return res.scope_set


def _l0(**kw):
    """构造 L0Input 的便捷夹具。"""
    base_kw = {"question": "第三章讲了什么？"}
    base_kw.update(kw)
    return g.L0Input(**base_kw)


# --------------------------------------------------------------------- 作用域


def test_resolve_scopes_allows_active_and_builds_readable_set():
    conn, gid = _world()
    try:
        res = g.resolve_scopes(conn, account_scope_id=ACCOUNT_SCOPE, group_scope_id=GROUP_SCOPE)
        assert res.allowed and res.code == "ok"
        assert res.scope_set.readable_ids() == frozenset({gid, ACCOUNT_SCOPE, GROUP_SCOPE})
        assert res.account["account_id"] == "acc-1"
        assert res.group["name"] == "书友会"
    finally:
        conn.close()


def test_resolve_scopes_denies_inactive_account_group_and_raises_scope_denied():
    conn, gid = _world()
    try:
        conn.execute(
            "UPDATE account_groups SET state = ? WHERE account_scope_id = ?",
            ("inactive", ACCOUNT_SCOPE),
        )
        res = g.resolve_scopes(conn, account_scope_id=ACCOUNT_SCOPE, group_scope_id=GROUP_SCOPE)
        assert not res.allowed and res.code == "account_group_inactive"
        assert res.scope_set is None
        try:
            g.build_l0_input(conn, question="在吗", account_scope_id=ACCOUNT_SCOPE, group_scope_id=GROUP_SCOPE)
        except ScopeDenied as exc:
            assert exc.code == "account_group_inactive"
            return
        raise AssertionError("作用域被拒时必须抛 ScopeDenied，不得降级继续")
    finally:
        conn.close()


def test_resolve_scopes_reports_missing_account():
    conn, gid = _world()
    try:
        res = g.resolve_scopes(conn, account_scope_id=9999, group_scope_id=GROUP_SCOPE)
        assert not res.allowed and res.code == "account_not_found"
    finally:
        conn.close()


# --------------------------------------------------------------------- 说话人卡


def test_speaker_card_merges_group_view():
    conn, gid = _world()
    try:
        # 放大预算才能看全「群昵称 + 群内简介 + 近况」三段；默认 150 字会截掉尾部。
        card = g.load_speaker_card(conn, member_object_id=SENDER_OBJECT, group_scope_id=GROUP_SCOPE,
                                   max_chars=1000)
        assert card.startswith("张三（群昵称：三哥）"), card[:40]
        assert "群内简介：" in card and "常写书评" in card
        assert "近况：最近在读《暗河》" in card
        assert "老书友" not in card, "群内简介必须覆盖全局简介"
        # 只给 member_object_id 时退化为「只有全局身份」。
        plain = g.load_speaker_card(conn, member_object_id=SENDER_OBJECT, max_chars=1000)
        assert "三哥" not in plain and "老书友" in plain
    finally:
        conn.close()


def test_speaker_card_truncates_to_max_chars_and_keeps_name():
    conn, gid = _world()
    try:
        card = g.load_speaker_card(conn, member_object_id=SENDER_OBJECT, group_scope_id=GROUP_SCOPE,
                                   max_chars=150)
        assert len(card) == 150, len(card)
        assert card.endswith("…")
        assert card.startswith("张三"), "截断必须从尾部发生，名字不能被砍掉"
        assert card == g.clip_text(card, 150)
        assert g.load_speaker_card(conn, member_object_id=SENDER_OBJECT, max_chars=0) == ""
    finally:
        conn.close()


def test_speaker_card_unknown_member_is_empty():
    conn, gid = _world()
    try:
        assert g.load_speaker_card(conn, member_object_id=424242) == ""
    finally:
        conn.close()


# --------------------------------------------------------------------- 目录


def test_catalog_respects_char_cap_and_drops_lowest_priority_first():
    conn, gid = _world()
    try:
        detail = g.build_scope_catalog_detail(conn, _scope_set(conn), max_chars=25)
        assert len(detail.text) <= 25, detail.text
        assert detail.text.startswith("群：书友会"), detail.text
        assert "林教授" in detail.text, "群内实体优先级高于全局实体"
        assert "出版社A" not in detail.text
        assert detail.truncated is True
        assert detail.dropped == ("实体：出版社A",), detail.dropped
    finally:
        conn.close()


def test_catalog_orders_group_scope_before_global_and_stays_under_800():
    conn, gid = _world()
    try:
        detail = g.build_scope_catalog_detail(conn, _scope_set(conn))
        text = detail.text
        assert len(text) <= 800
        assert detail.truncated is False and detail.dropped == ()
        assert text.index("暗河") < text.index("全局作品"), "群内作品必须排在全局作品之前"
        assert text.index("林教授") < text.index("出版社A")
        assert detail.item_count == 5
        assert g.build_scope_catalog(conn, _scope_set(conn)) == text
        assert g.build_scope_catalog(conn, None) == ""
    finally:
        conn.close()


# --------------------------------------------------------------------- 近邻窗口


def test_recent_messages_are_ascending_and_limited():
    conn, gid = _world()
    try:
        rows = g.recent_messages(conn, group_scope_id=GROUP_SCOPE, limit=3, self_wxid=SELF_WXID)
        assert [r["ts_ms"] for r in rows] == [2000, 3000, 4000]
        assert [r["msg_uid"] for r in rows] == ["m2", "m3", "m4"]
        assert [r["is_self"] for r in rows] == [False, True, False]
        assert rows[0]["sender_display"] == "张三" and rows[0]["text"] == "第二句"
        assert g.recent_messages(conn, group_scope_id=GROUP_SCOPE, limit=0) == []
    finally:
        conn.close()


def test_recent_messages_before_ms_excludes_current_message():
    conn, gid = _world()
    try:
        rows = g.recent_messages(conn, group_scope_id=GROUP_SCOPE, limit=8, before_ms=4000)
        assert [r["ts_ms"] for r in rows] == [1000, 2000, 3000], "当前消息本身不能进窗口"
    finally:
        conn.close()


# --------------------------------------------------------------------- 回指判定


def test_detect_back_reference_positive_cases():
    positives = [
        "他刚才说的那个呢",
        "刚才那段继续",
        "上面说的作品是什么",
        "她第三章写了啥",
        "之前你提过的那本",
    ]
    for text in positives:
        assert g.detect_back_reference(text) is True, text
    assert "刚才" in g.back_reference_hits("刚才那段继续")


def test_detect_back_reference_negative_cases():
    negatives = [
        "暗河的第三章讲了什么",
        "其他人都来了吗",
        "我想学吉他",
        "谢谢，辛苦了",
    ]
    for text in negatives:
        assert g.detect_back_reference(text) is False, text


# --------------------------------------------------------------------- 能否跳过 L1


def test_can_skip_pure_chitchat():
    ok, code = g.can_skip_l1(_l0(question="哈哈，谢谢"))
    assert ok is True and code == "pure_chitchat_allowlist"
    # 同一句闲聊只要带一个 Trie 命中，就不再是「纯」闲聊。
    ok2, code2 = g.can_skip_l1(_l0(question="哈哈，谢谢", trie_hits=[{"kind": "entity", "text": "暗河",
                                                                     "exact": True, "unique": True}]))
    assert ok2 is False and code2 != "pure_chitchat_allowlist"


def test_can_skip_exact_work_chapter():
    hits = [
        {"kind": "work", "text": "暗河", "exact": True, "unique": True, "object_id": 2001},
        {"kind": "chapter", "text": "第三章", "exact": True, "unique": True, "object_id": 2101,
         "chapter_order": 3, "work_object_id": 2001},
    ]
    ok, code = g.can_skip_l1(_l0(question="暗河的第三章讲了什么", trie_hits=hits))
    assert ok is True and code == "exact_work_chapter"
    assert g.parse_chapter_order("暗河第三回") == 3
    assert g.parse_chapter_order("第十二章") == 12
    assert g.parse_chapter_order("随便聊聊") is None


def test_can_skip_exact_independent_term():
    hits = [{"kind": "entity", "text": "林教授", "exact": True, "unique": True, "object_id": 3001}]
    ok, code = g.can_skip_l1(_l0(question="林教授是谁", trie_hits=hits))
    assert ok is True and code == "exact_entity_match"
    alias = [{"kind": "alias", "text": "老林", "exact": True, "unique": True, "object_id": 3001}]
    ok2, code2 = g.can_skip_l1(_l0(question="老林是谁", trie_hits=alias))
    assert ok2 is True and code2 == "exact_alias_match"


def test_trie_hit_alone_cannot_skip_l1():
    """§10.1 末段：命中一个 Trie 词条不是跳过理由——唯一性没有证据就只能进 L1。"""
    hits = [{"kind": "entity", "text": "林教授", "exact": True}]
    ok, code = g.can_skip_l1(_l0(question="林教授是谁", trie_hits=hits))
    assert ok is False and code == "no_skip_condition_matched"
    ambiguous = [{"kind": "entity", "text": "林教授", "exact": True, "ambiguity": 3}]
    ok2, code2 = g.can_skip_l1(_l0(question="林教授是谁", trie_hits=ambiguous))
    assert ok2 is False and code2 == "ambiguous_entity_need_router"


def test_back_reference_and_compound_question_force_router():
    ok, code = g.can_skip_l1(_l0(question="他刚才说的那个作品是什么"))
    assert ok is False and code == "back_reference_need_router"
    ok2, code2 = g.can_skip_l1(_l0(question="作者是谁，第三章讲了什么？"))
    assert ok2 is False and code2 == "compound_question_need_router"
    ok3, code3 = g.can_skip_l1(_l0(question=""))
    assert ok3 is False and code3 == "empty_question"


def test_web_hint_forces_router():
    ok, code = g.can_skip_l1(_l0(question="帮我搜一下今天的新闻"))
    assert ok is False and code == "possible_web_need_router"
    # 「现在几点」这类答案必须来自外部事实，同样算疑似联网；普通寒暄不算。
    assert g.question_requests_web("现在几点了") is True
    assert g.question_requests_web("在吗，聊会儿") is False
    assert g.question_requests_web("暗河的第三章讲了什么") is False


def test_incomplete_quote_chain_forces_router():
    recent = [{"msg_uid": "m2", "quote_uid": "m0", "ts_ms": 2000, "sender_display": "张三",
               "text": "看这条"}]
    ok, code = g.can_skip_l1(_l0(question="哈哈哈", recent=recent))
    assert ok is False and code == "incomplete_reference_chain"


# --------------------------------------------------------------------- 端到端组装


def test_l0_verifies_alias_target_and_excludes_trigger():
    conn, _ = _world()
    try:
        conn.execute("INSERT INTO scopes(id, scope_type, scope_key, created_at) VALUES(301,'group','other',?)",
                     (NOW,))
        conn.execute("INSERT INTO aliases(alias, target_object_id, scope_id, match_mode, created_at, updated_at)"
                     " VALUES('别名',2002,301,'exact',?,?)", (NOW, NOW))
        hit = dict(kind="alias", text="别名", object_id=2002)

        def read():
            return g.build_l0_input(conn, question="别名", account_scope_id=ACCOUNT_SCOPE,
                                    group_scope_id=GROUP_SCOPE, before_ms=4000, trigger_msg_uid="m2",
                                    trie_hits=[hit, dict(hit, kind="work")])

        assert not read().trie_hits
        assert [m["msg_uid"] for m in read().recent] == ["m1", "m3"]
        conn.execute("UPDATE aliases SET scope_id=?", (GROUP_SCOPE,))
        assert read().trie_hits == [hit]
        conn.execute("UPDATE objects SET status='archived' WHERE id=2002")
        assert not read().trie_hits
    finally:
        conn.close()


def test_quote_cannot_cross_trigger_time_or_expand_recent_arbitrarily():
    conn, _ = _world()
    try:
        def read(uid):
            return g.build_l0_input(conn, question="真的？", account_scope_id=ACCOUNT_SCOPE,
                                    group_scope_id=GROUP_SCOPE, before_ms=3000, recent_limit=1,
                                    quote_uid=uid)
        assert [m["msg_uid"] for m in read("m1").recent] == ["m1", "m2"]
        for uid in ("m3", "m4", "absent"):
            l0 = read(uid)
            assert l0.quote_requested and [m["msg_uid"] for m in l0.recent] == ["m2"]
            assert not any(m.get("quoted") for m in l0.recent)
    finally:
        conn.close()


def test_build_l0_input_assembles_everything():
    conn, gid = _world()
    try:
        l0 = g.build_l0_input(
            conn,
            question="刚才说的那个呢？",
            account_scope_id=ACCOUNT_SCOPE,
            group_scope_id=GROUP_SCOPE,
            sender_wxid=SENDER_WXID,
            before_ms=4000,
            trie_hits=(),
        )
        assert l0.account == "acc-1" and l0.group_scope_id == GROUP_SCOPE
        assert l0.scope_set is not None and l0.scope_set.group_scope_id == GROUP_SCOPE
        assert l0.refers_back is True, "回指必须由 L0 标出来，供 Trace 与跳过判定使用"
        assert l0.speaker_card.startswith("张三")
        assert [m["msg_uid"] for m in l0.recent] == ["m1", "m2", "m3"]
        assert l0.recent[1]["is_self"] is False and l0.recent[2]["is_self"] is True
        assert "群：书友会" in l0.catalog
        # 没有 sender_wxid 也没有 member_object_id 时不能编造说话人卡。
        bare = g.build_l0_input(conn, question="在吗", account_scope_id=ACCOUNT_SCOPE,
                                group_scope_id=GROUP_SCOPE)
        assert bare.speaker_card == ""
    finally:
        conn.close()


def test_speaker_card_resolves_nickname_scheme_sender():
    """v3 真库里有一批消息把**昵称**写进了 sender_wxid，那种消息也得拿到说话人卡。

    只按 wxid 精确查会命中「名字被当成 wxid」的那一行（没有简介），等于没有卡。
    2026-12-11 实测：整治前 91,411 条消息里 **0 条**能拿到带简介的卡。
    """
    conn, gid = _world()
    try:
        l0 = g.build_l0_input(
            conn,
            question="在吗",
            account_scope_id=ACCOUNT_SCOPE,
            group_scope_id=GROUP_SCOPE,
            sender_wxid="张三",
        )
        assert l0.speaker_card.startswith("张三"), l0.speaker_card
        assert "群内简介" in l0.speaker_card, l0.speaker_card
    finally:
        conn.close()


def main():
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception:
            failed += 1
            print(f"FAIL {name}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
