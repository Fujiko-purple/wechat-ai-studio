"""Reversible knowledge withdrawal. Only disposable authority and FTS copies are used."""

from contextlib import closing
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "src"),
    str(ROOT / "tests" / "curator"),
    str(ROOT / "tools" / "eval"),
]
from governance import sample, seed_projects, MODEL
from test_manual import SCOPE, service, launch, refused, DONE
from wxbot_studio.curator import manifest, trials
from wxbot_studio.curator.inventory import Inventory
from wxbot_studio.ontology import (
    archival,
    approval,
    approved,
    draft_policy,
    repo,
    proposals,
)
from wxbot_studio.search import indexer, approved_sync
from wxbot_studio.storage import db


def request(*ids, model="local"):
    return dict(
        SCOPE,
        model=model,
        mode="catalog",
        archive_ids=list(ids),
        task="旧版核对完成，准备撤下重复条目。",
    )


def submit(m, job, index=0):
    return m.request("submit", dict(SCOPE, id=job["id"], index=index))["proposal_id"]


def restore(w, pid, oid, version=2):
    return archival.restore(
        w,
        pid,
        oid,
        version,
        actor_type="owner",
        actor_id="owner",
        allowed_scope_ids=[3],
    )


def snapshot(w, oid):
    return tuple(
        w.execute("SELECT version,status FROM objects WHERE id=?", (oid,)).fetchone()
    )


def indexed(index, oid):
    return list(
        index.execute(
            "SELECT source_version FROM chunks WHERE parent_type='object' AND parent_id=?",
            (str(oid),),
        )
    )


def seed(w, idx=None):
    ids = seed_projects(w)
    oid = ids[0]
    w.execute(
        "INSERT INTO aliases(alias,scope_id,target_object_id,created_at,updated_at) VALUES('别名试验',3,?,'a','a')",
        (oid,),
    )
    w.execute(
        "INSERT INTO links(src_object_id,relation,dst_object_id,created_at) VALUES(?,'related_to',?,'a')",
        (oid, ids[1]),
    )
    w.execute(
        "INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(?,'m1','evidence','a')",
        (oid,),
    )
    if idx:
        for item in indexer.list_objects(w):
            h, b = indexer.compose_object_text(item["object_type"], item)
            indexer.write_object_chunks(
                idx,
                object_id=item["object_id"],
                scope_id=item["scope_id"],
                source_version=item["source_version"],
                header=h,
                body=b,
            )
    return ids


class ArchiveTests(unittest.TestCase):
    def test_canonical_state_and_fts_round_trip_with_unchanged_relations(self):
        with (
            sample() as (cfg, w),
            closing(db.connect(cfg.path("paths.index_db"))) as idx,
        ):
            ids = seed(w, idx)
            target = ids[0]
            refs = {
                k: [tuple(r) for r in w.execute("select * from " + k)]
                for k in ("messages", "aliases", "links", "object_sources")
            }
            m = service(cfg)
            before = w.execute("pragma data_version").fetchone()[0]
            args = request(*ids[:2])
            pre = m.request("preview", args)
            self.assertEqual(
                pre["archive"][0]["impact"], dict(aliases=1, links=1, sources=1)
            )
            self.assertGreater(pre["archive"][0]["view_count"], 0)
            refused(lambda: m.request("start", dict(args, token=pre["token"])), 403)
            first = launch(m, args)
            self.assertEqual(first["status"], "completed", first["summary"])
            self.assertEqual(len(first["drafts"]), 2)
            self.assertFalse(first["usage"]["calls"])
            self.assertEqual(w.execute("pragma data_version").fetchone()[0], before)
            self.assertNotIn("archive_stamp", str(first))
            pid = submit(m, first)
            self.assertEqual(pid, submit(m, first))
            self.assertEqual(snapshot(w, target), (1, "active"))
            self.assertEqual(
                w.execute("select count(*) from proposals").fetchone()[0], 1
            )
            self.assertFalse(w.execute("select 1 from proposal_evidence").fetchone())
            self.assertFalse(approval.approve(w, pid, allowed_scope_ids=[4]).ok)
            self.assertFalse(approval.approve(w, pid, actor_type="curator_system").ok)
            self.assertTrue(approval.approve(w, pid, allowed_scope_ids=[3]).ok)
            self.assertEqual(snapshot(w, target), (2, "archived"))
            self.assertEqual(snapshot(w, ids[1]), (1, "active"))
            self.assertNotIn(target, Inventory(w, manifest.authorize(w, 2, 3)).rows)
            self.assertEqual(
                m.request("archive_targets", dict(SCOPE, query="别名试验"))["total"], 0
            )
            self.assertEqual(approved.resolve(w, pid).obj["status"], "archived")
            self.assertGreater(approved_sync.sync_approved(w, idx, pid).deleted, 0)
            self.assertFalse(indexed(idx, target))
            self.assertTrue(indexed(idx, ids[1]))
            self.assertEqual(approved_sync.sync_approved(w, idx, pid).deleted, 0)
            self.assertEqual(restore(w, pid, target), 3)
            self.assertEqual(snapshot(w, target), (3, "active"))
            self.assertEqual(approved.resolve(w, pid).obj["status"], "active")
            self.assertGreater(approved_sync.sync_approved(w, idx, pid).chunks, 0)
            self.assertEqual(indexed(idx, target)[0][0], 3)
            self.assertEqual(
                m.request("archive_targets", dict(SCOPE, query="别名试验"))["items"][0][
                    "id"
                ],
                target,
            )
            self.assertEqual(proposals.get(w, pid)["review_status"], "reverted")
            self.assertEqual(submit(m, first), pid)
            with self.assertRaises(draft_policy.DraftError):
                restore(w, pid, target)
            audits = w.execute(
                "select * from audit_logs where proposal_id=? order by id", (pid,)
            ).fetchall()
            self.assertEqual(
                [r["action"] for r in audits], ["archive_object", "restore_object"]
            )
            self.assertEqual(audits[1]["reverted_from"], audits[0]["id"])
            self.assertEqual(
                [
                    r[0]
                    for r in w.execute(
                        "select event_type from outbox_events where aggregate_type='object' and aggregate_id=? order by seq desc limit 2",
                        (str(target),),
                    )
                ],
                ["upsert", "archive"],
            )
            self.assertEqual(
                refs,
                {k: [tuple(r) for r in w.execute("select * from " + k)] for k in refs},
            )

    def test_withdrawing_one_item_marks_content_trials_outdated_and_rechecks_working_drafts(
        self,
    ):
        from test_discovery import seed as topic_seed, run_guided
        from test_view_flow import view

        with sample() as (cfg, w):
            ids = topic_seed(w)
            trial = run_guided(cfg)
            m = service(cfg)
            ask = request(ids[2])
            plan = m.request("preview", ask)
            self.assertEqual(plan["archive"][0]["trial_count"], 1)
            old = launch(m, ask)
            new = launch(m, ask)
            pid = submit(m, new)
            pending = m.request("detail", dict(SCOPE, id=old["id"]))
            self.assertTrue(pending["drafts"][0]["archive_stale"])
            with self.assertRaises(draft_policy.DraftError):
                submit(m, old)
            self.assertTrue(approval.approve(w, pid).ok)
            selected = view(cfg, "suggestions", focus=trial["id"])["groups"][0]
            self.assertEqual(selected["outdated"], 1)
            self.assertEqual(selected["reselect"]["match"]["domains"], ["旧筐名"])
            self.assertNotIn("观测台", str(selected))
            refused(lambda: view(cfg, "comparison", run=trial["id"]), 409)
            restore(w, pid, ids[2])
            self.assertEqual(snapshot(w, ids[2]), (3, "active"))
            # The old outcome remains a historical record, never treated as a fresh v3 decision.
            self.assertEqual(view(cfg, "suggestions")["groups"][0]["outdated"], 1)

    def test_old_text_index_cannot_restore_an_archived_candidate(self):
        with (
            sample() as (cfg, w),
            closing(db.connect(cfg.path("paths.index_db"))) as index,
        ):
            oid = seed(w, index)[0]
            scope = manifest.authorize(w, 2, 3)

            def result():
                recalled, selected, *_ = trials._probe(
                    w, index, scope, "风廊原型", 2**62, oid, [], False
                )
                return recalled, bool(selected)

            self.assertEqual(result(), (True, True))
            m = service(cfg)
            pid = submit(m, launch(m, request(oid)))
            self.assertTrue(approval.approve(w, pid).ok)
            self.assertTrue(indexed(index, oid))
            self.assertEqual(result(), (False, False))
            approved_sync.sync_approved(w, index, pid)
            self.assertEqual(result(), (False, False))
            restore(w, pid, oid)
            approved_sync.sync_approved(w, index, pid)
            self.assertEqual(result(), (True, True))

    def test_archive_candidate_selection_is_explicit_private_and_bound_to_the_group(
        self,
    ):
        with sample() as (cfg, w):
            ids = seed(w)
            m = service(cfg)
            avail = m.request("archive_targets", dict(SCOPE, query="别名试验"))
            self.assertEqual([r["id"] for r in avail["items"]], [ids[0]])
            refused(
                lambda: m.request("archive_targets", dict(SCOPE, target=ids[-1])), 404
            )
            refused(lambda: m.request("archive_targets", dict(SCOPE, target=True)))
            mem = repo.create_object(w, "member", 1, dict(display_name="不能归档"))
            for i in (ids[-1], mem, 99999):
                with self.assertRaises(draft_policy.DraftError):
                    m.request("preview", request(i))
            for invalid in ([], [ids[0]] * 2, [True], list(range(1, 10)), ["all"], 1):
                refused(
                    lambda: m.request("preview", dict(request(1), archive_ids=invalid))
                )
            for extra in (
                dict(mode="range"),
                dict(task=""),
                dict(approve=True),
                dict(object=1),
                dict(compare_ids=ids[:2]),
                dict(command="DELETE"),
            ):
                refused(lambda: m.request("preview", dict(request(1), **extra)))
            args = request(ids[0])
            pre = m.request("preview", args)
            refused(
                lambda: m.request(
                    "start", dict(request(ids[1]), consent=True, token=pre["token"])
                ),
                409,
            )
            self.assertFalse(w.execute("select 1 from proposals").fetchone())

    def test_archive_lookup_only_lists_current_verified_approvals(self):
        with sample() as (cfg, w):
            ids = seed(w)
            m = service(cfg)

            def history(**args):
                return m.request("archive_history", dict(SCOPE, **args))["items"]

            for invalid in (
                dict(page=True),
                dict(page=0),
                dict(page="2"),
                dict(query=1),
                dict(target=ids[0]),
                dict(restore=True),
            ):
                refused(lambda: history(**invalid))
            refused(lambda: history(room=4), 403)
            self.assertEqual(history(), [])
            drafts = launch(m, request(*ids[:2]))
            pid = submit(m, drafts)
            self.assertEqual(history(), [])
            self.assertTrue(approval.approve(w, pid).ok)
            version = w.execute("pragma data_version").fetchone()[0]
            for q in ("", "风廊", "别名试验", "#" + str(ids[0])):
                rows = history(query=q)
                self.assertEqual([r["id"] for r in rows], [ids[0]])
                self.assertEqual(rows[0]["proposal"], pid)
                self.assertEqual(rows[0]["version"], 2)
                self.assertEqual(
                    set(rows[0]),
                    {"id", "title", "kind", "proposal", "version", "reviewed"},
                )
            self.assertEqual(w.execute("pragma data_version").fetchone()[0], version)
            self.assertEqual(history(query="跳跃"), [])
            self.assertEqual(history(page=2), [])
            self.assertEqual(restore(w, pid, ids[0]), 3)
            self.assertEqual(history(), [])
            next_id = submit(m, launch(m, request(ids[0])))
            self.assertTrue(approval.approve(w, next_id).ok)
            self.assertEqual([r["proposal"] for r in history()], [next_id])
            w.execute("UPDATE accounts SET subject_wxid='新绑定' WHERE scope_id=2")
            self.assertEqual(history(), [])

    def test_archive_lookup_pages_never_mix_active_and_withdrawn(self):
        with sample() as (cfg, w), patch("wxbot_studio.curator.archive_review.PAGE", 1):
            ids = seed(w)
            m = service(cfg)
            drafts = launch(m, request(*ids[:2]))
            for n in range(2):
                self.assertTrue(approval.approve(w, submit(m, drafts, n)).ok)
            active = m.request("archive_targets", dict(SCOPE, page=2))
            self.assertNotIn(active["items"][0]["id"], ids[:2])
            self.assertTrue(active["more"])
            pages = [m.request("archive_history", dict(SCOPE, page=n)) for n in (1, 2)]
            self.assertEqual([p["more"] for p in pages], [True, False])
            self.assertEqual([p["items"][0]["id"] for p in pages], ids[1::-1])
            refused(
                lambda: m.request("archive_targets", dict(SCOPE, target=ids[2], page=2))
            )
            w.execute("UPDATE audit_logs SET before_json='{}'")
            self.assertEqual(m.request("archive_history", SCOPE)["items"], [])

    def test_conversational_shortlist_is_not_a_proposal_or_a_submittable_draft(self):
        with sample() as (cfg, w):
            ids = seed(w)
            args = dict(
                SCOPE, model=MODEL, mode="catalog", task="查找值得归档的过期材料"
            )
            flag = dict(
                tool="flag_archive",
                arguments=dict(id=ids[0], reason="测试占位，待确认"),
            )
            inspect = dict(tool="inspect_many", arguments=dict(ids=ids[:2]))
            m = service(cfg, flag, inspect, flag, flag, DONE)
            result = launch(m, args)
            self.assertEqual(result["status"], "completed", result["summary"])
            candidates = [
                n["archive_candidate"]
                for n in result["findings"]
                if n.get("archive_candidate")
            ]
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0]["id"], ids[0])
            self.assertFalse(result["drafts"])
            self.assertEqual(
                [e["status"] for e in result["events"] if e["tool"] == "flag_archive"],
                ["error", "ok", "error"],
            )
            refused(lambda: submit(m, result), 409)
            repo.update_object(w, ids[0], 1, dict(summary="新版本"))
            later = m.request("detail", dict(SCOPE, id=result["id"]))
            self.assertTrue(
                next(
                    n["archive_candidate"]["stale"]
                    for n in later["findings"]
                    if n.get("archive_candidate")
                )
            )
            self.assertFalse(w.execute("select 1 from proposals").fetchone())

    def test_conversational_shortlist_cannot_be_used_as_a_batch_action(self):
        from wxbot_studio.curator.investigation import _available

        for spec in (
            dict(mode="range"),
            dict(mode="incremental"),
            dict(mode="catalog", test_target=True),
            dict(mode="catalog", compare_ids=[1, 2]),
            dict(mode="catalog", view_checks={"x": 1}),
        ):
            self.assertNotIn("flag_archive", _available(dict(semantic=False, **spec)))
        with sample() as (cfg, w):
            ids = seed(w)
            m = service(
                cfg,
                dict(tool="inspect", arguments=dict(id=ids[0])),
                dict(
                    tool="flag_archive",
                    arguments=dict(id=ids[0], reason="无直接依据", submit=True),
                ),
                DONE,
            )
            j = launch(m, dict(SCOPE, model=MODEL, mode="catalog", task="核对资料"))
            self.assertFalse([n for n in j["findings"] if n.get("archive_candidate")])
            self.assertFalse(w.execute("select 1 from proposals").fetchone())

    def test_model_can_abstain_and_cannot_introduce_a_target(self):
        with sample() as (cfg, w):
            ids = seed(w)

            def choose(messages):
                self.assertEqual(len(messages), 2)
                for term in (
                    "以后每周四读书会",
                    "未选择的秘密资料",
                    "渡口关卡设计",
                    "全部可见知识",
                    "msg_uid",
                    "archive_stamp",
                ):
                    self.assertNotIn(term, str(messages))
                return {
                    "decisions": [
                        dict(ref=3, choice="keep", reason="有独立用途"),
                        dict(ref=1, choice="review", reason="缺少资料"),
                        dict(ref=2, choice="archive", reason="确认撤下目标"),
                    ]
                }

            m = service(cfg, choose)
            job = launch(m, request(*ids[:3], model=MODEL))
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual([d["target"] for d in job["drafts"]], [ids[1]])
            self.assertEqual(m.llm.calls, 1)
            self.assertFalse(w.execute("select 1 from proposals").fetchone())
            for invalid in (
                dict(ref=99, choice="archive"),
                dict(ref=1, choice="delete"),
                dict(ref=1, choice="archive", id=ids[1]),
            ):
                miss = launch(
                    service(cfg, dict(decisions=[dict(invalid, reason="不合法")])),
                    request(ids[0], model=MODEL),
                )
                self.assertEqual(miss["status"], "failed")
                self.assertFalse(miss["drafts"])
            self.assertEqual(
                proposals.get(w, submit(m, job))["target_object_id"], ids[1]
            )

    def test_protect_child_chapters_and_detect_changes_between_every_step(self):
        with sample() as (cfg, w):
            ids = seed(w)
            m = service(cfg)
            target = ids[0]
            work = ids[3]
            book = launch(m, request(work))
            c = repo.create_object(
                w,
                "chapter",
                3,
                dict(
                    work_object_id=work,
                    title="子章节",
                    order_no=1,
                    content="原文",
                    char_count=2,
                ),
            )
            with self.assertRaises(draft_policy.DraftError):
                submit(m, book)
            with self.assertRaises(draft_policy.DraftError):
                m.request("preview", request(work))
            self.assertEqual(snapshot(w, c), (1, "active"))
            pre = m.request("preview", request(target))
            w.execute("update aliases set alias='改名'")
            refused(
                lambda: m.request(
                    "start", dict(request(target), consent=True, token=pre["token"])
                ),
                409,
            )
            job = launch(m, request(target))
            pid = submit(m, job)
            with self.assertRaises(draft_policy.DraftError):
                m.request("preview", request(target))
            w.execute("update links set note='新关联说明'")
            result = approval.approve(w, pid)
            self.assertFalse(result.ok)
            self.assertEqual(snapshot(w, target), (1, "active"))
            self.assertEqual(
                w.execute("select count(*)from audit_logs").fetchone()[0], 0
            )
            self.assertEqual(approval.reject(w, pid).outcome, "rejected")
            self.assertEqual(snapshot(w, target), (1, "active"))

    def test_authorization_and_approval_integrity_are_rechecked(self):
        for modification in (
            "UPDATE accounts SET subject_wxid='已换绑定' WHERE scope_id=2",
            "UPDATE account_groups SET state='inactive'",
            "UPDATE proposals SET rationale='换成其他理由'",
            "UPDATE proposals SET diff_json='{}'",
            "UPDATE entities SET detail='内容变化' WHERE object_id=1",
        ):
            with sample() as (cfg, w):
                ids = seed(w)
                m = service(cfg)
                pid = submit(m, launch(m, request(ids[0])))
                w.execute(modification)
                self.assertFalse(approval.approve(w, pid).ok)
                self.assertEqual(snapshot(w, ids[0]), (1, "active"))
                self.assertFalse(w.execute("select 1 from audit_logs").fetchone())

    def test_restore_parent_then_child_keeps_their_original_ids(self):
        from fastapi.testclient import TestClient
        from wxbot_studio.admin.app import create_app
        from wxbot_studio.admin import data_inbox

        with (
            sample() as (cfg, w),
            closing(db.connect(cfg.path("paths.index_db"))) as idx,
        ):
            work = seed(w, idx)[3]
            ch = repo.create_object(
                w,
                "chapter",
                3,
                dict(
                    work_object_id=work,
                    title="单章",
                    order_no=1,
                    content="单章原文",
                    char_count=4,
                ),
            )
            header, body = indexer.compose_object_text(
                "chapter", repo.get_object(w, ch)
            )
            indexer.write_object_chunks(
                idx,
                object_id=ch,
                scope_id=3,
                source_version=1,
                header=header,
                body=body,
            )
            m = service(cfg)
            a = submit(m, launch(m, request(ch)))
            self.assertTrue(approval.approve(w, a).ok)
            b = submit(m, launch(m, request(work)))
            self.assertTrue(approval.approve(w, b).ok)
            # Archival and restoration have a required order. Index events can lag
            # behind the two decisions and must remain valid in either sequence.
            self.assertGreater(approved_sync.sync_approved(w, idx, b).deleted, 0)
            detail = data_inbox.detail(cfg, a)
            self.assertTrue(detail["recheck"]["syncable"], detail["recheck"])
            self.assertFalse(detail["archive"]["restorable"])
            self.assertEqual(detail["archive"]["parent"]["proposal"], b)
            app = create_app(cfg)
            origin = f"http://127.0.0.1:{app.state.policy.port}"
            with TestClient(app, base_url=origin) as client:
                page = client.get(f"/inbox/{a}").text
                self.assertIn(f'href="/inbox/{b}?view=handled"', page)
                self.assertIn("请先恢复作品", page)
                self.assertIn("同步本条并核对", page)
                self.assertNotIn('id="inbox-restore"', page)
            self.assertGreater(approved_sync.sync_approved(w, idx, a).deleted, 0)
            self.assertFalse(indexed(idx, ch))
            self.assertFalse(indexed(idx, work))
            with self.assertRaises(draft_policy.DraftError):
                restore(w, a, ch)
            self.assertEqual(restore(w, b, work), 3)
            self.assertTrue(data_inbox.detail(cfg, a)["archive"]["restorable"])
            self.assertEqual(restore(w, a, ch), 3)
            self.assertGreater(approved_sync.sync_approved(w, idx, a).chunks, 0)
            self.assertGreater(approved_sync.sync_approved(w, idx, b).chunks, 0)
            self.assertEqual(indexed(idx, work)[0][0], 3)
            self.assertEqual(indexed(idx, ch)[0][0], 3)
            self.assertEqual(repo.get_object(w, ch)["work_object_id"], work)
            self.assertEqual(repo.get_object(w, ch)["content"], "单章原文")

    def test_changed_audit_snapshot_cannot_be_used_to_restore(self):
        with sample() as (cfg, w):
            target = seed(w)[0]
            m = service(cfg)
            pid = submit(m, launch(m, request(target)))
            self.assertTrue(approval.approve(w, pid).ok)
            w.execute("UPDATE audit_logs SET before_json='{}'")
            with self.assertRaises(approved.Unverified):
                approved.resolve(w, pid)
            with self.assertRaises(draft_policy.DraftError):
                restore(w, pid, target)
            self.assertEqual(snapshot(w, target), (2, "archived"))

    def test_restore_requires_intact_approval_and_rolls_back_on_audit_error(self):
        with sample() as (cfg, w):
            ids = seed(w)
            m = service(cfg)
            target = ids[0]
            pid = submit(m, launch(m, request(target)))
            self.assertTrue(approval.approve(w, pid).ok)
            for no, ver in [(True, 2), (target, 1), (ids[1], 2)]:
                with self.assertRaises(draft_policy.DraftError):
                    restore(w, pid, no, ver)
            with patch("wxbot_studio.ontology.audit.append", side_effect=RuntimeError):
                with self.assertRaises(RuntimeError):
                    restore(w, pid, target)
            self.assertEqual(snapshot(w, target), (2, "archived"))
            self.assertEqual(proposals.get(w, pid)["review_status"], "approved")
            w.execute("UPDATE audit_logs SET target_object_id=?", (ids[1],))
            with self.assertRaises(draft_policy.DraftError):
                restore(w, pid, target)

    def test_ui_archive_has_a_separate_confirmed_restore_and_reindexes(self):
        from fastapi.testclient import TestClient
        from wxbot_studio.admin.app import create_app
        from wxbot_studio.admin.security import CSRF_COOKIE

        with (
            sample() as (cfg, w),
            closing(db.connect(cfg.path("paths.index_db"))) as idx,
        ):
            oid = seed(w, idx)[0]
            m = service(cfg)
            job = launch(m, request(oid))
            pid = submit(m, job)
            app = create_app(cfg)
            origin = "http://127.0.0.1:" + str(app.state.policy.port)
            url = "/inbox/" + str(pid)
            with TestClient(app, base_url=origin) as user:
                self.assertIn("申请归档", user.get("/wiki/" + str(oid)).text)
                self.assertIn("归档知识", user.get("/govern").text)
                pending = user.get(url).text
                queue = user.get("/inbox").text
                self.assertIn('data-archive="true"', queue)
                self.assertIn("归档须单独勾选", queue)
                self.assertIn("批准归档", pending)
                self.assertIn("归档影响", pending)
                self.assertNotIn('id="inbox-restore"', pending)
                headers = {
                    "origin": origin,
                    "x-csrf-token": user.cookies.get(CSRF_COOKIE),
                    "accept": "application/json",
                }
                confirmed = dict(confirm=True, target=oid, version=2)
                self.assertEqual(
                    user.post(url + "/restore", json=confirmed).status_code, 403
                )
                self.assertEqual(
                    user.post(
                        url + "/restore", json=confirmed, headers=headers
                    ).status_code,
                    409,
                )
                self.assertTrue(
                    user.post(
                        url + "/approve", json=dict(note="已确认"), headers=headers
                    ).json()["ok"]
                )
                page = user.get(url).text
                self.assertIn("撤销归档", page)
                self.assertIn("同步本条并核对", page)
                self.assertTrue(
                    user.post(
                        url + "/sync", json={"confirm": True}, headers=headers
                    ).json()["ok"]
                )
                self.assertIn("没有残留片段", user.get(url).text)
                for bad, code in (
                    (dict(confirmed, confirm=1), 400),
                    (dict(confirmed, extra=1), 400),
                    (dict(confirmed, version=1), 409),
                ):
                    self.assertEqual(
                        user.post(
                            url + "/restore", json=bad, headers=headers
                        ).status_code,
                        code,
                    )
                self.assertEqual(
                    user.post(url + "/restore", json=confirmed, headers=headers).json()[
                        "version"
                    ],
                    3,
                )
                page = user.get(url).text
                self.assertIn("已撤销归档", page)
                self.assertIn("同步本条并核对", page)
                self.assertTrue(
                    user.post(
                        url + "/sync", json={"confirm": True}, headers=headers
                    ).json()["ok"]
                )
                self.assertIn("检索片段与当前版本一致", user.get(url).text)
                self.assertEqual(
                    user.post(
                        url + "/restore", json=confirmed, headers=headers
                    ).status_code,
                    409,
                )


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
