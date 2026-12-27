"""W4 长期治理辅助测试：内容版本覆盖、过期稿、成员时效/身份、更正与反例试验。"""
from __future__ import annotations

import copy
import json
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from wxbot_studio.curator import longitudinal as L


def _item(item_id, scope_id, version, digest, updated, permission="p1", **extra):
    value = {
        "item_id": item_id, "scope_id": scope_id, "content_version": version,
        "content_digest": digest, "updated_at_ms": updated, "permission_digest": permission,
    }
    value.update(extra)
    return value


def _receipt(receipt_id, scope_id, item_id, version, digest, permission, at):
    return {
        "receipt_id": receipt_id, "scope_id": scope_id, "item_id": item_id,
        "content_version": version, "content_digest": digest,
        "permission_digest": permission, "reviewed_at_ms": at,
    }


def _draft(draft_id, scope_id, item_id, version, digest, permission, created, **extra):
    value = {
        "draft_id": draft_id, "scope_id": scope_id, "item_id": item_id,
        "basis_version": version, "basis_digest": digest, "permission_digest": permission,
        "created_at_ms": created,
    }
    value.update(extra)
    return value


def _dispute(dispute_id, scope_id, item_id, version, digest, **extra):
    value = {
        "dispute_id": dispute_id, "scope_id": scope_id, "item_id": item_id,
        "content_version": version, "content_digest": digest,
    }
    value.update(extra)
    return value


def _member(record_id, kind, *, occurred, recorded, start=None, end=None, summary=None,
            group=3, member=1, identity="id:one", refs=()):
    return {
        "record_id": record_id, "group_id": group, "member_id": member,
        "identity_digest": identity, "kind": kind,
        "summary": summary or ("合成事件 " + record_id),
        "occurred_at_ms": occurred, "recorded_at_ms": recorded,
        "valid_from_ms": start, "valid_to_ms": end, "source_refs": list(refs),
    }


def _correction(correction_id, target, *, mode, recorded, retro=False, effective=None,
                group=3, member=1, identity="id:one"):
    return {
        "correction_id": correction_id, "corrects_id": target, "group_id": group,
        "member_id": member, "identity_digest": identity, "mode": mode,
        "recorded_at_ms": recorded, "applies_retroactively": retro,
        "effective_from_ms": effective,
    }


def _expect_error(code, fn):
    try:
        fn()
    except L.LongitudinalError as exc:
        assert exc.code == code, (exc.code, code, exc.message)
    else:
        raise AssertionError(f"应拒绝并返回错误码 {code}")


# ---------------------------------------------------------------- 长期治理覆盖


def test_coverage_unprocessed_changed_permission_disputes_and_scope_isolation():
    items = [
        _item("a", "g1", "3", "da3", 100),
        _item("b", "g1", "1", "db1", 200),
        _item("c", "g1", "1", "dc1", 300, permission="p2"),
        _item("d", "g1", "1", "dd1", 400),
        _item("e", "g1", "1", "de1", 600),
        _item("f", "g1", "1", "df1", 700),
        _item("h", "g1", "1", "dh1", 800),
        _item("g", "g1", "1", "dg1", 900),
        _item("a", "g2", "7", "da7", 500, permission="p2"),
    ]
    receipts = [
        _receipt("r_a", "g1", "a", "3", "da3", "p1", 50),
        _receipt("r_b", "g1", "b", "1", "db0", "p1", 150),
        _receipt("r_c", "g1", "c", "1", "dc1", "p1", 250),
        _receipt("r_e", "g1", "e", "1", "de1", "p1", 260),
        _receipt("r_f", "g1", "f", "1", "df1", "p1", 270),
        _receipt("r_h", "g1", "h", "1", "dh1", "p1", 280),
        _receipt("r_g_future", "g1", "g", "1", "dg1", "p1", 1200),
    ]
    disputes = [
        _dispute("q_e", "g1", "e", "1", "de1", status="open", opened_at_ms=100),
        _dispute("q_f", "g1", "f", "1", "df1", status="resolved", opened_at_ms=100, resolved_at_ms=900),
        _dispute("q_h", "g1", "h", "0", "dh0", status="open", opened_at_ms=100),
    ]
    original = copy.deepcopy((items, receipts, disputes))
    report = L.analyze_longitudinal_coverage(items, receipts, disputes=disputes, as_of_ms=1000)
    assert (items, receipts, disputes) == original and report["schema"] == "w4.longitudinal.coverage.v1"
    lookup = lambda rows: {(row["scope_id"], row["item_id"]): row for row in rows}
    unprocessed, changed, recheck = lookup(report["unprocessed"]), lookup(report["changed"]), lookup(report["recheck"])
    assert set(unprocessed) == {("g1", "d"), ("g1", "g"), ("g2", "a")}
    assert unprocessed[("g1", "d")]["reasons"] == ["never_reviewed"]
    assert unprocessed[("g1", "g")]["reasons"] == ["never_reviewed"]
    assert unprocessed[("g2", "a")]["content_version"] == "7"
    assert set(changed) == {("g1", "b")}
    assert changed[("g1", "b")]["reasons"] == ["content_changed"]
    assert changed[("g1", "b")]["previous_digest"] == "db0"
    assert set(recheck) == {("g1", "c"), ("g1", "e")}
    assert recheck[("g1", "c")]["reasons"] == ["permission_changed"]
    assert recheck[("g1", "e")]["reasons"] == ["open_disagreement"]
    assert [row["dispute_id"] for row in report["open_disputes"]] == ["q_e"]
    assert [(row["dispute_id"], row["reason"]) for row in report["stale_disputes"]] == [("q_h", "stale_basis")]
    # g2/a 与 g1/a 同 item_id 也不能借用 g1 回执；当前分歧不能因普通回执通过而隐藏。
    assert report["counts"] == {
        "input_items": 9, "active_items": 9, "future_items_ignored": 0,
        "future_receipts_ignored": 1, "active_drafts": 0,
        "unprocessed": 3, "changed": 1, "recheck": 2, "unchanged": 3, "queued": 6,
        "covered_by_fresh_draft": 0, "fresh_drafts": 0, "stale_drafts": 0,
        "open_disputes": 1, "stale_disputes": 1,
    }
    assert {key for key in lookup(report["queued"])} == {
        ("g1", "b"), ("g1", "c"), ("g1", "d"), ("g1", "e"), ("g1", "g"), ("g2", "a"),
    }
    assert "截至观察时刻" in report["summary"] and "9" in report["summary"]


def test_coverage_drafts_fresh_stale_expired_future_and_unavailable_avoid_duplicate_work():
    items = [
        _item("a", "g1", "2", "da2", 100, permission="p2"),
        _item("b", "g1", "1", "db1", 100),
        _item("c", "g1", "1", "dc1", 100, readable=False),
        _item("d", "g1", "1", "dd1", 100, removed_at_ms=900),
        _item("fut", "g1", "1", "dfut", 1100),
    ]
    drafts = [
        _draft("d1", "g1", "a", "2", "da2", "p2", 500, expires_at_ms=1500),
        _draft("d2", "g1", "a", "1", "da1", "p2", 400),
        _draft("d3", "g1", "b", "1", "db1", "p2", 400),
        _draft("d4", "g1", "b", "1", "db1", "p1", 400, expires_at_ms=900),
        _draft("d5", "g1", "c", "1", "dc1", "p1", 400),
        _draft("d6", "g1", "d", "1", "dd1", "p1", 400),
        _draft("d7", "g1", "a", "2", "da2", "p2", 1200, expires_at_ms=1500),
        _draft("d8", "g1", "b", "1", "db1", "p1", 400, status="applied"),
        _draft("d9", "g2", "x", "1", "dx1", "p1", 400),
        _draft("d10", "g1", "fut", "1", "dfut", "p1", 400),
    ]
    report = L.analyze_longitudinal_coverage(items, drafts=drafts, as_of_ms=1000)
    assert [row["draft_id"] for row in report["fresh_drafts"]] == ["d1"]
    stale = {row["draft_id"]: row for row in report["stale_drafts"]}
    assert stale["d2"]["reasons"] == ["content_changed"]
    assert stale["d3"]["reasons"] == ["permission_changed"]
    assert stale["d4"]["reasons"] == ["expired"]
    assert stale["d5"]["reasons"] == ["item_unavailable"]
    assert stale["d6"]["reasons"] == ["item_unavailable"]
    assert stale["d7"]["reasons"] == ["not_yet_valid"]
    assert stale["d9"]["reasons"] == ["item_unavailable"]
    assert stale["d10"]["reasons"] == ["item_unavailable"]
    assert "d8" not in stale and "d8" not in {row["draft_id"] for row in report["fresh_drafts"]}
    unprocessed = {row["item_id"]: row for row in report["unprocessed"]}
    assert set(unprocessed) == {"a", "b"}, "不可读、已移除或尚未到更新时刻的内容不应暴露为待处理"
    assert unprocessed["a"]["covered_by_fresh_draft"] is True
    assert unprocessed["a"]["fresh_draft_ids"] == ["d1"]
    assert unprocessed["b"]["covered_by_fresh_draft"] is False
    assert [row["item_id"] for row in report["queued"]] == ["b"], "已有最新工作稿的内容不应重复排队"
    assert report["counts"]["active_drafts"] == 9 and report["counts"]["fresh_drafts"] == 1
    assert report["counts"]["stale_drafts"] == 8 and report["counts"]["queued"] == 1
    assert report["counts"]["active_items"] == 2 and report["counts"]["future_items_ignored"] == 1
    assert report["counts"]["covered_by_fresh_draft"] == 1
    assert stale["d4"]["current_version"] == "1" and stale["d2"]["current_digest"] == "da2"


def test_coverage_future_receipt_not_counted_and_input_validation():
    items = [_item("live", 1, "2", "dnew", 100), _item("future_item", 1, "1", "d2", 1200)]
    receipts = [
        _receipt("old", 1, "live", "1", "d1", "p1", 50),
        _receipt("future", 1, "live", "2", "dnew", "p1", 1500),
    ]
    report = L.analyze_longitudinal_coverage(items, receipts, as_of_ms=1000)
    assert [row["item_id"] for row in report["changed"]] == ["live"], "未来回执即使与当前内容相同也不得掩盖变化"
    assert report["changed"][0]["previous_receipt_id"] == "old"
    assert report["unprocessed"] == []
    assert report["counts"]["future_items_ignored"] == 1
    assert report["counts"]["future_receipts_ignored"] == 1
    # 只有未来回执时仍按未处理排队，不能提前记作完成。
    only_future = L.analyze_longitudinal_coverage(
        [_item("live2", 1, "1", "d1", 100)],
        [_receipt("future", 1, "live2", "1", "d1", "p1", 1500)], as_of_ms=1000,
    )
    assert [row["item_id"] for row in only_future["unprocessed"]] == ["live2"]
    assert only_future["counts"]["future_receipts_ignored"] == 1

    base = _item("x", 1, "1", "d1", 10)
    _expect_error("invalid_time", lambda: L.analyze_longitudinal_coverage([base], as_of_ms=True))
    _expect_error("invalid_time", lambda: L.analyze_longitudinal_coverage([base], as_of_ms=-1))
    _expect_error("duplicate_item", lambda: L.analyze_longitudinal_coverage([base, base], as_of_ms=100))
    _expect_error("duplicate_receipt", lambda: L.analyze_longitudinal_coverage(
        [base], [_receipt("r", 1, "x", "1", "d1", "p1", 1), _receipt("r", 1, "x", "1", "d1", "p1", 2)], as_of_ms=100))
    _expect_error("duplicate_draft", lambda: L.analyze_longitudinal_coverage(
        [base], drafts=[_draft("d", 1, "x", "1", "d1", "p1", 1), _draft("d", 1, "x", "1", "d1", "p1", 2)], as_of_ms=100))
    _expect_error("duplicate_dispute", lambda: L.analyze_longitudinal_coverage(
        [base], disputes=[_dispute("q", 1, "x", "1", "d1"), _dispute("q", 1, "x", "1", "d1")], as_of_ms=100))
    _expect_error("invalid_draft_status", lambda: L.analyze_longitudinal_coverage(
        [base], drafts=[_draft("d", 1, "x", "1", "d1", "p1", 1, status="unknown")], as_of_ms=100))
    _expect_error("invalid_dispute_time", lambda: L.DisputeMark.from_dict(_dispute("q", 1, "x", "1", "d1", status="resolved")))
    _expect_error("invalid_dispute_time", lambda: L.DisputeMark.from_dict(_dispute("q", 1, "x", "1", "d1", status="resolved", opened_at_ms=10, resolved_at_ms=5)))
    _expect_error("invalid_dispute_time", lambda: L.DisputeMark.from_dict(_dispute("q", 1, "x", "1", "d1", status="open", resolved_at_ms=20)))
    _expect_error("invalid_digest", lambda: L.ContentItem.from_dict(_item("x", 1, "1", "bad digest", 10)))
    _expect_error("invalid_time", lambda: L.ContentItem.from_dict(_item("x", 1, "1", "d1", True)))
    _expect_error("invalid_identifier", lambda: L.ContentItem.from_dict(_item(" x", 1, "1", "d1", 10)))
    _expect_error("invalid_version", lambda: L.ContentItem.from_dict(_item("x", 1, "1", "d1", 10, content_version="v\n1")))


def test_longitudinal_coverage_empty_snapshot_and_inactive_drafts_ignored():
    report = L.analyze_longitudinal_coverage([], drafts=[
        _draft("done", 1, "x", "1", "d1", "p1", 1, status="discarded"),
        _draft("applied", 1, "x", "1", "d1", "p1", 1, status="applied"),
    ], as_of_ms=50)
    assert report["unprocessed"] == report["changed"] == report["recheck"] == []
    assert report["fresh_drafts"] == report["stale_drafts"] == []
    assert report["counts"]["active_drafts"] == 0 and report["counts"]["queued"] == 0
    assert all(value == 0 for value in report["counts"].values())


# ---------------------------------------------------------------- 成员动态/事件时效与身份


def _base_member_records():
    return [
        _member("e1", "event", occurred=100, recorded=100, summary="今晚加班", refs=("m1",)),
        _member("d1", "dynamic", occurred=100, recorded=100, start=100, end=500, summary="本周在准备考试"),
        _member("e_future", "event", occurred=1000, recorded=1000, summary="下月出差"),
        _member("e_g", "event", occurred=100, recorded=100, group=4, summary="别的群里的同名角色"),
        _member("e_m", "event", occurred=100, recorded=100, member=2, summary="同群另一个成员"),
        _member("e_id", "event", occurred=100, recorded=100, identity="id:two", summary="身份摘要已变化的记录"),
    ]


def test_member_timeline_identity_group_validity_and_knowledge_cutoff():
    records = _base_member_records()
    original = copy.deepcopy(records)
    at100 = L.query_member_timeline(
        records, group_id=3, member_id=1, identity_digest="id:one", valid_at_ms=100, known_as_of_ms=200,
    )
    assert records == original and at100["schema"] == L.TIMELINE_SCHEMA
    assert [row["record_id"] for row in at100["effective"]] == ["d1", "e1"]
    assert at100["effective"][0]["effective_from_ms"] == 100 and at100["effective"][0]["effective_to_ms"] == 500
    assert at100["effective"][0]["open_ended"] is False
    assert at100["effective"][1]["effective_to_ms"] == 101
    assert at100["excluded_counts"] == {
        "identity_changed": 1, "not_yet_recorded": 1, "other_subject": 2,
    }
    assert at100["summary"]["transient_only"] is True and at100["summary"]["permanent_profile_allowed"] is False
    serialized = json.dumps(at100, ensure_ascii=False)
    for forbidden in ("别的群里的同名角色", "同群另一个成员", "下月出差", "身份摘要已变化"):
        assert forbidden not in serialized, "时间或身份边界之外的正文不能泄漏到有效结果"
    at101 = L.query_member_timeline(
        records, group_id=3, member_id=1, identity_digest="id:one", valid_at_ms=101, known_as_of_ms=200,
    )
    assert [row["record_id"] for row in at101["effective"]] == ["d1"]
    assert at101["excluded_counts"]["outside_validity"] == 1
    at500 = L.query_member_timeline(
        records, group_id=3, member_id=1, identity_digest="id:one", valid_at_ms=500, known_as_of_ms=600,
    )
    assert at500["effective"] == []
    known_before = L.query_member_timeline(
        records, group_id=3, member_id=1, identity_digest="id:one", valid_at_ms=100, known_as_of_ms=99,
    )
    assert known_before["effective"] == [], "事务时间上尚未记录的事件不得提前可见"
    assert known_before["excluded_counts"]["not_yet_recorded"] == 3
    next_identity = L.query_member_timeline(
        records, group_id=3, member_id=1, identity_digest="id:two", valid_at_ms=100, known_as_of_ms=200,
    )
    assert [row["record_id"] for row in next_identity["effective"]] == ["e_id"]
    assert "今晚加班" not in json.dumps(next_identity, ensure_ascii=False)
    future_known = L.query_member_timeline(
        records, group_id=3, member_id=1, identity_digest="id:one", valid_at_ms=1000, known_as_of_ms=1500,
    )
    assert {row["record_id"] for row in future_known["effective"]} == {"e_future"}
    other_group = L.query_member_timeline(
        records, group_id=4, member_id=1, identity_digest="id:one", valid_at_ms=100, known_as_of_ms=200,
    )
    assert [row["record_id"] for row in other_group["effective"]] == ["e_g"]
    # 查询结果可稳定 JSON 往返且输入不变。
    assert json.loads(json.dumps(at100, ensure_ascii=False)) == at100


def test_member_corrections_retract_amend_and_transaction_time():
    records = [
        _member("e_ret", "event", occurred=100, recorded=100, summary="原话后撤回"),
        _member("d_old", "dynamic", occurred=100, recorded=100, start=100, end=400, summary="旧状态"),
        _member("d_new", "dynamic", occurred=200, recorded=250, start=200, end=400, summary="新状态"),
        _member("e_retro", "event", occurred=100, recorded=100, summary="被追溯替换的事件"),
        _member("e_late", "event", occurred=100, recorded=100, summary="很晚才更正的记录"),
    ]
    corrections = [
        _correction("c_ret", "e_ret", mode="retract", recorded=300),
        _correction("c_amend", "d_old", mode="amend", recorded=250, effective=200),
        _correction("c_retro", "e_retro", mode="amend", recorded=400, retro=True),
        _correction("c_late", "e_late", mode="retract", recorded=900),
    ]

    def query(valid_at, known):
        return {row["record_id"]: row for row in L.query_member_timeline(
            records, corrections, group_id=3, member_id=1, identity_digest="id:one",
            valid_at_ms=valid_at, known_as_of_ms=known,
        )["effective"]}

    before_amend = query(150, 200)
    assert set(before_amend) == {"d_old"} and before_amend["d_old"]["effective_to_ms"] == 400, "更正尚未记录时按当时所知保留旧有效期"
    known_amend = query(150, 300)
    assert set(known_amend) == {"d_old"} and known_amend["d_old"]["effective_to_ms"] == 200
    assert known_amend["d_old"]["correction_id"] == "c_amend"
    after_amend = query(250, 300)
    assert set(after_amend) == {"d_new"}, "非追溯更正生效后旧动态不再有效，新记录独立有效"
    assert after_amend["d_new"]["effective_from_ms"] == 200
    before_new_known = query(250, 200)
    assert set(before_new_known) == {"d_old"}
    at_retracted = query(100, 300)
    assert "e_ret" not in at_retracted
    assert set(at_retracted) == {"d_old", "e_retro", "e_late"}, "只撤回目标记录，其他记录和尚未记录的更正保持原状"
    # 已记录但有效时刻未到：更正尚不生效。
    assert "e_ret" not in query(100, 350)
    # 追溯替换在已知后旧事件被替代，事件发生时刻仍可查历史但不能再作为正例。
    assert "e_retro" in query(100, 350)
    assert "e_retro" not in query(100, 450)
    assert "e_late" in query(100, 800) and "e_late" not in query(100, 900)
    # 新更正记录在 known 之前不可见：撤回 c_ret 记录于 300，known=250 仍有效。
    assert "e_ret" in query(100, 250)
    # 有效时间窗外的记录不因更正被误报为有效。
    assert "e_ret" not in query(150, 500) and "d_old" in query(150, 500)


def test_member_correction_and_record_validation_identity_protection():
    event = _member("e1", "event", occurred=100, recorded=100)
    dyn = _member("d1", "dynamic", occurred=100, recorded=100, start=100, end=400)
    kwargs = dict(group_id=3, member_id=1, identity_digest="id:one", valid_at_ms=100, known_as_of_ms=500)

    def no_effective(records, corrections=(), **overrides):
        args = dict(kwargs)
        args.update(overrides)
        return L.query_member_timeline(records, corrections, **args)

    _expect_error("identity_mismatch", lambda: no_effective([event], [_correction("c", "e1", mode="retract", recorded=200, identity="id:two")]))
    _expect_error("identity_mismatch", lambda: no_effective([event], [_correction("c", "e1", mode="retract", recorded=200, member=2)]))
    _expect_error("identity_mismatch", lambda: no_effective([event], [_correction("c", "e1", mode="retract", recorded=200, group=4)]))
    _expect_error("correction_target_missing", lambda: no_effective([event], [_correction("c", "missing", mode="retract", recorded=200)]))
    _expect_error("correction_conflict", lambda: no_effective([event], [
        _correction("c1", "e1", mode="retract", recorded=200), _correction("c2", "e1", mode="retract", recorded=250)]))
    _expect_error("invalid_correction_time", lambda: no_effective([event], [_correction("c", "e1", mode="retract", recorded=99)]))
    _expect_error("invalid_correction_window", lambda: no_effective([dyn], [_correction("c", "d1", mode="amend", recorded=250, effective=500)]))
    _expect_error("invalid_correction_window", lambda: no_effective([dyn], [_correction("c", "d1", mode="amend", recorded=250, effective=50)]))
    _expect_error("duplicate_member_record", lambda: no_effective([event, event]))
    _expect_error("duplicate_correction", lambda: no_effective([event], [_correction("e1", "e1", mode="retract", recorded=200)]))
    _expect_error("invalid_correction", lambda: no_effective([event], [_correction("c", "e1", mode="retract", recorded=200, effective=150)]))
    _expect_error("invalid_correction", lambda: no_effective([dyn], [_correction("c", "d1", mode="amend", recorded=250)]))
    _expect_error("invalid_correction", lambda: no_effective([dyn], [_correction("c", "d1", mode="amend", recorded=250, retro=True, effective=200)]))
    _expect_error("invalid_member_time", lambda: L.MemberRecord.from_dict(_member("bad", "dynamic", occurred=100, recorded=100, start=100)))
    _expect_error("invalid_member_time", lambda: L.MemberRecord.from_dict(_member("bad", "dynamic", occurred=100, recorded=100, start=50, end=400)))
    _expect_error("invalid_member_time", lambda: L.MemberRecord.from_dict(_member("bad", "event", occurred=100, recorded=100, start=101)))
    _expect_error("invalid_member_time", lambda: L.MemberRecord.from_dict(_member("bad", "event", occurred=100, recorded=99)))
    _expect_error("invalid_member_kind", lambda: L.MemberRecord.from_dict(_member("bad", "profile", occurred=100, recorded=100)))
    _expect_error("invalid_member_time", lambda: L.MemberRecord.from_dict(_member("bad", "dynamic", occurred=100, recorded=100, start=100, end=100)))
    _expect_error("invalid_digest", lambda: L.MemberRecord.from_dict(_member("bad", "event", occurred=100, recorded=100, identity="bad id")))
    _expect_error("invalid_text", lambda: L.MemberRecord.from_dict(_member("bad", "event", occurred=100, recorded=100, summary="   ")))
    _expect_error("invalid_time", lambda: no_effective([event], valid_at_ms=True))
    _expect_error("invalid_time", lambda: no_effective([event], known_as_of_ms=-1))
    assert no_effective([])["effective"] == []
    # 身份摘要不同、同名成员或别群记录绝不会被匹配为有效支持。
    same_name_other = _member("e2", "event", occurred=100, recorded=100, identity="id:two")
    assert no_effective([event, same_name_other])["effective"][0]["record_id"] == "e1"
    assert [row["record_id"] for row in no_effective([event, same_name_other])["effective"]] == ["e1"]


# ---------------------------------------------------------------- 分类辅助：反例试验与永久化拒绝


def _claim_dataset():
    return [
        _member("dyn_old", "dynamic", occurred=100, recorded=100, start=100, end=200, summary="旧状态"),
        _member("dyn_new", "dynamic", occurred=200, recorded=200, start=200, end=400, summary="新状态"),
        _member("dyn_conflict", "dynamic", occurred=250, recorded=250, start=250, end=300, summary="同时存在的另一近况"),
        _member("ev_good", "event", occurred=250, recorded=250, summary="今天参加了活动"),
        _member("ev_conflict", "event", occurred=250, recorded=250, summary="另有相反事件"),
        _member("ev_future", "event", occurred=300, recorded=800, summary="尚未被记录的未来事件"),
        _member("ev_ret", "event", occurred=250, recorded=250, summary="后来撤回的事件"),
        _member("ev_old", "event", occurred=100, recorded=100, summary="更早发生的事件"),
        _member("ev_wrong_id", "event", occurred=250, recorded=250, identity="id:two", summary="身份摘要不同"),
        _member("ev_other_group", "event", occurred=250, recorded=250, group=4, summary="别的群"),
        _member("ev_other_member", "event", occurred=250, recorded=250, member=2, summary="别的成员"),
    ]


def _trial(records, corrections=(), **overrides):
    args = dict(
        group_id=3, member_id=1, identity_digest="id:one", valid_at_ms=250, known_as_of_ms=500,
        claim_label="近期参加了活动", requested_claim_kind="event", evidence_ids=["ev_good"],
    )
    args.update(overrides)
    return L.trial_member_claim(records, corrections, **args)


def test_member_claim_trial_supports_time_bound_kind_identity_and_counterexamples():
    records = _claim_dataset()
    corrections = [_correction("c_ret", "ev_ret", mode="retract", recorded=400)]
    # 动态近况：只认动态记录，且有效期来自正例交集（有限区间）。
    dynamic = _trial(records, corrections, requested_claim_kind="time_bound_dynamic",
                     claim_label="短期内处于新状态", evidence_ids=["dyn_new"],
                     counterexample_ids=["ev_good", "ev_future", "ev_wrong_id", "ev_other_group",
                                         "ev_other_member", "ev_ret", "ev_old"])
    assert dynamic["allowed"] is True and dynamic["code"] == "ok"
    assert dynamic["supporting_ids"] == ["dyn_new"]
    assert dynamic["validity"] == {"mode": "time_bound", "valid_from_ms": 200, "valid_until_ms": 400}
    assert dynamic["persistent_allowed"] is False and dynamic["time_bound"] is True
    assert dynamic["identity_checked"] is True and dynamic["time_checked"] is True
    reasons = {row["id"]: row["reason"] for row in dynamic["counterexample_results"]}
    assert reasons == {
        "ev_good": "kind_mismatch", "ev_future": "not_yet_recorded", "ev_wrong_id": "identity_changed",
        "ev_other_group": "other_subject", "ev_other_member": "other_subject",
        "ev_ret": "retracted", "ev_old": "outside_validity",
    }
    assert all(row["excluded"] is True for row in dynamic["counterexample_results"])
    # 事件只能作为发生时刻的时间受限表达；一次事件不能变成动态状态。
    event = _trial(records, corrections, requested_claim_kind="event", evidence_ids=["ev_good"],
                   counterexample_ids=["dyn_new", "ev_future", "ev_wrong_id", "ev_other_group", "ev_ret", "ev_old"])
    assert event["allowed"] is True and event["code"] == "ok"
    assert event["validity"] == {"mode": "occurrence", "valid_from_ms": 250, "valid_until_ms": 251}
    assert {row["id"]: row["reason"] for row in event["counterexample_results"]}["dyn_new"] == "kind_mismatch"

    # 每类不满足身份/时间/类型/更正的证据都被明确拒绝，不能静默当正例。
    expectations = [
        ({"requested_claim_kind": "time_bound_dynamic", "evidence_ids": ["ev_good"]}, "kind_mismatch"),
        ({"requested_claim_kind": "event", "evidence_ids": ["dyn_new"]}, "kind_mismatch"),
        ({"requested_claim_kind": "time_bound_dynamic", "evidence_ids": ["ev_future"]}, "not_yet_recorded"),
        ({"requested_claim_kind": "event", "evidence_ids": ["ev_ret"]}, "retracted"),
        ({"requested_claim_kind": "event", "evidence_ids": ["ev_wrong_id"]}, "identity_changed"),
        ({"requested_claim_kind": "event", "evidence_ids": ["ev_other_group"]}, "other_subject"),
        ({"requested_claim_kind": "event", "evidence_ids": ["ev_other_member"]}, "other_subject"),
        ({"requested_claim_kind": "event", "evidence_ids": ["ev_old"]}, "outside_validity"),
        ({"requested_claim_kind": "event", "evidence_ids": ["ev_future"]}, "not_yet_recorded"),
        ({"requested_claim_kind": "time_bound_dynamic", "evidence_ids": ["dyn_old"]}, "outside_validity"),
        ({"requested_claim_kind": "time_bound_dynamic", "evidence_ids": ["dyn_new"], "valid_at_ms": 150}, "outside_validity"),
        ({"requested_claim_kind": "time_bound_dynamic", "evidence_ids": ["dyn_new"], "known_as_of_ms": 199}, "not_yet_recorded"),
        ({"requested_claim_kind": "event", "evidence_ids": ["ev_good"], "known_as_of_ms": 249}, "not_yet_recorded"),
    ]
    for overrides, reason in expectations:
        result = _trial(records, corrections, **overrides)
        assert result["allowed"] is False and result["code"] == "evidence_guard_rejected", (overrides, result)
        assert result["rejected_evidence"][0]["reason"] == reason, (overrides, result["rejected_evidence"])
        assert result["validity"] is None
    # 反例若在当前身份/时间下真实有效，必须阻止本次分类辅助。
    matched_event = _trial(records, corrections, requested_claim_kind="event", evidence_ids=["ev_good"],
                           counterexample_ids=["ev_ret", "ev_conflict"])
    assert matched_event["allowed"] is False and matched_event["code"] == "counterexample_matched"
    matched_dynamic = _trial(records, corrections, requested_claim_kind="time_bound_dynamic",
                             evidence_ids=["dyn_new"], counterexample_ids=["ev_good", "dyn_conflict"])
    assert matched_dynamic["allowed"] is False and matched_dynamic["code"] == "counterexample_matched"
    assert matched_dynamic["counterexample_results"][1] == {
        "id": "dyn_conflict", "excluded": False, "reason": None,
    }
    # 未知证据/反例不能被当成已核实。
    unknown = _trial(records, corrections, evidence_ids=["ghost"])
    assert unknown["allowed"] is False and unknown["code"] == "unknown_record"
    assert unknown["rejected_evidence"] == [{"id": "ghost", "reason": "unknown_record"}]
    ghost_counter = _trial(records, corrections, evidence_ids=["ev_good"], counterexample_ids=["ghost"])
    assert ghost_counter["allowed"] is False and ghost_counter["code"] == "unknown_record"
    assert ghost_counter["counterexample_results"] == [{"id": "ghost", "excluded": True, "reason": "unknown_record"}]


def test_member_claim_trial_permanent_fact_forbidden_and_argument_guards():
    records = _claim_dataset()
    for kind in ("permanent", "trait", "profile", "durable", "stable"):
        result = _trial(records, requested_claim_kind=kind, claim_label="此人是长期活跃分子")
        assert result["allowed"] is False and result["code"] == "permanent_fact_forbidden"
        assert result["persistent_allowed"] is False and result["time_bound"] is True
        assert result["validity"] is None
    _expect_error("invalid_claim_kind", lambda: _trial(records, requested_claim_kind="unbounded"))
    _expect_error("invalid_evidence", lambda: _trial(records, evidence_ids=[]))
    _expect_error("invalid_evidence", lambda: _trial(records, evidence_ids=["ev_good", "ev_good"]))
    _expect_error("invalid_counterexamples", lambda: _trial(records, counterexample_ids=["ev_good"]))
    _expect_error("invalid_counterexamples", lambda: _trial(records, counterexample_ids=["ev_old", "ev_old"]))
    _expect_error("invalid_text", lambda: _trial(records, claim_label=""))
    _expect_error("invalid_text", lambda: _trial(records, claim_label="x" * 241))
    # 修复后的无效输入不会修改记录。
    snapshot = copy.deepcopy(records)
    _trial(records)
    assert records == snapshot


def test_member_one_off_activity_not_permanent_and_correction_retracts_for_future_queries():
    base = 1_000_000
    hour = 3_600_000
    day = 86_400_000
    records = [
        _member("ev_today", "event", occurred=base, recorded=base, summary="今晚加班，可能晚回消息"),
        _member("dyn_short", "dynamic", occurred=base, recorded=base, start=base, end=base + hour,
                summary="接下来一小时内可能在线"),
    ]
    corrections = [_correction("c_withdraw", "ev_today", mode="retract", recorded=base + day)]
    args = dict(group_id=3, member_id=1, identity_digest="id:one", claim_label="今晚在加班",
                evidence_ids=["ev_today"])
    at_occurrence = L.trial_member_claim(records, corrections, valid_at_ms=base, known_as_of_ms=base + 10, requested_claim_kind="event", **args)
    assert at_occurrence["allowed"] is True and at_occurrence["validity"]["mode"] == "occurrence"
    next_day = L.trial_member_claim(records, corrections, valid_at_ms=base + day, known_as_of_ms=base + day - 1,
                                     requested_claim_kind="event", **args)
    assert next_day["allowed"] is False and next_day["rejected_evidence"][0]["reason"] == "outside_validity", "一次近况不能外推到次日"
    # 撤回发生前 (按当时所知) 仍可在发生时刻追溯到该次事件；撤回已知后同刻也不能再作正例。
    before_withdraw = L.trial_member_claim(records, corrections, valid_at_ms=base, known_as_of_ms=base + day - 1,
                                            requested_claim_kind="event", **args)
    assert before_withdraw["allowed"] is True
    after_withdraw = L.trial_member_claim(records, corrections, valid_at_ms=base, known_as_of_ms=base + day + 1,
                                           requested_claim_kind="event", **args)
    assert after_withdraw["allowed"] is False and after_withdraw["rejected_evidence"][0]["reason"] == "retracted"
    # 一次事件不能借永久标签或动态标签变成长期人物事实。
    for kind in ("permanent", "trait", "profile"):
        permanent = L.trial_member_claim(records, corrections, valid_at_ms=base, known_as_of_ms=base + 10,
                                         requested_claim_kind=kind, **args)
        assert permanent["allowed"] is False and permanent["code"] == "permanent_fact_forbidden"
    as_dynamic = L.trial_member_claim(records, corrections, valid_at_ms=base, known_as_of_ms=base + 10,
                                      requested_claim_kind="time_bound_dynamic", **args)
    assert as_dynamic["allowed"] is False and as_dynamic["rejected_evidence"][0]["reason"] == "kind_mismatch"
    # 只有显式有限有效期动态可作时效标签；过期时刻立即不再支持。
    short_args = dict(group_id=3, member_id=1, identity_digest="id:one", claim_label="接下来一小时内可能在线",
                      requested_claim_kind="time_bound_dynamic", evidence_ids=["dyn_short"])
    short_valid = L.trial_member_claim(records, corrections, valid_at_ms=base + 1000, known_as_of_ms=base + 2000, **short_args)
    assert short_valid["allowed"] is True and short_valid["validity"] == {
        "mode": "time_bound", "valid_from_ms": base, "valid_until_ms": base + hour,
    }
    expired = L.trial_member_claim(records, corrections, valid_at_ms=base + hour, known_as_of_ms=base + hour + 1, **short_args)
    assert expired["allowed"] is False and expired["rejected_evidence"][0]["reason"] == "outside_validity"
    timeline_next_day = L.query_member_timeline(records, corrections, group_id=3, member_id=1,
                                                identity_digest="id:one", valid_at_ms=base + day, known_as_of_ms=base + day + 1)
    assert timeline_next_day["effective"] == []
    assert "今晚加班" not in json.dumps(timeline_next_day, ensure_ascii=False)


def main():
    tests = [(name, fn) for name, fn in sorted(globals().items()) if name.startswith("test_") and callable(fn)]
    failed = 0
    for name, fn in tests:
        started = time.monotonic()
        try:
            fn()
            print(f"PASS {name} ({int((time.monotonic() - started) * 1000)}ms)")
        except Exception:
            failed += 1
            print("FAIL", name)
            traceback.print_exc()
    print(f"{len(tests) - failed} passed, {failed} failed")
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
