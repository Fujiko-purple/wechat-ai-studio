"""在同一只读快照上比较原库和单份草案的本地检索。不发消息、不调模型、不写正式库。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from ..context.compiler import CompileInput, compile_context
from ..context.grounding import resolve_scopes
from ..ontology import draft_policy, repo
from ..search import indexer
from ..search.engine import RecallRequest, run_recall
from ..search.plan import SearchPlan
from ..storage import db, schema_index, schema_world


# 每份草案的所有问法复用一对内存库。限制的是两份副本各自的数据库页数。
_MAX_BYTES = 96 * 1024 * 1024
_METHOD = "仅用原问做本地全文检索和上下文编译。计入目标条目入选，未验证答案或事实正确性。"
_ALIAS_METHOD = "原问本地全文检索和上下文编译，另用问句中完整出现的可见名称或别名匹配。未验证语义回答。"


class _Unavailable(ValueError):
    pass


def _snapshot(source, mem, *, knowledge: bool, evidence):
    """主库为私有内存库，磁盘库仅只读挂载。BEGIN 固定本次读快照至连接关闭。"""
    if source is None:
        raise _Unavailable("缺少知识库或检索索引，未试查。")
    mem.execute("PRAGMA temp_store = MEMORY")
    size = mem.execute("PRAGMA page_size").fetchone()[0]
    mem.execute("PRAGMA main.max_page_count = " + str(_MAX_BYTES // size))
    path = source.execute("PRAGMA database_list").fetchone()[2]
    if not path:
        # 内存测试库无文件可挂载。未提交事务上的在线备份可能阻塞，直接报告不可用。
        pages = source.execute("PRAGMA page_count").fetchone()[0]
        page_size = source.execute("PRAGMA page_size").fetchone()[0]
        if pages * page_size > _MAX_BYTES or source.in_transaction:
            raise _Unavailable("试验副本过大或存在未提交的事务。")
        source.backup(mem)
        mem.execute("PRAGMA main.max_page_count = " + str(_MAX_BYTES // page_size))
        mem.execute("BEGIN")
        return
    if knowledge:
        schema_world.init(mem)
    else:
        schema_index.init(mem)
        # 先移除空内存表，挂载后名称解析直接走只读消息和事件索引。
        for table in ("fts_messages", "fts_episodes", "message_docs", "episode_docs"):
            mem.execute("DROP TABLE main." + table)
    mem.execute("ATTACH DATABASE ? AS frozen", (Path(path).as_uri() + "?mode=ro",))
    mem.execute("BEGIN")
    if knowledge:
        # 普通群消息、事件长文直接读取快照。只复制知识对象和维护外键所需的行。
        for table in (
            "scopes",
            "accounts",
            "groups",
            "account_groups",
            "objects",
            "members",
            "works",
            "chapters",
            "entities",
            "memes",
            "aliases",
        ):
            mem.execute(f"INSERT INTO main.{table} SELECT * FROM frozen.{table}")
        for uid in evidence:
            mem.execute("INSERT INTO main.messages SELECT * FROM frozen.messages WHERE msg_uid=?", (uid,))
            mem.execute(
                "INSERT INTO main.object_sources SELECT * FROM frozen.object_sources WHERE msg_uid=?", (uid,)
            )
        # A view has no implicit rowid. Preserve the snapshot order for equal timestamps.
        mem.execute("CREATE TEMP VIEW messages AS SELECT rowid AS rowid, * FROM frozen.messages")
        for table in ("episodes", "group_members"):
            mem.execute(f"CREATE TEMP VIEW {table} AS SELECT * FROM frozen.{table}")
    else:
        # 保留原切片号、版本、上下文头和分词，含干扰项以维持 BM25 语料构成。
        # 不复制向量、不重切全库，所有问法共用这一份全文索引。
        mem.execute("INSERT INTO main.chunks SELECT * FROM frozen.chunks")
        mem.execute(
            "INSERT INTO main.fts_chunks(rowid, tokenized_text) SELECT chunk_id, tokenized_text FROM main.chunks"
        )


def _validate(world, scope, draft, before_ms):
    resolved = resolve_scopes(
        world, account_scope_id=scope.account_scope_id, group_scope_id=scope.group_scope_id
    )
    if not resolved.allowed or resolved.scope_set != scope:
        raise _Unavailable("账号或群的可见范围已变化，需重新检查。")
    policy = draft_policy.reconstruct(
        world,
        scope.account_scope_id,
        scope.group_scope_id,
        draft["action"],
        draft["kind"],
        draft["target"],
        draft["payload"],
        draft["evidence"],
    )
    if any(draft.get(k) != v for k, v in policy.items()):
        raise _Unavailable("草案、证据或目标版本已变化，请重新整理。")
    for uid in draft["evidence"]:
        if not world.execute(
            "SELECT 1 FROM messages WHERE msg_uid=? AND ts_ms<?", (uid, before_ms)
        ).fetchone():
            raise _Unavailable("证据超过本次试查截止点。")


def _check_target_index(index, draft):
    """已有对象若未同步，重新切片本身就会改善入选，不能把这个变化归因给草案。"""
    if draft["target"] is None:
        return
    versions = {
        row[0]
        for row in index.execute(
            "SELECT DISTINCT source_version FROM chunks WHERE parent_type='object' AND parent_id=?",
            (str(draft["target"]),),
        )
    }
    if versions != {draft["base_version"]}:
        raise _Unavailable("原条目的索引缺失或版本不一致，需先核对索引再试查。")


def _simulate(world, index, scope, draft):
    target, payload, kind = draft["target"], draft["payload"], draft["kind"]
    if draft["action"] == "create_object":
        target = repo.create_object(world, kind, scope.group_scope_id, payload["fields"])
    elif draft["action"] == "update_object":
        repo.update_object(world, target, draft["base_version"], payload["fields"], scope_set=scope)
    elif draft["action"] == "add_alias":
        world.execute(
            "INSERT INTO main.aliases(alias, target_object_id, scope_id, match_mode, created_at, updated_at)"
            " VALUES (?, ?, ?, 'exact', ?, ?)",
            (
                payload["alias"],
                target,
                payload["scope_id"],
                schema_world.utc_now_iso(),
                schema_world.utc_now_iso(),
            ),
        )
        repo.touch_object(world, target)
    else:
        world.execute(
            "INSERT INTO main.object_sources(object_id, msg_uid, source_role, created_at) VALUES(?, ?, ?, ?)",
            (target, payload["msg_uid"], payload["source_role"], schema_world.utc_now_iso()),
        )
        repo.touch_object(world, target)
    obj = repo.get_object(world, target, scope_set=scope)
    draft_policy.attach_sources(world, draft, target, schema_world.utc_now_iso())
    header, body = indexer.compose_object_text(kind, obj)
    indexer.write_object_chunks(
        index,
        object_id=target,
        scope_id=scope.group_scope_id,
        source_version=obj["version"],
        header=header,
        body=body,
    )
    return target


def _name_filters(world, scope, question):
    """只用当前目录与问题字面。不把别名替换成标准名，未接通的类型不模拟增益。"""
    fields = {"work": "work_title", "member": "member_name", "entity": "entity_name"}
    names = world.execute(
        """
        WITH names(oid, term) AS (
            SELECT object_id, title FROM works
            UNION ALL SELECT object_id, display_name FROM members
            UNION ALL SELECT object_id, canonical_name FROM entities
            UNION ALL SELECT target_object_id, alias FROM aliases
              WHERE scope_id IN (?,?,?) AND match_mode IN ('exact','substring')
        )
        SELECT o.object_type, n.oid, n.term FROM names n JOIN objects o ON o.id=n.oid
        WHERE o.status='active' AND o.scope_id IN (?,?,?) AND n.term<>'' AND instr(?, n.term)>0
    """,
        (*scope.readable_ids(), *scope.readable_ids(), question),
    )
    matched = {}
    for kind, oid, term in names:
        if kind in fields:
            matched.setdefault(fields[kind], set()).add((oid, term))
    # 同一字段有多个对象或多个叫法时保留全文检索，不代替规划模型消歧。
    return {field: next(iter(hits))[1] for field, hits in matched.items() if len(hits) == 1}


def _probe(world, index, scope, question, before_ms, target, evidence, names, *, locate_literal=True):
    # 目标和参考证据只在编译完成后判分，严禁传入检索查询。
    filters = _name_filters(world, scope, question) if names else {}
    plan = SearchPlan(intent="local", standalone_query=question, filters=filters)
    request = RecallRequest(plan, scope, scope.group_scope_id, before_ms=before_ms, locate_literal=locate_literal)
    result = run_recall(request, world=world, index=index)
    if result.notes.get("channel_error") or result.notes.get("source_check_error"):
        raise _Unavailable("检索通道或原文核验异常，结果不可比较。")
    packet = compile_context(
        CompileInput(question=question, plan=plan, scope_set=scope, candidates=result.candidates)
    )
    if any(
        c.scope_id not in scope.readable_ids()
        or (
            c.msg_uid
            and (c.scope_id != scope.group_scope_id or c.provenance.get("ts_ms", before_ms) >= before_ms)
        )
        for c in result.candidates
    ):
        raise _Unavailable("候选超出可见范围或时间边界，已中止试查。")
    identities = {
        c.identity
        for c in result.candidates
        if target is not None
        and (
            c.object_id == str(target)
            or (
                c.provenance.get("parent_type") == "object"
                and str(c.provenance.get("parent_id")) == str(target)
            )
        )
    }
    selected = [it.content for it in packet.items if it.provenance.get("identity") in identities]
    original = any(it.provenance.get("msg_uid") in evidence for it in packet.items)
    return bool(identities), selected, original, bool(filters)


def _report(cases, action):
    gains = sum(c["change"] == "改善" for c in cases)
    losses = sum(c["change"] == "退步" for c in cases)
    misses = sum(c["positive"] and not c["after"] for c in cases)
    false_hits = sum(not c["positive"] and c["after"] for c in cases)
    summary = (
        f"目标入选情况改善 {gains} 题，退步 {losses} 题。正例未入选 {misses} 题，反例误入 {false_hits} 题。"
    )
    if action == "add_source":
        summary += "补来源只增强可追溯性，未改变正文。"
    if action == "add_alias":
        summary += "仅别名试查增加完整名称匹配，当前检索器只直接支持作品和成员别名。"
    return dict(status="warning" if misses or false_hits or not gains else "ok", summary=summary, cases=cases)


def compare(world, index, scope, draft: dict, *, before_ms: int, selected_material=None) -> dict:
    """运行固定原问对照，返回可展示的计数，不输出检索命中原文或数据库错误。"""
    names = isinstance(draft, dict) and draft.get("action") == "add_alias"
    method = _ALIAS_METHOD if names else _METHOD
    try:
        if not scope or type(before_ms) is not int or before_ms <= 0:
            raise _Unavailable("缺少有效的群范围或时间截止点。")
        evidence = draft["evidence"]
        if not isinstance(evidence, list) or not 1 <= len(evidence) <= 8:
            raise _Unavailable("缺少本群原消息，无法验证试查条件。")
        positives, negatives = draft["positives"], draft["negatives"]
        if not (
            isinstance(positives, list)
            and isinstance(negatives, list)
            and len(positives) >= 2
            and len(negatives) >= 1
            and len(positives) + len(negatives) <= 12
        ):
            raise _Unavailable("需要至少两个正例和一个反例，合计最多 12 题。")
        questions = [q.strip() for q in positives + negatives]
        if any(not q or len(q) > 2000 for q in questions) or len(set(questions)) != len(questions):
            raise _Unavailable("试查问法为空、过长或重复。")
        with closing(db.connect_memory()) as w, closing(db.connect_memory()) as idx:
            _snapshot(world, w, knowledge=True, evidence=evidence)
            _validate(w, scope, draft, before_ms)
            _snapshot(index, idx, knowledge=False, evidence=evidence)
            _check_target_index(idx, draft)
            baseline = [
                _probe(w, idx, scope, q, before_ms, draft["target"], evidence, names) for q in questions
            ]
            target = _simulate(w, idx, scope, draft)
            cases = []
            for i, q in enumerate(questions):
                positive = i < len(positives)
                recalled, old, old_msg, old_name = baseline[i]
                now_recalled, new, new_msg, new_name = _probe(
                    w, idx, scope, q, before_ms, target, evidence, names
                )
                if selected_material is not None:
                    # Only the proposed object's own compiled material. No other hits, chat or labels.
                    selected_material[q] = [s[:420] for s in new[:2]]
                before, after = bool(old), bool(new)
                change = "不变" if before == after else ("改善" if after == positive else "退步")
                if after:
                    note = "目标材料已入选" if positive else "反例也选入了目标材料"
                elif now_recalled:
                    note = "检索命中，编译后未入选"
                else:
                    note = "没有命中目标条目"
                if new_msg:
                    note += "。已入选相关群聊原话"
                cases.append(
                    dict(
                        text=q,
                        positive=positive,
                        before=before,
                        after=after,
                        before_recalled=recalled,
                        after_recalled=now_recalled,
                        before_evidence=old_msg,
                        after_evidence=new_msg,
                        before_name_filter=old_name,
                        after_name_filter=new_name,
                        material_changed=old != new,
                        change=change,
                        note=note,
                    )
                )
            return dict(
                _report(cases, draft["action"]),
                method=method,
                locate_literal=True,
                before_ms=before_ms,
                fingerprint=draft["fingerprint"],
                questions_hash=draft_policy.digest([positives, negatives]),
            )
    except _Unavailable as exc:
        return dict(status="unavailable", summary=str(exc), cases=[], method=method)
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) == sqlite3.SQLITE_FULL:
            return dict(
                status="unavailable", summary="隔离副本超出内存页预算，未完成试查。", cases=[], method=method
            )
        return dict(
            status="unavailable", summary="无法读取检索快照，请检查知识库和索引。", cases=[], method=method
        )
    except draft_policy.DraftError:
        return dict(status="unavailable", summary="草案或证据未通过权限与版本复核。", cases=[], method=method)
    except (
        sqlite3.Error,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
        repo.RepositoryError,
    ):
        return dict(
            status="unavailable",
            summary="无法构建完整的隔离对照，请检查库、草案版本和内存容量。",
            cases=[],
            method=method,
        )

def replay_changes(
    world, index, scope, plans, posts, samples, target, recent, *, show_material=False
):
    """对同一批真实发言逐步试放改动。编号、线索、审核意见和后续回应一律不作为查询。"""
    from ..context.grounding import read_turn_window
    from ..context.timeline import window
    from . import view_trials

    if not samples or recent not in (100, 150, 200) or not 1 <= len(posts) <= 300:
        raise _Unavailable("缺少提问或原帖批次不适合在本机试查。")
    evidence = {p["msg_uid"] for p in posts}
    boundary = min(row["ts_ms"] for row, _ in samples)
    if any(
        p["ts_ms"] >= boundary or p["group_scope_id"] != scope.group_scope_id
        for p in posts
    ):
        raise _Unavailable("发言与原帖的时间或群不匹配。")
    with closing(db.connect_memory()) as w, closing(db.connect_memory()) as ix:
        _snapshot(world, w, knowledge=True, evidence=evidence)
        _snapshot(index, ix, knowledge=False, evidence=evidence)
        resolved = resolve_scopes(
            w,
            account_scope_id=scope.account_scope_id,
            group_scope_id=scope.group_scope_id,
        )
        if not resolved.allowed or resolved.scope_set != scope:
            raise _Unavailable("请重新核对本群权限。")
        for row in [*posts, *(r for r, _ in samples)]:
            current = w.execute(
                "SELECT * FROM messages WHERE msg_uid=? AND group_scope_id=?",
                (row["msg_uid"], scope.group_scope_id),
            ).fetchone()
            if not current or any(current[k] != row[k] for k in row.keys()):
                raise _Unavailable("原帖或发言已发生变化，请重新打开。")
        for changes in plans.values():
            for change in changes:
                if not set(change["evidence"]) <= evidence:
                    raise _Unavailable("试验材料不在本批原帖中。")
                _validate(w, scope, change, boundary)
                _check_target_index(ix, change)
        results = []
        for row, question in samples:
            uid, stamp = row["msg_uid"], row["ts_ms"]
            prior, _, turn = read_turn_window(
                w,
                resolved,
                recent_limit=recent,
                before_ms=stamp,
                trigger_msg_uid=uid,
                sender_wxid=row["sender_wxid"],
                sender_name=row["sender_name"],
                quote_uid=row["quote_uid"],
            )
            timeline = window(prior, recent)
            inline = [r for r in timeline if not r.get("outside_window")]
            if any(r["ts_ms"] >= stamp or r["msg_uid"] == uid for r in timeline):
                raise _Unavailable("前文越过了发言时刻。")
            results.append(
                dict(
                    inside=sum(r["msg_uid"] in evidence for r in inline),
                    recent=len(inline),
                    chars=sum(len(r["text"]) for r in inline),
                    source=(uid, stamp, question, timeline, turn),
                )
            )
        for step, changes in {"base": [], **plans}.items():
            if not changes and step != "base":
                for result in results:
                    result[step] = dict(result[result["previous"]], changed=False)
                    result["previous"] = step
                continue
            for change in changes:
                _simulate(w, ix, scope, change)
            for result in results:
                uid, stamp, question, timeline, turn = result["source"]
                plan = SearchPlan(intent="local", standalone_query=question)
                batches = view_trials.collect(
                    w, ix, scope, plan, stamp, uid, locate_literal=True
                )
                trial = view_trials.compile_trial(
                    w, ix, scope, question, plan, timeline, batches, turn=turn
                )
                if trial.failed:
                    raise _Unavailable("检索通道未完整返回，暂停本次比较。")
                items = [
                    item
                    for item in trial.packet.items
                    if item.provenance.get("identity")
                ]
                if any(
                    i.provenance.get("msg_uid")
                    and (
                        i.provenance.get("ts_ms", stamp) >= stamp
                        or i.provenance["msg_uid"] == uid
                    )
                    for i in items
                ):
                    raise _Unavailable("材料越过提问时刻。")
                orders = {
                    item.provenance["chapter_order"]
                    for item in items
                    if item.provenance.get("work_object_id") == target
                    and item.provenance.get("snippet_source") == "chapters.content"
                    and item.provenance.get("chapter_order") is not None
                }
                # 切片编号可能因重建而改变。比较真实入选内容及其来源，不比较自增的切片号。
                material = draft_policy.digest(
                    [
                        [
                            i.provenance.get("msg_uid")
                            or i.provenance.get("parent_id")
                            or i.provenance.get("object_id"),
                            i.content,
                        ]
                        for i in items
                    ]
                )
                result[step] = dict(
                    orders=sorted(orders),
                    selected=len(items),
                    changed=material != result.get("material", material),
                )
                if show_material:
                    result[step]["passages"] = [item.content for item in items]
                result.update(previous=step, material=material)
        return [
            {
                k: v
                for k, v in row.items()
                if k not in {"material", "previous", "source"}
            }
            for row in results
        ]
