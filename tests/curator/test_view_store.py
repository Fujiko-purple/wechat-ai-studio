"""视图偏好仅使用临时工作库，不创建正式对象或群聊数据。"""

import sys
import tempfile
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from wxbot_studio.curator import view_store as store
from wxbot_studio.curator.manifest import Problem
from wxbot_studio.curator.workspace import Journal

A, B = "account-1/group-A", "account-2/group-A"


@contextmanager
def fixture():
    with tempfile.TemporaryDirectory() as folder:
        world = Path(folder) / "world.db"
        world.write_bytes(b"fixture only")
        yield Journal(world)
        assert world.read_bytes() == b"fixture only"


def definition(name="读书会"):
    return dict(
        name=name,
        description="需要持续关注的作品",
        fields=["author", "items", "size"],
        group_by="none",
        sort="items",
        layout="cards",
        match=dict(kinds=["work"], any=["读书会"], all=[], none=["旧稿"], include=[4], exclude=[9]),
    )


def denied(call, status):
    try:
        call()
    except Problem as exc:
        assert exc.status == status, str(exc)
    else:
        raise AssertionError("没有拒绝非法操作")


def test_default_views_are_lazy_and_isolated():
    with fixture() as log:
        assert not log.path.exists()
        assert [s["key"] for s in store.catalog(log, A)] == ["all", "works"]
        all_items = store.read(log, A, "all")
        assert all_items["definition"]["fields"] == ["summary", "category", "scope", "updated"]
        assert not any(all_items["definition"]["match"].values())
        assert all_items["definition"]["layout"] == "list"
        assert all_items["version"] == all_items["latest"] == 1
        work = store.read(log, A, "works", 1)
        assert work["definition"]["name"] == "长篇与作品"
        assert work["definition"]["match"]["kinds"] == ["work"]
        work["definition"]["match"]["kinds"].clear()
        assert store.read(log, A, "works")["definition"]["match"]["kinds"] == ["work"]
        denied(lambda: store.read(log, A, "works", 2), 404)
        denied(lambda: store.read(log, A, "other"), 404)
        assert not log.path.exists()


def test_existing_journal_needs_no_migration_on_read():
    with fixture() as log:
        with log.open(create=True) as conn:
            conn.execute("INSERT INTO origins VALUES(?,?)", (A, "2026-01-01"))
        assert store.read(log, A, "works")["version"] == 1
        assert len(store.catalog(log, A)) == 2
        with log.open() as conn:
            assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='view_versions'").fetchone()
        store.save(log, A, "", 0, definition())
        assert log.since(A) == "2026-01-01" and log.history(A) == [] and not log.receipts(A)


def test_edit_archive_restore_and_old_revision_unchanged():
    with fixture() as log:
        first = store.read(log, A, "works")
        result = store.archive(log, A, "works", 1)
        assert result == {"key": "works", "version": 2}
        assert store.catalog(log, A)[1]["archived"]
        assert not store.read(log, B, "works")["archived"]
        denied(lambda: store.archive(log, A, "works", 2), 409)
        denied(lambda: store.save(log, A, "works", 1, definition()), 409)
        assert store.save(log, A, "works", 2, definition())["version"] == 3
        old = store.read(log, A, "works", 1)
        assert old["latest"] == 3 and old["definition"] == first["definition"]
        assert store.read(log, A, "works", 2)["archived"]
        assert store.save(log, A, "works", old["latest"], old["definition"])["version"] == 4
        current = store.read(log, A, "works")
        assert not current["archived"] and current["definition"] == old["definition"]
        assert [r["version"] for r in current["revisions"]] == [4, 3, 2, 1]
        assert [r["archived"] for r in current["revisions"]] == [False, False, True, False]
        assert store.read(log, A, "works", 3)["definition"] == definition()
        assert store.read(log, B, "works")["latest"] == 1


def test_multiple_views_and_cross_bucket_denials():
    with fixture() as log:
        one = store.save(log, A, "", 0, definition("甲"))
        two = store.save(log, A, "", 0, definition("乙"))
        oid = one["key"]
        assert one["version"] == 1 and oid != two["key"]
        assert store.save(log, A, oid, 1, definition("新甲"))["version"] == 2
        assert [v["name"] for v in store.catalog(log, A)] == ["全部可见知识", "长篇与作品", "新甲", "乙"]
        assert store.read(log, A, oid, 1)["definition"]["name"] == "甲"
        assert len(store.catalog(log, B)) == 2
        denied(lambda: store.read(log, B, oid, 1), 404)
        denied(lambda: store.save(log, B, oid, 2, definition()), 404)
        denied(lambda: store.archive(log, B, oid, 2), 404)
        assert store.save(log, B, "", 0, definition("新甲"))["key"] != oid
        assert not store.read(log, A, oid)["archived"]


def test_name_conflicts_and_definition_boundaries():
    with fixture() as log:
        denied(lambda: store.save(log, A, "", 0, definition("全部可见知识")), 409)
        key = store.save(log, A, "", 0, definition("ＡI  阅读"))["key"]
        denied(lambda: store.save(log, A, "", 0, definition("  ai 阅读 ")), 409)
        store.archive(log, A, key, 1)
        denied(lambda: store.save(log, A, "works", 1, definition("AI 阅读")), 409)
        denied(lambda: store.read(log, A, "", 1), 400)
        denied(lambda: store.save(log, A, "", False, definition()), 400)
        denied(lambda: store.save(log, A, "works", True, definition()), 400)
        denied(lambda: store.archive(log, A, key, "2"), 400)
        denied(lambda: store.read(log, "", key), 403)
        for bad in (
            {"name": " "},
            {"html": "<b>"},
            {"rows": [{"text": "不要存我"}]},
            {"match": {"sql": "select 1"}},
            {"fields": [{"sql": "raw"}]},
        ):
            denied(lambda: store.save(log, A, "", 0, {**definition(), **bad}), 400)
        assert len(store.catalog(log, A)) == 3


def test_parallel_first_creation_rechecks_normalized_names():
    with fixture() as log:
        barrier = Barrier(2)

        def create(name):
            barrier.wait(timeout=5)
            try:
                return store.save(log, A, "", 0, definition(name))["version"]
            except Problem as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(create, ["ＡI 作品", "ai 作品"])) == [1, 409]
        assert len(store.catalog(log, A)) == 3


def test_stale_parallel_edits_cannot_overwrite():
    with fixture() as log:
        key = store.save(log, A, "", 0, definition("初始"))["key"]
        barrier = Barrier(2)

        def edit(name):
            barrier.wait(timeout=5)
            try:
                return store.save(log, A, key, 1, definition(name))["version"]
            except Problem as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(edit, ["甲", "乙"])) == [2, 409]
        latest = store.read(log, A, key)
        assert latest["definition"]["name"] in ("甲", "乙")
        assert len(latest["revisions"]) == 2
        assert store.read(log, A, key, 1)["definition"]["name"] == "初始"


def main():
    tests = [fn for name, fn in sorted(globals().items()) if name.startswith("test_") and callable(fn)]
    failed = 0
    for fn in tests:
        try:
            fn()
            print("PASS " + fn.__name__)
        except Exception:
            failed += 1
            print("FAIL " + fn.__name__)
            traceback.print_exc()
    print(f"{len(tests) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
