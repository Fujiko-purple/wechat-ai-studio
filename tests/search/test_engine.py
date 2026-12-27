"""tests.search · L2 引擎（四通道召回 / ScopePolicy / 去重排序 / 失败语义）。

覆盖母文档 §10.3、§10.4、§12.2、§12.3：Tier A 不被低分淘汰、分数不串味、所有候选先过作用域、
单通道炸掉不许拖垮整轮。全部用临时目录里自建的 world.db + index.db，绝不碰真库。
可直接运行：python tests/search/test_engine.py
"""
from __future__ import annotations

import atexit
import json
import sys
import traceback
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.ontology.scope_policy import resolve_scope_set  # noqa: E402
from wxbot_studio.search import engine  # noqa: E402
from wxbot_studio.search.candidate import RecallChannel  # noqa: E402
from wxbot_studio.search.embedder import HashEmbedder, pack_vector  # noqa: E402
from wxbot_studio.search.plan import SearchPlan  # noqa: E402
from wxbot_studio.search.tokenizer import TOKENIZER_VERSION, count_tokens, tokenize  # noqa: E402
from wxbot_studio.storage import schema_index, schema_world  # noqa: E402
from wxbot_studio.storage.db import connect  # noqa: E402

TS = "2026-12-10T00:00:00Z"
GLOBAL_ID, ACCOUNT_ID, GROUP_A, GROUP_B = 1, 2, 10, 20
READABLE = (GLOBAL_ID, ACCOUNT_ID, GROUP_A)
DIMENSION = 8

_FIXTURE: dict = {}


# ── 建临时库（world + index） ──────────────────────────────


def _add_scope(conn, scope_id: int, scope_type: str, scope_key: str) -> None:
    conn.execute(
        "INSERT INTO scopes(id, scope_type, scope_key, created_at) VALUES (?, ?, ?, ?)",
        (scope_id, scope_type, scope_key, TS),
    )


def _add_object(conn, object_id: int, object_type: str, scope_id: int, status: str = "active") -> None:
    conn.execute(
        "INSERT INTO objects(id, object_type, scope_id, status, version, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, 1, ?, ?)",
        (object_id, object_type, scope_id, status, TS, TS),
    )


def build_world():
    conn = connect(scratch_dir(prefix="wxbot-engine-test-") / "world.db")
    schema_world.init(conn)
    assert schema_world.ensure_global_scope(conn) == GLOBAL_ID, "临时库的 Global Scope 应当是 1"
    _add_scope(conn, ACCOUNT_ID, "account", "acct-1")
    _add_scope(conn, GROUP_A, "group", "wx-group-a")
    _add_scope(conn, GROUP_B, "group", "wx-group-b")
    conn.execute(
        "INSERT INTO accounts(scope_id, account_id, subject_wxid, display_name, enabled, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, 1, ?, ?)",
        (ACCOUNT_ID, "acct-1", "wxid_owner", "号主", TS, TS),
    )
    for scope_id, wx_group_id in ((GROUP_A, "wx-group-a"), (GROUP_B, "wx-group-b")):
        conn.execute(
            "INSERT INTO groups(scope_id, wx_group_id, name, enabled, created_at, updated_at)"
            " VALUES (?, ?, ?, 1, ?, ?)",
            (scope_id, wx_group_id, wx_group_id, TS, TS),
        )

    # 101 可读作品 / 106 同名但属于别的群 / 109 已归档 / 102、103 章节 / 104 实体 / 105 群友
    _add_object(conn, 101, "work", ACCOUNT_ID)
    _add_object(conn, 102, "chapter", ACCOUNT_ID)
    _add_object(conn, 103, "chapter", ACCOUNT_ID)
    _add_object(conn, 104, "entity", GROUP_A)
    _add_object(conn, 105, "member", GLOBAL_ID)
    _add_object(conn, 106, "work", GROUP_B)
    _add_object(conn, 107, "episode", GROUP_A)
    _add_object(conn, 108, "episode", GROUP_B)
    _add_object(conn, 109, "work", ACCOUNT_ID, status="archived")

    conn.execute(
        "INSERT INTO members(object_id, scope_id, scope_type, wxid, display_name, profile_summary)"
        " VALUES (?, ?, 'global', ?, ?, ?)",
        (105, GLOBAL_ID, "wxid_m", "龙傲天", "主角，天生神力"),
    )
    conn.execute(
        "INSERT INTO works(object_id, scope_id, title, work_type, author_object_id, overview)"
        " VALUES (?, ?, ?, 'novel', ?, ?)",
        (101, ACCOUNT_ID, "龙王传说", 105, "龙傲天成长为龙王的故事"),
    )
    conn.execute(
        "INSERT INTO works(object_id, scope_id, title, work_type, overview) VALUES (?, ?, ?, 'novel', ?)",
        (106, GROUP_B, "龙王传说", "别的群里的同名作品"),
    )
    conn.execute(
        "INSERT INTO works(object_id, scope_id, title, work_type, overview) VALUES (?, ?, ?, 'novel', ?)",
        (109, ACCOUNT_ID, "归档作品", "已经下线的旧作品"),
    )
    for object_id, order_no, title in ((102, 3.0, "第三章 龙威"), (103, 4.0, "第四章 渡劫")):
        conn.execute(
            "INSERT INTO chapters(object_id, scope_id, work_object_id, order_no, title, content, chapter_summary)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (object_id, ACCOUNT_ID, 101, order_no, title, title + "正文：龙王降世，龙傲天出世。", "第三章梗概"),
        )
    conn.execute(
        "INSERT INTO entities(object_id, scope_id, canonical_name, entity_type, domain, summary)"
        " VALUES (?, ?, ?, 'race', '玄幻', ?)",
        (104, GROUP_A, "龙族", "龙族的设定集"),
    )
    conn.execute(
        "INSERT INTO episodes(object_id, group_scope_id, start_ts_ms, end_ts_ms, topic_title, summary, transcript)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (107, GROUP_A, 5000, 6000, "上周聊龙王", "大家聊了龙王传说的剧情", "原始转录"),
    )
    conn.execute(
        "INSERT INTO episodes(object_id, group_scope_id, start_ts_ms, end_ts_ms, topic_title, summary, transcript)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (108, GROUP_B, 7000, 8000, "别的群也在聊", "别的群聊了别的事", "转录2"),
    )
    conn.execute(
        "INSERT INTO aliases(alias, target_object_id, scope_id, match_mode, created_at, updated_at)"
        " VALUES (?, ?, ?, 'exact', ?, ?)",
        ("老龙", 101, ACCOUNT_ID, TS, TS),
    )
    conn.execute(
        "INSERT INTO aliases(alias, target_object_id, scope_id, match_mode, created_at, updated_at)"
        " VALUES (?, ?, ?, 'substring', ?, ?)",
        ("傲天哥", 105, GLOBAL_ID, TS, TS),
    )
    return conn


def build_index(with_rows: bool = True):
    conn = connect(scratch_dir(prefix="wxbot-engine-test-") / "index.db")
    schema_index.init(conn)
    if not with_rows:
        return conn
    chunks = [
        (1, "object", "101", ACCOUNT_ID, 0, "龙王传说 · 第一章", "第一章 龙王降世，龙傲天出世，天生神力。"),
        (2, "object", "106", GROUP_B, 0, "龙王传说 · 第一章", "第一章 龙王降世，龙傲天出世，天生神力。"),
        (3, "message", "m:g:1:u:abc", GROUP_A, 0, "", "群友聊到龙王传说的第一章很好看"),
    ]
    for chunk_id, parent_type, parent_id, scope_id, ord_no, header, body in chunks:
        conn.execute(
            "INSERT INTO chunks(chunk_id, parent_type, parent_id, scope_id, chunk_ord, header, body,"
            " tokenized_text, token_count, content_hash, chunker_version, tokenizer_version, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'chunker-test', ?, ?)",
            (chunk_id, parent_type, parent_id, scope_id, ord_no, header, body, tokenize(body),
             count_tokens(body), "h" + str(chunk_id), TOKENIZER_VERSION, TS),
        )
    for doc_id, msg_uid, scope_id, ts_ms, text in (
        (1, "m:g:1:u:abc", GROUP_A, 1000, "群友聊到龙王传说的第一章很好看"),
        (2, "m:g20:1:u:x", GROUP_B, 2000, "别的群也在说龙王传说"),
    ):
        conn.execute(
            "INSERT INTO message_docs(doc_id, msg_uid, group_scope_id, ts_ms, tokenized_content, content_hash)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (doc_id, msg_uid, scope_id, ts_ms, tokenize(text), "mh" + str(doc_id)),
        )
    for doc_id, episode_id, scope_id, start_ts, text in (
        (1, "107", GROUP_A, 5000, "上周大家聊了龙王传说的剧情"),
        (2, "108", GROUP_B, 7000, "别的群聊了别的事情"),
    ):
        conn.execute(
            "INSERT INTO episode_docs(doc_id, episode_object_id, group_scope_id, start_ts_ms,"
            " tokenized_content, content_hash) VALUES (?, ?, ?, ?, ?, ?)",
            (doc_id, episode_id, scope_id, start_ts, tokenize(text), "eh" + str(doc_id)),
        )
    for table in schema_index.FTS_TABLES:
        conn.execute("INSERT INTO " + table + "(" + table + ") VALUES('rebuild')")

    # 手工写入向量：chunk1 与查询同向（cos=1）、chunk3 反向（cos=-1）、chunk2 正交（cos=0）
    base = np.zeros(DIMENSION, dtype=np.float32)
    base[0] = 1.0
    orthogonal = np.zeros(DIMENSION, dtype=np.float32)
    orthogonal[1] = 1.0
    for chunk_id, vector in ((1, base), (3, -base), (2, orthogonal)):
        conn.execute(
            "INSERT INTO embeddings(chunk_id, model_id, model_revision, dimension, dtype, vector_data, created_at)"
            " VALUES (?, ?, ?, ?, 'float32', ?, ?)",
            (chunk_id, "hash-ngram-v1", "", DIMENSION, pack_vector(vector, dim=DIMENSION), TS),
        )
    conn.execute("UPDATE index_meta SET value = ? WHERE key = 'embedding_model_id'", ("hash-ngram-v1",))
    conn.execute("UPDATE index_meta SET value = ? WHERE key = 'vector_dimension'", (str(DIMENSION),))
    return conn


def fixture() -> dict:
    """整个测试进程共用一套只读 fixture：引擎不写库，所以可以共享。"""
    if not _FIXTURE:
        _FIXTURE["world"] = build_world()
        _FIXTURE["index"] = build_index(True)
        _FIXTURE["empty_index"] = build_index(False)
        for conn in _FIXTURE.values():
            atexit.register(conn.close)
    return _FIXTURE


def plan(**kw) -> SearchPlan:
    base = dict(intent="work_chapter_lookup", standalone_query="龙王传说 第三章", filters={})
    base.update(kw)
    return SearchPlan(**base)


def query_vector() -> np.ndarray:
    vec = np.zeros(DIMENSION, dtype=np.float32)
    vec[0] = 1.0
    return vec

def readable() :
    return resolve_scope_set(GLOBAL_ID, ACCOUNT_ID, GROUP_A)


class CountingEmbedder(HashEmbedder):
    """数调用次数的替身：验证「同一轮同一 query 只算一次」（§12.2）。"""

    def __init__(self) -> None:
        super().__init__(dimension=DIMENSION)
        self.calls = 0

    def embed_query(self, text: str) -> np.ndarray:
        self.calls += 1
        return super().embed_query(text)


class RecordingReranker:
    """只记录收到什么、原样反序返回：验证重排只碰 Tier B 且失败可退化。"""

    def __init__(self) -> None:
        self.seen: list = []

    def rerank(self, query, candidates):
        self.seen = list(candidates)
        return list(reversed(candidates))


# ── 本体通道 ───────────────────────────────────────────────


def test_ontology_exact_title_is_tier_a():
    fx = fixture()
    p = plan(filters={"work_title": "龙王传说"}, target_types=("work",))
    got = engine.recall_ontology(fx["world"], p, scope_ids=list(READABLE), limit=10)
    by_identity = {c.identity: c for c in got}
    assert "object:work:101" in by_identity, "可读作品应当被精确命中"
    hit = by_identity["object:work:101"]
    assert hit.tier == "A", "本体精确命中必须是 Tier A"
    assert hit.raw_score_name == "exact"
    assert hit.raw_score == engine.EXACT_FULL_SCORE, "标题全等 = 1.0"
    assert hit.scope_id == ACCOUNT_ID
    assert "work_title:exact" in hit.provenance["matched"]


def test_ontology_prefix_is_lower_strength():
    fx = fixture()
    p = plan(filters={"work_title": "龙王"})
    got = engine.recall_ontology(fx["world"], p, scope_ids=list(READABLE), limit=10)
    hit = {c.identity: c for c in got}["object:work:101"]
    assert hit.raw_score == engine.EXACT_PREFIX_SCORE, "前缀命中只能给 0.5 档"
    assert hit.tier == "A"


def test_ontology_alias_and_author_expansion():
    fx = fixture()
    p = plan(filters={"author_alias": "傲天哥"}, target_types=("member", "work"))
    got = engine.recall_ontology(fx["world"], p, scope_ids=list(READABLE), limit=10)
    by_identity = {c.identity: c for c in got}
    member = by_identity["object:member:105"]
    assert member.raw_score == engine.EXACT_ALIAS_SCORE, "别名命中 = 0.9"
    work = by_identity["object:work:101"]
    assert work.raw_score == engine.EXACT_ALIAS_SCORE, "作者归属沿用 0.9 档"
    assert "author_alias:works" in work.provenance["matched"]


def test_ontology_chapter_order_uses_zero_extra_scan():
    fx = fixture()
    p = plan(filters={"work_title": "龙王传说", "chapter_order": 3})
    got = engine.recall_ontology(fx["world"], p, scope_ids=list(READABLE), limit=10)
    by_identity = {c.identity: c for c in got}
    chapter = by_identity["object:chapter:102"]
    assert chapter.tier == "A"
    assert chapter.raw_score == engine.EXACT_FULL_SCORE, "书名 + 章节号 = 确定性命中"
    assert "object:chapter:103" not in by_identity, "第四章不该被第三章的号码带出来"


def test_chapter_only_can_resolve_visible_parent_without_returning_it():
    world = build_world()
    try:
        for title in ("龙王传说", "老龙"):
            request = plan(filters={"work_title": title, "chapter_order": 3}, target_types=("chapter",))
            hits = engine.recall_ontology(world, request, scope_ids=READABLE)
            assert [c.identity for c in hits] == ["object:chapter:102"]
        world.execute("UPDATE aliases SET scope_id=? WHERE alias='老龙'", (GROUP_B,))
        assert not engine.recall_ontology(world, request, scope_ids=READABLE)
        request = plan(filters={"work_title": "不存在的书", "chapter_order": 3}, target_types=("chapter",))
        assert not engine.recall_ontology(world, request, scope_ids=READABLE)
    finally:
        world.close()


def test_ontology_without_filters_does_not_scan():
    fx = fixture()
    got = engine.recall_ontology(fx["world"], plan(filters={}), scope_ids=list(READABLE))
    assert got == [], "没有结构化过滤器时本体通道不猜（全表扫名是 L0 Trie 的活）"


# ── FTS 通道 ───────────────────────────────────────────────


def test_fts_bm25_positive_and_named():
    fx = fixture()
    p = plan(standalone_query="龙王传说")
    got = engine.recall_fts(fx["index"], p, scope_ids=list(READABLE), limit=10)
    assert got, "FTS 应当有命中"
    for cand in got:
        assert cand.raw_score_name == "bm25"
        assert cand.raw_score is not None and cand.raw_score > 0, "bm25 取负后必须为正"
        assert 0.0 <= (cand.normalized_score or 0.0) <= 1.0
    identities = {c.identity for c in got}
    assert "msg:m:g:1:u:abc" in identities, "消息切片要回到 message_docs"
    assert "chunk:1" in identities, "长文切片要回到 chunks"
    episode_hits = [c for c in got if c.channel is RecallChannel.EPISODE]
    assert episode_hits, "fts_episodes 的命中要标成 episode 通道"
    assert episode_hits[0].identity == "object:episode:107"


def test_fts_scope_filter_excludes_other_group():
    fx = fixture()
    got = engine.recall_fts(fx["index"], plan(standalone_query="龙王传说"),
                            scope_ids=list(READABLE), limit=10)
    assert got
    assert all(c.scope_id in READABLE for c in got), "不可读群的行不该出现在候选里"


def test_fts_rank_after_group_and_time_filter():
    """无关消息增长时，罕见词查找也不应逐条验证整群。"""
    index = build_index(with_rows=False)
    try:
        insert = ("INSERT INTO message_docs(msg_uid,group_scope_id,ts_ms,tokenized_content,content_hash)"
                  " VALUES(?,?,?,?, 'hash')")
        index.executemany(insert, [(str(i), GROUP_A, i, "背景") for i in range(4000)])
        index.executemany(insert, [
            ("other", GROUP_B, 10, "纸鹤"), ("self", GROUP_A, 12, "纸鹤"),
            ("later", GROUP_A, 20, "纸鹤"), ("second", GROUP_A, 16, "纸鹤"),
            ("first", GROUP_A, 14, "纸鹤"),
        ])
        index.execute("INSERT INTO fts_messages(fts_messages) VALUES('rebuild')")
        # 以虚拟机指令数检查全表扫描，避免依赖运行机器的速度和 EXPLAIN 文案。
        steps = []
        index.set_progress_handler(lambda: steps.append(1), 1000)
        hits = engine.recall_fts(index, plan(standalone_query="纸鹤"), scope_ids=list(READABLE),
                                 before_ms=20, trigger_msg_uid="self", group_scope_id=GROUP_A, limit=1)
        assert [hit.msg_uid for hit in hits] == ["first"]
        assert len(steps) < 15, "稀疏查询不应扫描全群"
    finally:
        index.close()


def test_fts_match_injection_is_inert():
    fx = fixture()
    for hostile in ('a" OR "b', '龙王" OR 1=1 --', 'NEAR(龙王 ', '*'):
        got = engine.recall_fts(fx["index"], plan(standalone_query=hostile),
                                scope_ids=list(READABLE), limit=5)
        assert isinstance(got, list)
        assert all(c.scope_id in READABLE for c in got), "查询注入不得扩张作用域"


def test_fts_episodes_short_circuit_reports_reason():
    fx = fixture()
    notes: dict = {}
    got = engine.recall_episodes(fx["world"], plan(filters={}), scope_ids=list(READABLE), notes=notes)
    assert got == []
    assert notes["episode_skipped"] == "not_requested", "没有 episode 诉求时不该硬造情景候选"


# ── 向量通道 ───────────────────────────────────────────────


def test_vector_cosine_and_normalized_range():
    fx = fixture()
    got = engine.recall_vector(fx["index"], plan(), query_vector(),
                               scope_ids=list(READABLE), limit=10)
    by_identity = {c.identity: c for c in got}
    top = by_identity["chunk:1"]
    assert abs(top.raw_score - 1.0) < 1e-5, "同向向量 = 余弦 1"
    assert top.raw_score_name == "cosine"
    assert abs(top.normalized_score - 1.0) < 1e-5, "(cos+1)/2 = 1"
    opposite = by_identity["chunk:3"]
    assert abs(opposite.raw_score + 1.0) < 1e-5, "反向向量 = 余弦 -1"
    assert abs(opposite.normalized_score - 0.0) < 1e-5, "归一化分必须夹到 0..1"
    assert got[0].identity == "chunk:1", "按余弦降序"
    for cand in got:
        assert 0.0 <= cand.normalized_score <= 1.0
    assert all(c.scope_id in READABLE for c in got)


def test_vector_empty_index_returns_empty_without_raising():
    fx = fixture()
    notes: dict = {}
    got = engine.recall_vector(fx["empty_index"], plan(), query_vector(),
                               scope_ids=list(READABLE), notes=notes)
    assert got == []
    assert notes["vector_skipped"] == "embeddings_empty"
    assert notes["vector_matrix"]["rows"] == 0


def test_vector_without_query_vector_is_a_note_not_a_crash():
    fx = fixture()
    notes: dict = {}
    assert engine.recall_vector(fx["index"], plan(), None, notes=notes) == []
    assert notes["vector_skipped"] == "no_query_vector"


# ── 装配：作用域 / 去重 / 排序 / 失败语义 ──────────────────


def test_unreadable_scope_candidates_are_filtered_and_counted():
    """关掉通道级 SQL 预过滤，强制让不可读作用域的行走到 ScopePolicy，验证它真的会拦。"""
    fx = fixture()
    req = engine.RecallRequest(plan=plan(filters={"work_title": "龙王传说"}),
                               scope_set=readable(), group_scope_id=GROUP_A,
                               limits={"prefilter_channels": 0})
    res = engine.run_recall(req, world=fx["world"], index=fx["index"])
    assert res.ok
    assert res.notes["scope_prefilter_mode"] == "policy_only"
    assert res.notes["scope_rejected"] >= 1, "不可读作用域的候选必须被计数"
    assert res.notes["scope_reject_codes"]["scope_not_visible"] >= 1
    assert all(c.scope_id in READABLE for c in res.candidates), "被拒候选不得出现在结果里"
    assert not any(c.identity == "object:work:106" for c in res.candidates)


def test_default_run_prefilters_by_scope_in_sql():
    fx = fixture()
    req = engine.RecallRequest(plan=plan(filters={"work_title": "龙王传说"}), scope_set=readable())
    res = engine.run_recall(req, world=fx["world"], index=fx["index"])
    assert res.notes["scope_prefilter_mode"] == "channels_sql"
    assert res.notes["scope_rejected"] == 0, "SQL 预过滤后不应还有越权行漏到策略层"
    assert all(c.scope_id in READABLE for c in res.candidates)


def test_apply_scope_policy_is_the_same_judgement():
    from wxbot_studio.search.candidate import RecallCandidate

    def cand(scope_id: int):
        return RecallCandidate(channel=RecallChannel.FTS, identity="chunk:" + str(scope_id),
                               scope_id=scope_id, tier="B")

    kept, rejected, codes = engine.apply_scope_policy([cand(ACCOUNT_ID), cand(GROUP_B)], readable())
    assert [c.scope_id for c in kept] == [ACCOUNT_ID]
    assert rejected == 1 and codes["scope_not_visible"] == 1


def test_archived_object_is_rejected_by_policy():
    fx = fixture()
    req = engine.RecallRequest(plan=plan(filters={"work_title": "归档作品"}), scope_set=readable())
    res = engine.run_recall(req, world=fx["world"], index=fx["index"])
    assert not any(c.identity == "object:work:109" for c in res.candidates)
    assert res.notes["scope_reject_codes"].get("object_archived", 0) == 1


def test_dedupe_merges_same_chunk_across_channels():
    fx = fixture()
    engine.clear_embed_cache()
    req = engine.RecallRequest(plan=plan(standalone_query="龙王传说"), scope_set=readable())
    res = engine.run_recall(req, world=fx["world"], index=fx["index"],
                            embedder=HashEmbedder(dimension=DIMENSION))
    chunks = [c for c in res.candidates if c.identity == "chunk:1"]
    assert len(chunks) == 1, "同一 identity 去重后只留一条"
    channels = set(chunks[0].provenance["channels"])
    assert {"fts", "vector"} <= channels, "多通道来源要合并进 provenance.channels"


def test_rank_puts_tier_a_first():
    fx = fixture()
    req = engine.RecallRequest(plan=plan(filters={"work_title": "龙王传说"}), scope_set=readable())
    res = engine.run_recall(req, world=fx["world"], index=fx["index"])
    assert res.candidates, "至少有本体 Tier A 命中"
    assert res.candidates[0].tier == "A"
    tiers = [c.tier for c in res.candidates]
    assert tiers == sorted(tiers), "Tier A 必须全部排在 Tier B 之前"


def test_empty_index_returns_empty_and_ok():
    fx = fixture()
    req = engine.RecallRequest(plan=plan(filters={}), scope_set=readable())
    res = engine.run_recall(req, world=fx["world"], index=fx["empty_index"], embedder=None)
    assert res.candidates == []
    assert res.ok is True, "空索引是「没命中」，不是「不能回答」"


def test_channel_error_does_not_break_the_round():
    fx = fixture()
    original = engine.recall_fts

    def boom(*args, **kwargs):
        raise RuntimeError("fts 假装挂了")

    engine.recall_fts = boom
    try:
        req = engine.RecallRequest(plan=plan(filters={"work_title": "龙王传说"}), scope_set=readable())
        res = engine.run_recall(req, world=fx["world"], index=fx["index"])
    finally:
        engine.recall_fts = original
    assert res.ok, "单通道失败不得让整轮崩掉"
    assert any(item["channel"] == "fts" for item in res.notes["channel_error"])
    assert any(c.identity == "object:work:101" for c in res.candidates), "本体结果仍然返回"
    assert res.channel_counts["fts"] == 0
    assert "fts" in res.timings


def test_timings_and_channel_counts_shape():
    fx = fixture()
    req = engine.RecallRequest(plan=plan(target_types=("episode",)), scope_set=readable())
    res = engine.run_recall(req, world=fx["world"], index=fx["index"],
                            embedder=HashEmbedder(dimension=DIMENSION))
    for key in ("ontology", "fts", "vector", "episode", "total"):
        assert key in res.timings, "timings 缺键：" + key
        assert isinstance(res.timings[key], int)
    assert set(res.channel_counts) == {"ontology", "fts", "vector", "episode", "reply", "web"}
    assert all(isinstance(v, int) for v in res.channel_counts.values())
    json.dumps(res.to_dict()), "整轮结果必须可 JSON 化"


def test_embed_query_cache_computes_once_per_query():
    fx = fixture()
    engine.clear_embed_cache()
    emb = CountingEmbedder()
    req = engine.RecallRequest(plan=plan(standalone_query="缓存专用查询串"), scope_set=readable())
    engine.run_recall(req, world=fx["world"], index=fx["index"], embedder=emb)
    engine.run_recall(req, world=fx["world"], index=fx["index"], embedder=emb)
    assert emb.calls == 1, "同一 query 在同一轮/跨轮只算一次"
    engine.clear_embed_cache()
    engine.run_recall(req, world=fx["world"], index=fx["index"], embedder=emb)
    assert emb.calls == 2, "清缓存后才重算"


def test_missing_embedder_is_recorded_not_fatal():
    fx = fixture()
    req = engine.RecallRequest(plan=plan(), scope_set=readable())
    res = engine.run_recall(req, world=fx["world"], index=fx["index"], embedder=None)
    assert res.ok
    assert res.notes["embedder_skipped"] == "no_embedder"
    assert res.channel_counts["vector"] == 0


def test_reranker_only_sees_tier_b():
    fx = fixture()
    rr = RecordingReranker()
    req = engine.RecallRequest(plan=plan(filters={"work_title": "龙王传说"}), scope_set=readable())
    res = engine.run_recall(req, world=fx["world"], index=fx["index"], reranker=rr)
    assert rr.seen, "重排器应当拿到 Tier B 候选"
    assert all(c.tier == "B" for c in rr.seen), "Tier A 不得进入重排（§12.4）"
    assert res.candidates[0].tier == "A", "重排不影响 Tier A 的次序"


def test_reranker_failure_degrades_quietly():
    fx = fixture()

    class Broken:
        def rerank(self, query, candidates):
            raise RuntimeError("重排模型没加载")

    req = engine.RecallRequest(plan=plan(filters={"work_title": "龙王传说"}), scope_set=readable())
    res = engine.run_recall(req, world=fx["world"], index=fx["index"], reranker=Broken())
    assert res.ok and res.candidates
    assert any(item["channel"] == "rerank" for item in res.notes["channel_error"])


def test_need_web_is_recorded_not_invented():
    fx = fixture()
    p = plan(need_web=True)
    req = engine.RecallRequest(plan=p, scope_set=readable(), need_web=True)
    res = engine.run_recall(req, world=fx["world"], index=fx["index"])
    assert res.notes["web_evidence"] == "not_implemented_in_this_wave"
    assert res.channel_counts["web"] == 0


def test_missing_scope_set_is_fail_closed():
    fx = fixture()
    req = engine.RecallRequest(plan=plan(filters={"work_title": "龙王传说"}), scope_set=None)
    res = engine.run_recall(req, world=fx["world"], index=fx["index"])
    assert res.candidates == [], "没有作用域集合时一律拒绝（fail-closed）"
    assert res.notes["scope_policy"] == "no_scope_set_deny_all"


def test_limits_are_honoured():
    fx = fixture()
    req = engine.RecallRequest(plan=plan(standalone_query="龙王传说"), scope_set=readable(),
                               limits={"fts": 1, "total": 2})
    res = engine.run_recall(req, world=fx["world"], index=fx["index"])
    assert res.channel_counts["fts"] <= 3, "每张 FTS 表各最多 1 条"
    assert len(res.candidates) <= 2


def test_pure_helpers_snippet_and_detokenize():
    assert engine.approx_text_from_tokenized("第一 一章 章龙 龙王 王降") == "第一章龙王降"
    assert engine.approx_text_from_tokenized("") == ""
    long_text = "前言" * 200 + "龙王" + "后记" * 200
    snippet = engine.make_snippet(long_text, ['"龙王"'], limit=40)
    assert "龙王" in snippet and len(snippet) <= 42, "窗口要落在命中词附近"
    assert engine.make_snippet("短文本", [], limit=40) == "短文本"


def test_server_boundary_before_limit_and_trigger():
    from wxbot_studio.search import indexer
    world, index = build_world(), build_index(False)
    for uid, ts in (("old", 10), ("self", 11), ("same", 12), ("future", 13)):
        body = "龙王传说 第一章 故事" if uid == "old" else "龙王传说"
        world.execute("INSERT INTO messages(msg_uid,group_scope_id,content,ts_ms,created_at)"
                      " VALUES(?,?,?,?,?)", (uid, GROUP_A, body, ts, TS))
        indexer.upsert_message_doc(index, msg_uid=uid, ts_ms=ts, group_scope_id=GROUP_A,
                                   content=body, now=TS)

    def hits(upper):
        req = engine.RecallRequest(plan(standalone_query="龙王传说", filters={"time_to_ms": upper}),
                                   readable(), GROUP_A, before_ms=12, trigger_msg_uid="self",
                                   limits={"fts": 1})
        result = engine.run_recall(req, world=world, index=index)
        assert not result.notes.get("channel_error")
        return [c.msg_uid for c in result.candidates if c.msg_uid]

    assert hits(100) == ["old"]
    assert hits(9) == []
    world.execute("UPDATE messages SET ts_ms=20 WHERE msg_uid='old'")
    assert hits(100) == []


def test_cross_group_alias_and_mismatched_group():
    world = build_world()
    p = plan(standalone_query="老龙", filters={"work_title": "老龙"})
    req = engine.RecallRequest(p, readable(), GROUP_A, limits={"prefilter_channels": 0})
    index = build_index(False)
    assert engine.run_recall(req, world=world, index=index).candidates
    world.execute("UPDATE aliases SET scope_id=? WHERE alias='老龙'", (GROUP_B,))
    assert not engine.run_recall(req, world=world, index=index).candidates
    mismatch = engine.RecallRequest(plan(filters={"work_title": "龙王传说"}), readable(), ACCOUNT_ID)
    assert not engine.run_recall(mismatch, world=world, index=index).candidates


def test_restore_only_whitespace_inserted_at_sentence_boundaries():
    raw = "开门前。小乙说：“等我！”然后走了。W3.5 发布。"
    for snippet in ("开门前。 小乙说", "等我！” 然后走了", "开门前。 小乙说：“等我！” 然后走了"):
        span = engine._chapter_span(raw, snippet)
        assert span and raw[slice(*span)] == snippet.replace(" ", "")
    for snippet in ("开 门前。", "开门前！ 小乙说", "小乙说：“别等！” 然后走了", "W3. 5", "W3.5发布。"):
        assert engine._chapter_span(raw, snippet) is None


def test_long_unwrapped_chapter_keeps_exact_direct_speech_past_the_leading_excerpt():
    from wxbot_studio.context.compiler import CompileInput, compile_context
    from wxbot_studio.search import indexer
    from wxbot_studio.search.plan import SearchNeed
    from wxbot_studio.search.selection import select_for_need
    world, index = build_world(), build_index(False)
    quote = "正逢落潮，南风把金铃藏在瓦罐底。"
    padding = "南风推开门又关上，数着来来往往的船。"
    raw = padding * 3000 + quote + padding * 3000
    try:
        world.execute("UPDATE chapters SET content=? WHERE object_id=102", (raw,))
        indexer.write_object_chunks(index, object_id=102, scope_id=ACCOUNT_ID,
                                    header="第三章", body=raw, source_version=1, now=TS)
        need = SearchNeed(key="a", subject="龙王传说", work_title="龙王传说",
                          question="南风正逢落潮时把金铃藏在哪", sources=("chapter",))
        query = plan(standalone_query=need.question, filters={"work_title": need.work_title},
                     target_types=("chapter",))
        result = engine.run_recall(engine.RecallRequest(query, readable(), GROUP_A, before_ms=9000),
                                   world=world, index=index)
        assert not result.notes.get("source_check_error"), result.notes
        selected = select_for_need(need, result.candidates)
        packet = compile_context(CompileInput(question=need.question, candidates=selected, scope_set=readable()))
        excerpts = [i for i in packet.items if quote in i.content]
        assert len(excerpts) == 1
        p = excerpts[0].provenance
        assert p["snippet_source"] == "chapters.content" and int(p["parent_id"]) == 102
        assert quote in raw[p["span_start"]:p["span_end"]] and p["span_start"] > 50_000
        assert len(packet.render()[-1]["content"]) < len(raw) // 10
    finally:
        index.close()
        world.close()


def test_chunk_recheck_rejects_other_chapters_and_cross_group_aliases():
    from wxbot_studio.search import indexer
    from wxbot_studio.search.plan import SearchNeed
    from wxbot_studio.search.selection import select_for_need
    world, index = build_world(), build_index(False)
    try:
        for oid in (102,103):
            content="这段原句在相邻两章都出现了。"
            world.execute("UPDATE chapters SET content=? WHERE object_id=?",(content,oid))
            indexer.write_object_chunks(index, object_id=oid, scope_id=ACCOUNT_ID,
                                        header="第三章", body=content, source_version=1, now=TS)
        def chapters(title, order=None):
            filters={"work_title":title}
            if order is not None:
                filters["chapter_order"]=order
            req=engine.RecallRequest(plan(standalone_query="这段原句",filters=filters,target_types=("chapter",)),
                                     readable(),GROUP_A,before_ms=9000)
            got=engine.run_recall(req,world=world,index=index)
            assert not got.notes.get("source_check_error"), got.notes
            return [c for c in got.candidates if c.provenance.get("snippet_source")=="chapters.content"],got.notes
        hits,notes=chapters("龙王传说",3)
        assert hits and all(str(c.object_id or c.provenance.get("parent_id"))=="102" for c in hits)
        assert notes.get("chapter_filter_dropped",0)>0
        both,_=chapters("龙王传说")
        assert {"102","103"} <= {str(c.object_id or c.provenance.get("parent_id")) for c in both}
        hits,_=chapters("老龙",4)
        assert hits and all(str(c.object_id or c.provenance.get("parent_id"))=="103" for c in hits)
        need=SearchNeed(key="n",subject="老龙",question="这段原句",sources=["chapter"],work_title="老龙")
        assert select_for_need(need,hits)
        world.execute("UPDATE aliases SET scope_id=? WHERE alias='老龙'",(GROUP_B,))
        assert not chapters("老龙",4)[0]
        assert not chapters("另一本同名章节的书",3)[0]
    finally:
        world.close()
        index.close()


def test_chapter_whitespace_round_trip_and_cross_boundary():
    from wxbot_studio.search import indexer
    world, index = build_world(), build_index(False)
    try:
        raw = "引言。\r\n　　龙王传说终章。\n\n  铜铃不响，藏在木匣里。"
        world.execute("UPDATE chapters SET content=? WHERE object_id=102", (raw,))
        indexer.write_object_chunks(index, object_id=102, scope_id=ACCOUNT_ID, header="第三章",
                                    body="龙王传说终章。 铜铃不响", source_version=1, now=TS)
        for q in ("龙王传说", "铜铃不响，藏在木匣里"):
            req = engine.RecallRequest(plan(standalone_query=q), readable(), GROUP_A, before_ms=9000)
            got = engine.run_recall(req, world=world, index=index)
            hit = next(c for c in got.candidates if c.provenance.get("parent_id") == "102")
            prov = hit.provenance
            assert prov["snippet_source"] == "chapters.content"
            assert hit.snippet == raw[prov["span_start"]:prov["span_end"]]
            assert q in hit.snippet and "\n\n  " in hit.snippet
        assert engine._chapter_span(raw, "龙王传说终章。 铜铃已响") is None
        assert engine._chapter_span(raw, "龙王传说终章。铜铃不响") is None
        assert engine._chapter_span("甲" + " " * 1000 + "乙", "甲 乙") is None
        assert engine._include_split_quote("一二三四五六七八", (3, 8), "二三四") == (1, 6)
        assert engine._include_split_quote("一二三四五六七八", (0, 4), "六七") == (0, 4)
        assert engine._include_split_quote("一二三一二三四", (0, 2), "二三") == (0, 2)
    finally:
        index.close()
        world.close()


def test_stale_and_archived_chunks_before_rerank():
    from wxbot_studio.search import indexer
    world, index = build_world(), build_index()
    req = engine.RecallRequest(plan(standalone_query="龙王传说"), readable(), GROUP_A, before_ms=9000)

    def chunks():
        result = engine.run_recall(req, world=world, index=index, embedder=HashEmbedder(dimension=DIMENSION))
        assert not result.notes.get("channel_error")
        return [c for c in result.candidates if c.provenance.get("parent_id") == "101"]

    assert set(chunks()[0].provenance["channels"]) >= {"fts", "vector"}
    world.execute("UPDATE objects SET version=2 WHERE id=101")
    assert not chunks()
    row = next(r for r in indexer.list_objects(world) if r["object_id"] == 101)
    indexer.write_object_chunks(index, object_id=101, scope_id=ACCOUNT_ID, header="新稿",
                                body="龙王传说", source_version=row["source_version"], now=TS)
    assert chunks()
    world.execute("UPDATE objects SET status='archived' WHERE id=101")
    assert not chunks()


def test_episode_cutoff_checks_end_in_both_channels():
    world, index = build_world(), build_index()
    from wxbot_studio.search import indexer
    indexer.write_object_chunks(index, object_id=107, scope_id=GROUP_A, header="摘要",
                                body="龙王传说", now=TS)

    def hits(before):
        req = engine.RecallRequest(plan(standalone_query="龙王传说", target_types=("episode",)),
                                   readable(), GROUP_A, before_ms=before)
        res = engine.run_recall(req, world=world, index=index)
        assert not res.notes.get("channel_error")
        assert any(c.provenance.get("parent_id") == "107" for c in res.candidates) == (before > 6000)
        return res.channel_counts["episode"]
    assert hits(6000) == 0
    assert hits(6001) == 2


def main():
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS " + name)
        except Exception:
            failed += 1
            print("FAIL " + name)
            traceback.print_exc()
    print()
    print(str(len(tests) - failed) + " passed, " + str(failed) + " failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
