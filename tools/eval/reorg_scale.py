"""Offline Manual reorganization cost probe; use --sizes small medium large.

Synthetic stores and a scripted model only. Run in a dedicated process: the
SQLite factory and temporary directory are instrumented for each request.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Event
from time import perf_counter
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests/curator"), str(Path(__file__).parent)]
from test_govern_workbench_flow import fixture, four_steps, launch, scripted, SCOPE
from wxbot_studio.curator import manual, task_reorganization
from wxbot_studio.ontology import repo
from wxbot_studio.search import indexer
from wxbot_studio.storage import db

SIZES = {"small": (100, 10), "medium": (10_000, 250), "large": (90_000, 1_300)}


def elapsed(start):
    return round((perf_counter() - start) * 1000, 3)


def logical_size(conn):
    return conn.execute("PRAGMA page_size").fetchone()[0] * conn.execute("PRAGMA page_count").fetchone()[0]


def populate(world, index, messages, objects):
    """Keep filler outside the task date. Build real FTS entries on both paths."""
    start = perf_counter()
    with repo.transaction(world), repo.transaction(index):
        for i in range(messages):
            uid, ts = f"fixture-{i}", 1700000000000 + i
            content = f"模拟展馆 {i % 40} 号厅的排班表放在东门，登记序号 {i}。"
            world.execute(
                "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,content,ts_ms,created_at)"
                " VALUES(?,3,'synthetic','虚构值班员',?,?,'2023-11-14T22:13:20Z')", (uid, content, ts))
            indexer.upsert_message_doc(index, msg_uid=uid, group_scope_id=3, ts_ms=ts, content=content)
        for i in range(objects):
            repo.create_object(world, "entity", 3, {"canonical_name": f"展馆物料{i}",
                "entity_type": "equipment", "domain": "模拟展馆", "summary": f"清点第{i}批灯光器材。"})
        for row in indexer.list_objects(world):
            header, body = indexer.compose_object_text(row["object_type"], row)
            indexer.write_object_chunks(index, object_id=row["object_id"], scope_id=row["scope_id"],
                                        header=header, body=body, source_version=row["source_version"])
    return {"setup_ms": elapsed(start), "world_bytes": logical_size(world), "index_bytes": logical_size(index),
            "messages": world.execute("SELECT count(*) FROM messages").fetchone()[0],
            "objects": world.execute("SELECT count(*) FROM objects").fetchone()[0],
            "message_docs": index.execute("SELECT count(*) FROM message_docs").fetchone()[0],
            "chunks": index.execute("SELECT count(*) FROM chunks").fetchone()[0]}


def measure(root, world_path, operation, locked=None):
    """Measure only the outer world transaction. Ignore savepoints and copies."""
    stats = dict(world_backups=0, index_backups=0, serialized_worlds=0, logical_copy_bytes=0,
                 temp_peak_sample_bytes=0, write_lock_ms=0, acquire_ms=0)

    class Measured(sqlite3.Connection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.path = Path(self.execute("PRAGMA database_list").fetchone()[2])
            self.lock_start = None

        def execute(self, sql, *args, **kwargs):
            if sql == "BEGIN IMMEDIATE" and self.path == world_path:
                start = perf_counter()
                result = super().execute(sql, *args, **kwargs)
                self.lock_start = perf_counter()
                stats["acquire_ms"] += elapsed(start)
                if locked:
                    locked.set()
                return result
            result = super().execute(sql, *args, **kwargs)
            if sql in ("COMMIT", "ROLLBACK") and self.lock_start is not None:
                stats["write_lock_ms"] += elapsed(self.lock_start)
                self.lock_start = None
            return result

        def serialize(self, *args, **kwargs):
            result = super().serialize(*args, **kwargs)
            stats["serialized_worlds"] += 1
            stats["logical_copy_bytes"] += len(result)
            return result

        def backup(self, target, *args, **kwargs):
            super().backup(target, *args, **kwargs)
            stats["index_backups" if self.path.name == "index.db" else "world_backups"] += 1
            stats["logical_copy_bytes"] += logical_size(target)

        def close(self):
            try:
                if self.path.is_relative_to(root):
                    # Before SQLite removes WAL/SHM; include any enclosing snapshot.
                    size = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
                    stats["temp_peak_sample_bytes"] = max(stats["temp_peak_sample_bytes"], size)
            finally:
                super().close()

    factory = partial(sqlite3.connect, factory=Measured)
    with patch.object(tempfile, "tempdir", str(root)), patch.object(sqlite3, "connect", factory):
        start = perf_counter()
        result = operation()
        stats["elapsed_ms"] = elapsed(start)
    stats["temp_clean"] = not any(root.iterdir())
    if not stats["temp_clean"]:
        raise RuntimeError("Trial left files in the isolated temporary directory")
    return result, stats


def contention(path, ready, locked):
    """One independent WAL client reads then competes for a write slot."""
    with closing(db.connect(path, busy_timeout_ms=30_000)) as other:
        ready.set()
        if not locked.wait(30):
            raise TimeoutError("No world write transaction observed")
        start = perf_counter()
        drafts = other.execute("SELECT count(*) FROM reorg_changesets").fetchone()[0]
        read_ms = elapsed(start)
        start = perf_counter()
        other.execute("BEGIN IMMEDIATE")
        wait_ms = elapsed(start)
        other.execute("ROLLBACK")
        return dict(reader_ms=read_ms, visible_drafts=drafts, writer_wait_ms=wait_ms)


def run(size):
    with fixture(approved_template=False) as (cfg, world, keep, absorb, _), \
            closing(db.connect(cfg.path("paths.index_db"))) as index, \
            tempfile.TemporaryDirectory(prefix="scale-probe-") as folder:
        path = cfg.path("paths.world_db")
        data = populate(world, index, *SIZES[size])
        steps = four_steps(keep, absorb)[-3:]
        args = steps[1]["arguments"]
        args["questions"] = ["已核对"]
        args["operations"][0]["field_resolutions"][1] = {
            "field": "summary", "strategy": "append", "separator": "\n"}
        service = manual.Manual(cfg, llm=scripted(*steps), spawn=lambda fn: fn())
        probe = partial(measure, Path(folder), path)
        phases = {}
        job, phases["prepare"] = probe(lambda: launch(service))
        if job["status"] != "completed" or len(job["work_items"]) != 1:
            raise RuntimeError("Expected one synthetic reorganization work item")
        body = dict(SCOPE, id=job["id"], item_id=job["work_items"][0]["id"])
        for name in ("preview", "repeat_preview"):
            preview, phases[name] = probe(lambda: service.request("work_preview", body))
            trial = preview["preview"]["trial"]
            if trial["summary"]["scored"] != 1 or keep not in trial["cases"][0]["gained_targets"]:
                raise RuntimeError("The retained object must gain the original text after merging")
        body.update(confirmed=True, token=preview["token"])

        def save():
            return service.request("work_submit", body)

        def conflict():
            try:
                save()
            except task_reorganization.CandidateError as exc:
                if exc.code == "candidate_stale":
                    return
                raise
            raise RuntimeError("Accepted a stale index")

        # Invalidate the signed preview, then restore the original synthetic version.
        change = "UPDATE chunks SET source_version=? WHERE parent_type='object' AND parent_id=?"
        index.execute(change, (2, str(keep)))
        _, phases["stale_index"] = probe(conflict)
        index.execute(change, (1, str(keep)))
        ready, locked = Event(), Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            client = pool.submit(contention, path, ready, locked)
            if not ready.wait(10):
                raise TimeoutError("Contending client failed to initialize")
            try:
                receipt, phases["first_save"] = probe(save, locked)
            finally:
                locked.set()  # Do not leave the probe waiting if submission fails early.
            phases["first_save"].update(client.result())
        if phases["first_save"]["visible_drafts"] != 0 or phases["first_save"]["write_lock_ms"] <= 0:
            raise RuntimeError("Contention probe did not observe the first write transaction")
        retry, phases["retry"] = probe(save)
        if (retry != receipt or not receipt.get("draft_id") or
                world.execute("SELECT count(*) FROM reorg_changesets").fetchone()[0] != 1 or
                world.execute("SELECT count(*) FROM proposals").fetchone()[0] or
                repo.get_object(world, absorb)["status"] != "active"):
            raise RuntimeError("Draft handoff, retry or formal object invariant failed")
    if path.parent.exists() or Path(folder).exists():
        raise RuntimeError("Synthetic stores were not cleaned up")
    return dict(size=size, data=data, trial=trial["status"], phases=phases, stores_clean=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", nargs="+", choices=SIZES, default=["small"])
    args = parser.parse_args()
    print(json.dumps({"synthetic": True, "results": [run(size) for size in args.sizes]}, indent=2))


if __name__ == "__main__":
    main()
