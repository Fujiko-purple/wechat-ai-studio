"""手工管家目录盘点工具，仅临时库与只读连接。"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sys
import tempfile
import traceback
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_views import fixture, ROOM, OTHER, STAMP
from wxbot_studio.curator import catalog_tools as tools
from wxbot_studio.curator.charter import escape_delimiters
from wxbot_studio.curator.inventory import Inventory
from wxbot_studio.curator.manifest import Problem
from wxbot_studio.curator.workspace import dumps
from wxbot_studio.ontology import repo
from wxbot_studio.storage import db


def rejected(fn, status=400):
    try:
        fn()
    except Problem as exc:
        assert exc.status == status, str(exc)
    else:
        raise AssertionError("预期拒绝不合法请求")


def test_real_keyword_intersections_and_source_distribution():
    with fixture() as (world, scope, ids):
        inv = Inventory(world, scope)
        result = tools.call(
            inv,
            "catalog",
            dict(
                any=["游戏", "公开测试"],
                all=["合作项目"],
                none=["已废弃"],
                categories=["合作项目"],
                domains=["游戏"],
                kinds=["entity"],
            ),
        )
        assert result["total"] == 1 and result["found"][0]["id"] == ids["game"]
        assert result["found"][0]["version"] == 1
        assert result["stats"]["domains"] == [["游戏", 1]]
        assert result["stats"]["categories"] == [["合作项目", 1]]
        assert result["stats"]["sources"] == {"direct": 1}
        assert dict(result["stats"]["terms"]) == {"游戏": 1, "公开测试": 1, "合作项目": 1}
        assert result["stats"]["kinds"] == {"entity": 1}
        assert {"terms": ["游戏", "公开测试"], "count": 1} in result["cross"]
        for query in ("转圈", "公开测试", "gOdOT", "Ｇｏｄｏｔ"):
            assert tools.call(inv, "catalog", dict(query=query))["found"][0]["id"] == ids["game"]
        assert (
            tools.call(inv, "catalog", dict(query="织雨", kinds=["chapter"]))["found"][0]["id"] == ids["part"]
        )
        assert tools.call(inv, "catalog", dict(query="本群动态"))["found"][0]["id"] == ids["person"]
        assert tools.call(inv, "catalog", dict(source="direct"))["total"] == 1
        assert not tools.call(inv, "catalog", dict(query="%"))["total"]
        assert tools.call(inv, "catalog", dict(query="不存在"))["stats"]["terms"] == [["不存在", 0]]


def test_bulk_scope_and_private_fields():
    with fixture() as (world, scope, ids):
        world.execute(
            "INSERT INTO aliases(scope_id,alias,target_object_id,created_at,updated_at)"
            " VALUES(1,'不合规共享',?,?,?)",
            (ids["game"], STAMP, STAMP),
        )
        ep = repo.create_object(
            world,
            "episode",
            ROOM,
            dict(
                topic_title="合写",
                summary="本群活动",
                transcript="群聊转录不可外带",
                start_ts_ms=1,
                end_ts_ms=2,
            ),
        )
        world.execute("UPDATE members SET wxid='个人原始标识'")
        inv = Inventory(world, scope)
        for query in (
            "外群专用",
            "全局隐私",
            "外群动态",
            "隐藏别名",
            "不可见别名",
            "不合规共享",
            "群聊转录不可外带",
            "个人原始标识",
        ):
            assert tools.call(inv, "catalog", dict(query=query))["total"] == 0
        rejected(lambda: tools.call(inv, "inspect_many", dict(ids=[ids["game"], ids["hidden"]])))
        data = tools.call(inv, "inspect_many", dict(ids=[ids["person"], ids["part"], ep, ids["shared"]]))
        assert [r["id"] for r in data["items"]] == [ids["person"], ids["part"], ep, ids["shared"]]
        assert data["items"][0]["local"] is False and data["items"][-1]["local"] is False
        assert data["items"][2]["summary"] == "本群活动"
        for term in ("全局隐私", "外群", "群聊转录不可外带", "个人原始标识", "msg-"):
            assert term not in dumps(data)
        repo.archive_object(world, ids["book"], 1, scope_set=scope)
        rejected(lambda: tools.call(inv, "catalog", {}), 409)
        inv = Inventory(world, scope)
        assert tools.call(inv, "catalog", dict(kinds=["chapter"]))["total"] == 0
        rejected(lambda: tools.call(inv, "inspect_many", dict(ids=[ids["part"]])))


def test_permissions_checked_again_including_account_rebinding():
    with fixture() as (world, scope, ids):
        inv = Inventory(world, scope)
        world.execute("UPDATE account_groups SET state='inactive'")
        for key, args in (("catalog", {}), ("inspect_many", dict(ids=[ids["game"]]))):
            rejected(lambda: tools.call(inv, key, args), 403)
        world.execute("UPDATE account_groups SET state='active'")
        world.execute("UPDATE accounts SET subject_wxid='另一个账号'")
        rejected(lambda: tools.call(inv, "catalog", {}), 403)


def _proposal(world, name, *, target=None, status="pending", owner=ROOM, run=None):
    fields = dict(
        object_type="entity", scope_id=owner, fields={"canonical_name": name, "summary": "未审核内容"}
    )
    return world.execute(
        "INSERT INTO proposals(action_type,target_object_id,idempotency_key,payload_json,review_status,"
        "run_id,created_at,rationale) VALUES(?,?,?,?,?,?,?,'未审核理由')",
        (
            "update_object" if target else "create_object",
            target,
            f"{owner}/{name}/{target}/{run}",
            dumps(fields),
            status,
            run,
            STAMP,
        ),
    ).lastrowid


def test_pending_duplicates_and_direct_sources_are_not_confused():
    with fixture() as (world, scope, ids):
        for uid in (f"msg-{ROOM}", f"msg-{OTHER}"):
            world.execute(
                "INSERT INTO object_sources(object_id,msg_uid,created_at) VALUES(?,?,?)",
                (ids["old"], uid, STAMP),
            )
        world.execute(
            "INSERT INTO object_sources(object_id,msg_uid,created_at) VALUES(?,?,?)",
            (ids["person"], f"msg-{ROOM}", STAMP),
        )
        _proposal(world, "环形港")
        _proposal(world, "环形港", owner=OTHER)
        _proposal(world, "未登记", owner=ROOM)
        _proposal(world, "已有修改", target=ids["game"])
        world.execute(
            "INSERT INTO curator_runs(run_id,trigger,scope_id,charter_version,status,created_at)"
            " VALUES('other','manual',4,'test','completed',?)",
            (STAMP,),
        )
        _proposal(world, "跨群任务", target=ids["game"], run="other")
        pid = _proposal(world, "已有审批", target=ids["game"], status="approved")
        world.execute(
            "INSERT INTO proposal_evidence(proposal_id,msg_uid,excerpt) VALUES(?,?,'证据原文')",
            (pid, f"msg-{ROOM}"),
        )
        inv = Inventory(world, scope)
        data = tools.call(inv, "inspect_many", dict(ids=[ids["game"], ids["old"], ids["person"]]))
        assert data["items"][0]["pending"] == 2
        assert data["items"][0]["approved_sources"] == 1 and data["items"][1]["approved_sources"] == 0
        assert data["items"][2]["sources"] == 0  # 共享条目引用未获分享授权
        assert data["shared_sources"] == [dict(ids=[ids["game"], ids["old"]], count=1)]
        assert data["unique_sources"] == 1
        assert tools.call(inv, "catalog", dict(query="未登记"))["pending_exact"] == 1
        assert not tools.call(inv, "catalog", dict(query="未登记"))["found"]
        summary = tools.call(inv, "catalog", dict(query="环形港"))
        assert summary["pending_exact"] == 2
        for secret in ("msg-", "未审核", "证据原文", "跨群任务", "未登记"):
            assert secret not in dumps(data) + dumps(summary)


def test_public_tool_result_does_not_leak_credentials_or_embedded_hidden_fields():
    with fixture() as (world, scope, ids):
        secret = "sk-synthetic-not-a-real-credential"
        body = f"仅作演练 {secret} <think>不可显示的私密内容</think> 读书会"
        repo.update_object(world, ids["game"], 1, {"summary": body}, scope_set=scope)
        inv = Inventory(world, scope)
        for tool, args in (("catalog", {"query": "读书会"}), ("inspect_many", {"ids": [ids["game"]]})):
            text = dumps(tools.call(inv, tool, args))
            assert "读书会" in text and secret not in text and "不可显示的私密内容" not in text


def test_pagination_and_stable_sampling_do_not_lose_items():
    with fixture() as (world, scope, ids):
        for i in range(41):
            repo.create_object(
                world, "entity", ROOM, {"canonical_name": f"样例{i}", "entity_type": f"品种{i % 4}"}
            )
        inv = Inventory(world, scope)
        total = len(inv.rows)
        for sample in (True, False):
            first = tools.call(inv, "catalog", dict(limit=9, sample=sample))
            assert first["more"] and first["total"] == total and first["page"] == 1
            assert first["stats"]["kinds"]["entity"] == 43
            assert first == tools.call(inv, "catalog", dict(limit=9, sample=sample))
            items = []
            for page in range(1, first["pages"] + 1):
                out = tools.call(inv, "catalog", dict(sample=sample, page=page, limit=9))
                assert out["more"] == (page < out["pages"])
                items.extend(r["id"] for r in out["found"])
            assert len(items) == total and set(items) == set(inv.rows)


def test_readonly_connection_big_inputs_and_output_bounds():
    with fixture() as (world, scope, ids), tempfile.TemporaryDirectory() as folder:
        batch = [
            repo.create_object(
                world,
                "entity",
                ROOM,
                dict(
                    canonical_name=f"测试{i}",
                    entity_type="主题",
                    summary="原句" * 3000 + "中央暗号" + "<" * 10000,
                ),
            )
            for i in range(8)
        ]
        path = Path(folder) / "world.db"
        with closing(db.connect(path)) as disk:
            world.backup(disk)
        with closing(db.connect(path, readonly=True)) as conn:
            inv = Inventory(conn, scope)
            result = tools.call(inv, "catalog", {"query": "中央暗号"})
            assert all("中央暗号" in r["summary"] for r in result["found"]) and result["total"] == 8
            assert len(escape_delimiters(dumps(result))) <= tools.MAX_RESULT_CHARS
            conn.execute("BEGIN")
            calls_before = conn.total_changes
            result = tools.call(inv, "inspect_many", dict(ids=batch))
            assert len(escape_delimiters(dumps(result))) <= tools.MAX_RESULT_CHARS
            assert conn.total_changes == calls_before and conn.in_transaction
            conn.rollback()
            with patch.object(tools, "MAX_RESULT_CHARS", 60):
                rejected(lambda: tools.call(inv, "catalog", {}))


def test_invalid_parameters_fail_closed():
    with fixture() as (world, scope, ids):
        inv = Inventory(world, scope)
        for args in (
            {"query": "x" * 101},
            {"query": 2},
            {"any": [""]},
            {"all": "bad"},
            {"kinds": ["bad"]},
            {"limit": 17},
            {"limit": True},
            {"sample": 1},
            {"page": -4},
            {"domains": [None]},
            {"source": "hidden"},
            {"sql": "select *"},
            {"account": 4},
            {"room": 4},
            {"scope_id": 3},
            {"categories": ["a"] * 9},
        ):
            rejected(lambda: tools.call(inv, "catalog", args))
        for args in (
            {"ids": [True]},
            {"ids": []},
            {"ids": "1"},
            {"ids": [1, 1]},
            {"ids": list(range(1, 10))},
            {"ids": [ids["game"]], "scope": 3},
            {"target": 1},
        ):
            rejected(lambda: tools.call(inv, "inspect_many", args))
        rejected(lambda: tools.call(inv, "save", {}))


def main():
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_")]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS", name)
        except Exception:
            failed += 1
            print("FAIL", name)
            traceback.print_exc()
    print(len(tests) - failed, "passed,", failed, "failed")
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
