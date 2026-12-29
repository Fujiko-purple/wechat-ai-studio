"""Disposable local review journal, separate from authoritative knowledge and formal proposals."""

from __future__ import annotations

import json
import time
from contextlib import closing, contextmanager

from ..ontology.draft_policy import digest
from ..ontology.repo import transaction
from ..storage import db, worklog
from ..storage.schema_world import utc_now_iso
from .manifest import Problem, VERSION

SCHEMA = worklog.SCHEMA
LEASE = 180
LIVE = ("queued", "running")


def dumps(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def binding(world, scope):
    # Same integer IDs can be reused after restoring a different database.
    row = world.execute(
        """SELECT a.account_id,a.subject_wxid,g.wx_group_id
                           FROM accounts a,groups g WHERE a.scope_id=? AND g.scope_id=?""",
        (scope.account_scope_id, scope.group_scope_id),
    ).fetchone()
    if row is None:
        raise Problem("无法确认任务所属账号或群", 403)
    return digest([scope.account_scope_id, scope.group_scope_id, *row])


def initial(spec):
    return dict(
        summary="",
        events=[],
        _resume=None,
        steps=[],
        findings=[],
        inventory_count=0,
        classes=[],
        drafts=[],
        work_items=[],
        work_receipts={},
        discarded=[],
        usage=dict(calls=0, tokens=0),
        processed=0,
        processed_parts=0,
        remaining=spec["eligible"],
        finished_batches=0,
        **({"acceptance_result": None} if spec.get("acceptance") else {}),
    )


class Stopped(Exception):
    """No more work may be committed to this job."""


class Journal:
    def __init__(self, world_path):
        self.path = worklog.location(world_path)

    @contextmanager
    def open(self, *, create=False, write=False):
        if not create and not self.path.is_file():
            if write:
                raise Problem("找不到这项任务", 404)
            yield None
            return
        with closing(db.connect(self.path, readonly=not (create or write))) as conn:
            if create:
                conn.executescript(SCHEMA)
            yield conn

    def since(self, bucket):
        with self.open() as conn:
            row = (
                conn
                and conn.execute(
                    "SELECT since FROM origins WHERE bucket=?", (bucket,)
                ).fetchone()
            )
        return row[0] if row else ""

    def receipts(self, bucket):
        with self.open() as conn:
            if conn is None:
                return set()
            return {
                tuple(row)
                for row in conn.execute(
                    "SELECT uid,stamp,part FROM receipts WHERE bucket=?", (bucket,)
                )
            }

    @staticmethod
    def _read(conn, bucket, job):
        if not isinstance(job, str) or not job or len(job) > 80:
            raise Problem("任务编号无效")
        row = (
            conn
            and conn.execute(
                "SELECT * FROM jobs WHERE bucket=? AND id=?", (bucket, job)
            ).fetchone()
        )
        if not row:
            raise Problem("当前账号和群中没有这项任务。", 404)
        state = row["status"]
        data = json.loads(row["result"])
        if state in LIVE and row["lease"] <= time.time():
            state = "partial" if data["finished_batches"] else "failed"
            data["summary"] = (
                "任务中断，未完成的批次没有计入进度。请重新核对范围后补跑。"
            )
        if state not in LIVE:
            for event in data.get("events", []):
                if event["status"] == "running":
                    if event["kind"] == "model" and not event.get("usage"):
                        data["usage"]["unknown_calls"] = (
                            data["usage"].get("unknown_calls", 0) + 1
                        )
                    event.update(
                        status="stopped", summary="任务已中止，未采纳本次结果。"
                    )
        return dict(
            json.loads(row["spec"]),
            **data,
            id=job,
            status=state,
            created_at=row["created_at"],
        )

    def get(self, bucket, job):
        with self.open() as conn:
            return self._read(conn, bucket, job)

    def event(self, bucket, job, seq):
        if type(seq) is not int or not 0 < seq < 2**63:
            raise Problem("执行记录序号无效")
        with self.open() as conn:
            if conn is not None:
                conn.execute("BEGIN")
            row = self._read(conn, bucket, job)
            events = row.get("events", [])
            if seq > len(events) or events[seq - 1]["seq"] != seq:
                raise Problem("没有这条执行记录。", 404)
            event = events[seq - 1]
            body = conn.execute(
                "SELECT body FROM activity_details WHERE job=? AND seq=?", (job, seq)
            ).fetchone()
            if not body:
                raise Problem("执行明细不可用。", 404)
            return dict(event=event, **json.loads(body[0]))

    def history(self, bucket):
        return self.history_page(bucket)["runs"]

    def history_page(self, bucket, *, query="", filter_by="all", before="", limit=50):
        """Search task metadata only. The cursor is an actual visible job, not a global row number."""
        allowed = {
            "all": "1",
            "recover": "recoverable=1",
            "active": "state IN ('queued','running')",
            "broken": "state IN ('failed','partial','cancelled') OR (state='completed' AND acceptance_state='unmet')",
            "suggestions": "drafts>0 OR classes>0 OR work_items>0",
            "day": "mode='member_day'",
            "new": "mode='incremental'",
            "knowledge": "mode='catalog'",
            "range": "mode='range'",
        }
        if (
            not isinstance(query, str)
            or len(query) > 120
            or not isinstance(filter_by, str)
            or filter_by not in allowed
            or not isinstance(before, str)
            or len(before) > 80
            or type(limit) is not int
            or not 1 <= limit <= 50
        ):
            raise Problem("请核对任务筛选条件与页数。")
        params = {
            "bucket": bucket,
            "now": int(time.time()),
            "version": VERSION,
            "q": query.strip(),
            "size": limit + 1,
        }
        bound = ""
        with self.open() as conn:
            if conn is None:
                if before:
                    raise Problem("找不到翻页位置，请重新查询。", 404)
                return dict(runs=[], next="")
            conn.execute("BEGIN")
            if before:
                row = conn.execute(
                    "SELECT rowid FROM jobs WHERE bucket=? AND id=?", (bucket, before)
                ).fetchone()
                if not row:
                    raise Problem("找不到翻页位置，请重新查询。", 404)
                params["end"] = row[0]
                bound = " AND rowid < :end"
            rows = conn.execute(
                """
               WITH scoped AS (
                 SELECT rowid AS sequence,id,created_at,
                   CASE WHEN status IN ('queued','running') AND lease<=:now
                     THEN CASE WHEN json_extract(result,'$.finished_batches')>0 THEN 'partial' ELSE 'failed' END
                     ELSE status END AS state,
                   json_extract(spec,'$.task') AS task,json_extract(spec,'$.model') AS model,
                   json_extract(spec,'$.mode') AS mode,json_extract(spec,'$.total') AS total,
                   json_extract(spec,'$.from_date') AS from_date, json_extract(spec,'$.to_date') AS to_date,
                   json_extract(spec,'$.object_title') AS object_title,
                   json_extract(result,'$.processed') AS processed,json_array_length(result,'$.drafts') AS drafts,
                   json_array_length(result,'$.classes') AS classes,
                   coalesce(json_array_length(result,'$.work_items'),0) AS work_items,
                   CASE WHEN json_type(spec,'$.acceptance')='object' THEN
                     coalesce(json_extract(result,'$.acceptance_result.status'),'pending') END AS acceptance_state,
                   json_extract(spec,'$.parent') AS parent,
                   json_extract(spec,'$.version')=:version AND json_type(result,'$._resume')='object'
                       AND json_extract(result,'$.continued_by') IS NULL AS checkpoint
                 FROM jobs WHERE bucket=:bucket """
                + bound
                + """
               ), matched AS (
                 SELECT *, coalesce(state IN ('failed','partial','cancelled') AND checkpoint,0) AS recoverable
                 FROM scoped WHERE :q='' OR instr(lower(coalesce(task,'')),lower(:q)) OR
                    instr(lower(coalesce(object_title,'')),lower(:q)) OR instr(coalesce(from_date,''),:q)
                    OR instr(coalesce(to_date,''),:q) OR id=:q
               )
               SELECT id,created_at,state AS status,task,model,mode,total,from_date,to_date,
                   object_title,processed,drafts,classes,work_items,parent,recoverable,acceptance_state
               FROM matched WHERE ("""
                + allowed[filter_by]
                + """) ORDER BY sequence DESC LIMIT :size""",
                params,
            ).fetchall()
            items = [dict(row) for row in rows[:limit]]
            for item in items:
                if item["acceptance_state"] is None:
                    del item["acceptance_state"]
                elif item["status"] != "completed":
                    item["acceptance_state"] = "pending" if item["status"] in LIVE else "incomplete"
            return dict(runs=items, next=items[-1]["id"] if len(rows) > limit else "")

    def _checkpoint(self, conn, bucket, spec):
        parent = self._read(conn, bucket, spec["parent"])
        saved = parent.get("_resume")
        if (
            not saved
            or parent["status"] in LIVE
            or parent.get("continued_by")
            or digest(saved) != spec.get("point_digest")
        ):
            raise Problem("断点已被继续使用或发生变化，请打开最新任务。", 409)

    def _validate_start(self, conn, bucket, spec, references):
        if spec.get("recover"):
            self._checkpoint(conn, bucket, spec)
        if spec.get("mode") not in ("range", "incremental") or spec["model"] == "local":
            return
        if spec["mode"] == "range":
            if not spec["series"]:
                return
            bucket += "/" + spec["series"]
        else:
            origin = conn.execute(
                "SELECT since FROM origins WHERE bucket=?", (bucket,)
            ).fetchone()
            if origin and origin[0] != spec["from_date"]:
                raise Problem("增量起点已变化，请重新预览。", 409)
        for ref in references:
            if conn.execute(
                "SELECT 1 FROM receipts WHERE bucket=? AND uid=? AND stamp=? AND part=?",
                (bucket, *ref),
            ).fetchone():
                raise Problem("已有任务完成了部分消息，请重新预览剩余范围。", 409)

    def create(self, bucket, job, spec, *, references=(), on_create=None):
        with self.open(create=True) as conn, transaction(conn):
            if conn.execute(
                "SELECT 1 FROM jobs WHERE id=? AND bucket=?", (job, bucket)
            ).fetchone():
                return False
            old = conn.execute(
                "SELECT id FROM jobs WHERE bucket=? AND status IN ('queued','running')",
                (bucket,),
            ).fetchone()
            if old:
                prev = self._read(conn, bucket, old[0])
                if prev["status"] in LIVE:
                    raise Problem("该群已有任务运行中，请等待完成或先停止。", 409)
                conn.execute(
                    "UPDATE jobs SET status=?,result=json_set(result,'$.summary',?) WHERE id=?",
                    (prev["status"], prev["summary"], prev["id"]),
                )
            self._validate_start(conn, bucket, spec, references)
            if on_create:
                on_create(conn)  # Same transaction as the job. No I/O or model call allowed here.
            conn.execute(
                "INSERT INTO jobs VALUES(?,?,'queued',?,?,?,?)",
                (
                    job,
                    bucket,
                    int(time.time()) + LEASE,
                    utc_now_iso(),
                    dumps(spec),
                    dumps(initial(spec)),
                ),
            )
            return True

    def cancel(self, bucket, job):
        with self.open(write=True) as conn, transaction(conn):
            row = self._read(conn, bucket, job)
            if row["status"] in LIVE:
                conn.execute(
                    """UPDATE jobs SET status=?,lease=0,
                             result=json_set(result,'$.summary',?) WHERE id=?""",
                    (
                        "partial" if row["finished_batches"] else "cancelled",
                        "已停止。已完成的批次保留，当前批次未写入。",
                        job,
                    ),
                )

    def save(
        self,
        bucket,
        job,
        data,
        *,
        status="running",
        completed=(),
        activity=None,
        claim=False,
    ):
        """Commit only complete batches, while still holding the live lease."""
        with self.open(write=True) as conn, transaction(conn):
            updated = conn.execute(
                """UPDATE jobs SET status=?,lease=?,result=?
                WHERE bucket=? AND id=? AND status IN ('queued','running') AND lease>?""",
                (
                    status,
                    int(time.time()) + LEASE,
                    dumps(data),
                    bucket,
                    job,
                    time.time(),
                ),
            )
            if updated.rowcount != 1:
                raise Stopped()
            if activity:
                seq, body = activity
                conn.execute(
                    "INSERT INTO activity_details(job,seq,body) VALUES(?,?,?) "
                    "ON CONFLICT(job,seq) DO UPDATE SET body=excluded.body",
                    (job, seq, dumps(body)),
                )
            if claim:
                # A successful replay transfers its only usable checkpoint atomically.
                # If cancelled before this write, the old task remains recoverable.
                spec = json.loads(
                    conn.execute("SELECT spec FROM jobs WHERE id=?", (job,)).fetchone()[
                        0
                    ]
                )
                if not spec.get("recover") or digest(data.get("_resume")) != spec.get(
                    "point_digest"
                ):
                    raise Problem("断点与任务不一致，请重新核对。", 409)
                self._checkpoint(conn, bucket, spec)
                conn.execute(
                    "UPDATE jobs SET result=json_set(result,'$._resume',NULL,'$.continued_by',?) "
                    "WHERE id=? AND bucket=?",
                    (job, spec["parent"], bucket),
                )
            if completed:
                spec = json.loads(
                    conn.execute("SELECT spec FROM jobs WHERE id=?", (job,)).fetchone()[
                        0
                    ]
                )
                if spec["model"] == "local":
                    raise Problem("本地盘点不推进治理进度")
                if spec["mode"] == "range":
                    # A manual continuation shares only this date-range series, never the group cursor.
                    bucket = bucket + "/" + (spec["series"] or job)
                else:
                    if spec["object"]:
                        raise Problem("专项核对不能推进全群增量进度")
                    conn.execute(
                        "INSERT OR IGNORE INTO origins VALUES(?,?)",
                        (bucket, spec["from_date"]),
                    )
                    if (
                        conn.execute(
                            "SELECT since FROM origins WHERE bucket=?", (bucket,)
                        ).fetchone()[0]
                        != spec["from_date"]
                    ):
                        raise Problem("增量起点已改变，请重新预览。", 409)
                conn.executemany(
                    "INSERT INTO receipts VALUES(?,?,?,?,?)",
                    [(bucket, *part.reference(), job) for part in completed],
                )

    def link(self, bucket, job, index, proposal):
        with self.open(write=True) as conn, transaction(conn):
            row = self._read(conn, bucket, job)
            drafts = row["drafts"]
            drafts[index]["proposal_id"] = proposal
            conn.execute(
                "UPDATE jobs SET result=json_set(result,'$.drafts',json(?)) WHERE id=? AND bucket=?",
                (dumps(drafts), job, bucket),
            )

    def link_work(self, bucket, job, item_id, result):
        """Cache a formal receipt; the authoritative receipt remains in the world transaction."""
        with self.open(write=True) as conn, transaction(conn):
            row = self._read(conn, bucket, job)
            if not any(item.get("id") == item_id for item in row.get("work_items", [])):
                raise Problem("工作稿不属于当前任务。", 404)
            receipts = row.get("work_receipts", {})
            if item_id in receipts and receipts[item_id] != result:
                raise Problem("工作稿回执已变化，请刷新核对。", 409)
            receipts[item_id] = result
            conn.execute(
                "UPDATE jobs SET result=json_set(result,'$.work_receipts',json(?)) WHERE id=? AND bucket=?",
                (dumps(receipts), job, bucket),
            )
