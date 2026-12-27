"""A real temporary authority and FTS index. Vector fixtures never leave this directory."""

from contextlib import closing, contextmanager
import json
from pathlib import Path
import sys
import traceback
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools" / "eval")]
from governance import sample
from test_manual import DRAFT, DONE, FIND, launch, related, service
from wxbot_studio.admin import data_inbox
from wxbot_studio.curator import drafts, manifest, recheck, trials
from wxbot_studio.ontology import approval, approved, repo
from wxbot_studio.search import approved_sync, indexer, syncer
from wxbot_studio.storage import db, schema_index


@contextmanager
def base():
    with sample() as (cfg, w), closing(db.connect(cfg.path("paths.index_db"))) as idx:
        yield cfg, w, idx


def submit(w, idx, **patch):
    scope = manifest.authorize(w, 2, 3)
    raw = {**DRAFT["arguments"], "evidence": ["m1"], **patch}
    draft = drafts.prepare(w, scope, raw, allowed_uids={"m1", "m2"})
    draft["trial"] = trials.compare(w, idx, scope, draft, before_ms=1796745600000)
    assert draft["trial"]["status"] in ("ok", "warning"), draft["trial"]
    return drafts.submit(w, scope, draft, run_id="r1")


def publish(w, idx, **patch):
    pid = submit(w, idx, **patch)
    result = approval.approve(w, pid, allowed_scope_ids=[3])
    assert result.ok, result
    return pid


sync = approved_sync.sync_approved


def refuse(call, status=None):
    try:
        call()
    except approved.Unverified as exc:
        assert status is None or exc.status == status, exc
        return
    raise AssertionError("missing refusal")


def snapshot(idx):
    return [
        [tuple(r) for r in idx.execute("SELECT * FROM " + t)]
        for t in ("chunks", "embeddings", "index_meta")
    ]


def test_real_manual_approval_exercises_readonly_recheck_and_idempotent_sync():
    with base() as (cfg, w, idx):
        manual = service(cfg, FIND, DRAFT, DONE)
        job = launch(manual)
        pid = manual.request("submit", dict(related(job), index=0))["proposal_id"]
        detail = data_inbox.detail(cfg, pid)
        assert detail["recheck"] is None
        assert detail["activity"] == dict(account=2, room=3, partial=False)
        refuse(lambda: sync(w, idx, pid), "unsupported")
        assert approval.approve(w, pid).ok
        count = w.total_changes
        first = data_inbox.detail(cfg, pid)["recheck"]
        assert (
            first["status"] == "pending_sync"
            and first["syncable"]
            and not first["cases"]
        )
        assert not idx.execute("SELECT * FROM chunks").fetchone()
        assert sync(w, idx, pid).chunks == 1
        state = snapshot(idx)
        assert sync(w, idx, pid).notes["versions_updated"] == 0
        r = data_inbox.detail(cfg, pid)["recheck"]
        assert r["status"] == "ok" and r["target_only"]
        assert [q["selected"] for q in r["cases"]] == [True, True, False]
        assert r["cases"][0]["evidence"]
        assert w.total_changes == count and snapshot(idx) == state
        assert schema_index.meta(idx)["synced_seq"] == "0"
        assert manual.llm.calls == 3
        w.execute("UPDATE account_groups SET state='inactive'")
        assert data_inbox.detail(cfg, pid)["activity"] is None


def test_cursor_ahead_and_deferred_object_never_pass_by_cursor_alone():
    with base() as (cfg, w, idx):
        pid = publish(w, idx)
        consumer = syncer.IndexSyncer(w, idx)
        consumer.run_once()
        assert consumer.last_deferred == {"object": 1}
        assert recheck.approved(w, cfg, pid)["status"] == "pending_sync"
        sync(w, idx, pid)
        r = recheck.approved(w, cfg, pid)
        assert r["status"] == "ok" and not r["target_only"]
        idx.execute("UPDATE index_meta SET value='1234' WHERE key='synced_seq'")
        refuse(lambda: sync(w, idx, pid), "unavailable")
        assert recheck.approved(w, cfg, pid)["status"] == "unavailable"


def test_false_positive_and_lag_are_visible():
    with base() as (cfg, w, idx):
        pid = publish(w, idx, negatives=["蓝灯是照明设备吗"])
        sync(w, idx, pid)
        r = recheck.approved(w, cfg, pid)
        assert r["status"] == "warning" and not r["cases"][-1]["passed"]
        repo.create_object(
            w, "work", 3, {"title": "新来的作品", "overview": "另一部作品的正文"}
        )
        r = recheck.approved(w, cfg, pid)
        assert r["status"] == "pending_sync" and not r["cases"] and not r["syncable"]
        syncer.IndexSyncer(w, idx).run_once()
        assert recheck.approved(w, cfg, pid)["status"] == "pending_sync"
        indexer.write_object_chunks(
            idx, object_id=2, scope_id=3, header="新来的作品", body="另一部作品的正文"
        )
        assert recheck.approved(w, cfg, pid)["status"] == "warning"


def test_dead_letter_prevents_passing_or_mutating():
    with base() as (cfg, w, idx):
        pid = publish(w, idx)
        w.execute(
            "INSERT INTO sync_dead_letters(seq,aggregate_type,aggregate_id,first_seen_at,last_try_at,reason_code)"
            " VALUES(1,'object','1','a','b','test')"
        )
        refuse(lambda: sync(w, idx, pid), "unavailable")
        assert not idx.execute("SELECT * FROM chunks").fetchone()
        assert recheck.approved(w, cfg, pid)["status"] == "unavailable"
        w.execute(
            "UPDATE sync_dead_letters SET resolved_at='later',resolved_by='测试员'"
        )
        sync(w, idx, pid)
        assert recheck.approved(w, cfg, pid)["status"] == "ok"


def test_revoked_changed_or_missing_records_halt_both_paths():
    for sql in (
        "UPDATE accounts SET enabled=0",
        "DELETE FROM account_groups",
        "UPDATE messages SET content='不同' WHERE msg_uid='m1'",
        "UPDATE proposal_evidence SET excerpt='不同'",
        "DELETE FROM object_sources",
        "UPDATE memes SET meaning='另一个意思'",
        "UPDATE objects SET version=2",
        "UPDATE objects SET status='archived'",
        "UPDATE audit_logs SET actor_id='not-the-reviewer'",
        "UPDATE audit_logs SET after_json='{}'",
        "DELETE FROM outbox_events",
        "UPDATE proposals SET payload_json='{}'",
        "UPDATE proposals SET review_status='reverted'",
        "UPDATE proposals SET diff_json='{}'",
    ):
        with base() as (cfg, w, idx):
            pid = publish(w, idx)
            sync(w, idx, pid)
            before = snapshot(idx)
            w.execute(sql)
            result = recheck.approved(w, cfg, pid)
            assert (
                result["status"] in ("stale", "unsupported", "unavailable")
                and not result["cases"]
            ), sql
            refuse(lambda: sync(w, idx, pid))
            assert snapshot(idx) == before


def test_corrupted_questions_do_not_become_success():
    with base() as (cfg, w, idx):
        pid = publish(w, idx)
        sync(w, idx, pid)
        row = w.execute("SELECT diff_json FROM proposals").fetchone()[0]
        for field, value in (
            ("method", "other"),
            ("questions_hash", None),
            ("cases", []),
            ("before_ms", -1),
            ("before_ms", 1796745700000),
            ("fingerprint", "old"),
        ):
            diff = json.loads(row)
            diff["trial"][field] = value
            w.execute("UPDATE proposals SET diff_json=?", (json.dumps(diff),))
            assert recheck.approved(w, cfg, pid)["status"] == "unsupported"


def test_broken_fts_and_chunk_drift_not_scored():
    with base() as (cfg, w, idx):
        pid = publish(w, idx)
        sync(w, idx, pid)
        idx.execute("UPDATE chunks SET content_hash='x'")
        assert recheck.approved(w, cfg, pid)["status"] == "pending_sync"
        sync(w, idx, pid)
        idx.execute(
            "INSERT INTO fts_chunks(fts_chunks,rowid,tokenized_text) SELECT 'delete',chunk_id,tokenized_text FROM chunks"
        )
        assert recheck.approved(w, cfg, pid)["status"] == "unavailable"
        refuse(lambda: sync(w, idx, pid), "unavailable")


def test_update_alias_and_source_track_versions_without_duplicate_rows():
    with base() as (cfg, w, idx):
        pid = publish(w, idx)
        sync(w, idx, pid)
        for n, (action, fields, uid) in enumerate(
            (
                ("add_source", {}, "m2"),
                ("add_alias", {"alias": "集合信号"}, "m2"),
                ("update_object", {"meaning": "每周四读书会集合信号"}, "m2"),
            ),
            start=2,
        ):
            old = pid
            pid = publish(
                w, idx, action=action, target=1, fields=fields, evidence=[uid]
            )
            refuse(lambda: sync(w, idx, old), "stale")
            r = sync(w, idx, pid)
            assert bool(r.notes.get("reused")) == (n < 4)
            assert [
                tuple(row) for row in idx.execute("SELECT source_version FROM chunks")
            ] == [(n,)]
            assert recheck.approved(w, cfg, pid)["version"] == n
        assert not approval.approve(w, pid).ok


class Vectors:
    """Deterministic test double for revision and atomicity checks, never a model provider."""

    def info(self):
        return SimpleNamespace(
            model_id="test",
            model_revision="v3",
            dimension=2,
            semantic=True,
            model_revision_known=True,
        )

    def embed_texts(self, texts):
        return [[0.5, 0.5] for _ in texts]


def vector_meta(idx):
    indexer.set_index_meta(
        idx, model_id="test", model_revision="v3", dimension=2, vectors_enabled=True
    )


def test_vector_preservation_failure_and_rollback():
    with base() as (cfg, w, idx):
        vector_meta(idx)
        pid = publish(w, idx)
        refuse(lambda: sync(w, idx, pid), "needs_model")
        assert not recheck.approved(w, cfg, pid)["syncable"]
        sync(w, idx, pid, embedder=Vectors())
        vectors = snapshot(idx)[1]
        pid = publish(w, idx, action="add_source", target=1, fields={}, evidence=["m2"])
        assert sync(w, idx, pid).notes["versions_updated"] == 1
        assert snapshot(idx)[1] == vectors
        pid = publish(
            w, idx, action="update_object", target=1, fields={"meaning": "周四集合信号"}
        )
        before = snapshot(idx)
        for wrong in (lambda _: [], lambda _: [[0.5]], lambda _: [[0.5, 0.5, 0.5]]):
            bad = Vectors()
            bad.embed_texts = wrong
            refuse(lambda: sync(w, idx, pid, embedder=bad))
            assert snapshot(idx) == before and not idx.in_transaction
        bad = Vectors()
        info = bad.info()
        info.model_revision = "v2"
        bad.info = lambda: info
        refuse(lambda: sync(w, idx, pid, embedder=bad), "needs_model")
        assert snapshot(idx) == before
        assert sync(w, idx, pid, embedder=Vectors()).embeddings == 1
        assert recheck.approved(w, cfg, pid)["status"] in ("ok", "warning")


def test_unknown_revision_cannot_receive_new_vectors():
    with base() as (cfg, w, idx):
        vector_meta(idx)
        idx.execute(
            "UPDATE index_meta SET value='unknown' WHERE key='embedding_model_revision'"
        )
        pid = publish(w, idx)
        before = snapshot(idx)
        refuse(lambda: sync(w, idx, pid, embedder=Vectors()), "needs_model")
        assert snapshot(idx) == before


def test_concurrent_authority_change_during_embedding_aborts_index_write():
    with base() as (cfg, w, idx):
        vector_meta(idx)
        pid = publish(w, idx)
        before = snapshot(idx)

        def change(texts):
            with closing(db.connect(cfg.path("paths.world_db"))) as other:
                repo.update_object(other, 1, 1, {"meaning": "出现更新"})
            return Vectors().embed_texts(texts)

        bad = Vectors()
        bad.embed_texts = change
        refuse(lambda: sync(w, idx, pid, embedder=bad), "stale")
        assert snapshot(idx) == before and not idx.in_transaction


def test_approved_archive_clears_only_its_derived_record():
    with base() as (cfg, w, idx):
        vector_meta(idx)
        sync(w, idx, publish(w, idx), embedder=Vectors())
        repo.create_object(w, "work", 3, {"title": "独立资料"})
        indexer.write_object_chunks(
            idx,
            object_id=2,
            scope_id=3,
            header="独立资料",
            body="独立资料",
            model_id="test",
            model_revision="v3",
            embedder=Vectors(),
        )
        pid = w.execute(
            "INSERT INTO proposals(action_type,target_object_id,base_version,idempotency_key,"
            "payload_json,diff_json,rationale,review_status,created_at)"
            " VALUES('archive_object',1,1,'archive','{}','{}','测试','pending','now')"
        ).lastrowid
        assert approval.approve(w, pid).ok
        assert sync(w, idx, pid).deleted == 1
        assert sync(w, idx, pid).deleted == 0
        assert idx.execute("SELECT parent_id FROM chunks").fetchone()[0] == "2"
        assert idx.execute("SELECT count(*) FROM embeddings").fetchone()[0] == 1
        assert not idx.execute(
            "SELECT * FROM fts_chunks WHERE fts_chunks MATCH '蓝灯'"
        ).fetchone()


def test_review_links_to_actual_private_job_then_probe_requires_new_consent():
    from fastapi.testclient import TestClient
    from wxbot_studio.admin.app import create_app

    with base() as (cfg, w, idx):
        manual = service(cfg, FIND, DRAFT, DONE)
        job = launch(manual)
        pid = manual.request("submit", dict(related(job), index=0))["proposal_id"]
        app = create_app(cfg)
        origin = "http://127.0.0.1:" + str(app.state.policy.port)
        with TestClient(app, base_url=origin) as client:
            url = f"/inbox/{pid}"
            link = f"/govern?run={job['id']}&amp;room=3&amp;account=2"
            pending = client.get(url).text
            assert link in pending and "换问法试查" not in pending
            assert approval.approve(w, pid).ok
            assert "换问法试查" not in client.get(url).text
            sync(w, idx, pid)
            after = client.get(url).text
            assert (
                link in after
                and "让管家换问法试查" in after
                and "intent=probe" in after
            )
            w.execute("UPDATE account_groups SET state='inactive'")
            stale = client.get(url).text
            assert link not in stale and "让管家换问法试查" not in stale
            assert manual.llm.calls == 3


def test_http_get_readonly_post_scope_csrf_and_explicit_confirmation():
    from fastapi.testclient import TestClient
    from wxbot_studio.admin.app import create_app
    from wxbot_studio.admin.security import CSRF_COOKIE

    with base() as (cfg, w, idx):
        pid = publish(w, idx)
        app = create_app(cfg)
        origin = "http://127.0.0.1:" + str(app.state.policy.port)
        client = TestClient(app, base_url=origin)
        url = f"/inbox/{pid}"
        assert "同步本条并复测" in client.get(url).text
        endpoint = url + "/sync"
        assert client.post(endpoint, json={"confirm": True}).status_code == 403
        headers = {"origin": origin, "x-csrf-token": client.cookies.get(CSRF_COOKIE)}
        for invalid in ({}, {"confirm": 1}, {"confirm": True, "oid": 1}):
            assert (
                client.post(endpoint, json=invalid, headers=headers).status_code == 400
            )
        assert not idx.execute("SELECT * FROM chunks").fetchone()
        assert client.post(endpoint, json={"confirm": True}, headers=headers).json()[
            "ok"
        ]
        page = client.get(url).text
        assert "符合预期" in page and "全库同步进度尚未更新" in page
        w.execute("DELETE FROM account_groups")
        assert (
            client.post(endpoint, json={"confirm": True}, headers=headers).status_code
            == 409
        )


def test_cli_default_only_checks_approval_and_requires_explicit_apply():
    sys.path.insert(0, str(ROOT / "tools"))
    from sync_approved import main as cli

    with base() as (cfg, w, idx):
        pid = publish(w, idx)
        args = [
            "--data-dir",
            str(cfg.path("paths.index_db").parent),
            "--proposal",
            str(pid),
        ]
        before = snapshot(idx)
        assert cli(args) == 0 and snapshot(idx) == before
        assert cli([*args, "--apply"]) == 0
        assert recheck.approved(w, cfg, pid)["status"] == "ok"


def main():
    tests = [
        f
        for name, f in sorted(globals().items())
        if name.startswith("test_") and callable(f)
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
            print("PASS " + fn.__name__)
        except Exception:
            failed += 1
            traceback.print_exc()
    print(f"{len(tests) - failed} passed, {failed} failed")
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
