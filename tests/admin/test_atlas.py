"""授权地图使用临时世界库与工作库，复核切群、重组、已知关系和来源边界。"""

from __future__ import annotations

import hashlib
import re
import sys
import traceback
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_studio import fixture, db, NOW
from wxbot_studio.admin import data_atlas
from wxbot_studio.curator import view_store, views
from wxbot_studio.curator.manifest import source, authorize
from wxbot_studio.curator.workspace import Journal, binding, initial
from wxbot_studio.ontology import repo
from wxbot_studio.ontology.draft_policy import digest


def sample():
    tmp, client, _ = fixture()
    path = tmp / "world.db"
    log = Journal(path)
    with closing(db.connect(path)) as w:
        bucket = binding(w, authorize(w, 3, 2))
        w.execute(
            "INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','other',?)",
            (NOW,),
        )
        w.execute(
            "INSERT INTO groups(scope_id,wx_group_id,name,created_at,updated_at) VALUES(4,'g4','另群',?,?)",
            (NOW, NOW),
        )
        w.execute(
            "INSERT INTO messages(msg_uid,group_scope_id,sender_name,content,ts_ms,created_at)"
            " VALUES('m:foreign',4,'另群成员','无权显示的别群原话',1000,?)",
            (NOW,),
        )
        foreign = repo.create_object(
            w, "entity", 4, dict(canonical_name="外群词条", entity_type="外群")
        )
        w.execute(
            "INSERT INTO links(src_object_id,dst_object_id,relation,created_at) VALUES(1,?,'mentions',?)",
            (foreign, NOW),
        )
    headers = {
        "origin": "http://127.0.0.1:8889",
        "x-csrf-token": client.cookies.get("wxbot_admin_csrf"),
    }

    def api(**params):
        return client.post(
            "/api/views/map", json={"account": 3, "room": 2, **params}, headers=headers
        )

    return path, client, log, bucket, api


def proposal(log, bucket, *, task="example", status="completed", **payload):
    spec = {"eligible": 0}
    log.create(bucket, task, spec)
    content = initial(spec)
    content["classes"] = [
        {"name": "重排预览", "definition": "核对本群新规则", "evidence": [], **payload}
    ]
    log.save(bucket, task, content, status=status)
    return {"run": task, "class": 0}


def test_live_shell_never_loads_demo_and_preserves_read_only_scope():
    path, client, log, _, api = sample()
    snapshot = hashlib.sha256(path.read_bytes()).hexdigest()
    assert 'href="/views/map"' in client.get("/views").text
    response = client.get("/views/map")
    assert (
        response.status_code == 200 and response.headers["cache-control"] == "no-store"
    )
    assert (
        "/static/atlas-live.js" in response.text
        and "/static/atlas-data.js" not in response.text
    )
    assert "示例数据" not in response.text and "示例作品05" not in response.text
    assert "script-src 'self'" in response.headers["content-security-policy"]
    for asset in re.findall(r'(?:src|href)="(/static/[^"]+)"', response.text):
        assert (
            re.search(r"[?]v=[a-f0-9]{12}$", asset)
            and client.get(asset).status_code == 200
        )
    assert (
        client.post("/api/views/map", json={"account": 3, "room": 2}).status_code == 403
    )
    assert api(room=4).status_code == 403
    assert api(page=False).status_code == 400
    assert api(phase="removed").status_code == 400
    data = api().json()
    assert data["name"] == "全部可见知识" and data["total"] == 4
    assert not data["draft"] and not data["comparison"]
    assert data["focus"] is None
    assert data["links"] == [
        {"from": "n2", "to": "n1", "label": "属于"},
        {"from": "n3", "to": "n1", "label": "属于"},
    ]
    assert (
        not log.path.exists()
        and snapshot == hashlib.sha256(path.read_bytes()).hexdigest()
    )
    with closing(db.connect(path)) as w:
        w.execute("UPDATE account_groups SET state='inactive'")
    assert api().status_code == 403


def test_sources_visible_only_for_current_room_with_shared_approval():
    path, _, _, _, api = sample()
    with closing(db.connect(path)) as w:
        member = repo.create_object(
            w, "member", 1, dict(display_name="作者", profile_summary="私有简介")
        )
        w.execute("UPDATE works SET author_object_id=? WHERE object_id=1", (member,))
        w.execute(
            "INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(1,'m:foreign','origin',?)",
            (NOW,),
        )
        w.execute(
            "INSERT INTO object_sources(object_id,msg_uid,created_at) VALUES(?,'m:test:0',?)",
            (member, NOW),
        )
        w.execute(
            "INSERT INTO object_sources(object_id,msg_uid,created_at,sharing_approved,approved_at)"
            " VALUES(?,'m:test:1',?,1,?)",
            (member, NOW, NOW),
        )
        for role in ("origin", "evidence"):
            w.execute(
                "INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(4,'m:test:0',?,?)",
                (role, NOW),
            )
        for i in range(8):
            uid = "u" + str(i)
            w.execute(
                "INSERT INTO messages(msg_uid,group_scope_id,sender_name,content,ts_ms,created_at)"
                " VALUES(?,2,'一名成员',?,?,?)",
                (uid, "长段落" * 150, 1700000000001 + i, NOW),
            )
            w.execute(
                "INSERT INTO object_sources(object_id,msg_uid,created_at) VALUES(4,?,?)",
                (uid, NOW),
            )
    response = api()
    assert "另群成员" not in response.text and "外群词条" not in response.text
    assert "无权显示" not in response.text and "私有简介" not in response.text
    data = response.json()
    parts = {row["oid"]: row for row in data["items"]}
    assert parts[1]["sources"] == []
    assert [s["text"] for s in parts[member]["sources"]] == ["纸飞机记录1"]
    assert parts[4]["sourceTotal"] == 9 and len(parts[4]["sources"]) == 4
    assert all(
        len(s["text"]) <= 320 and s["state"] == "原话节选" for s in parts[4]["sources"]
    )
    assert {"from": "n1", "to": "n" + str(member), "label": "作者"} in data["links"]


def test_saved_view_delta_is_based_on_current_access_and_prior_rules():
    path, _, log, bucket, api = sample()
    old = views.normalize(dict(name="校样", match={"include": [1, 2, 4]}))
    key = view_store.save(log, bucket, "", 0, old)["key"]
    new = views.normalize(dict(name="校样", match={"include": [1, 3]}))
    view_store.save(log, bucket, key, 1, new)
    expected = {
        "before": {1, 2, 4},
        "current": {1, 3},
        "added": {3},
        "removed": {2, 4},
        "kept": {1},
    }
    for phase, members in expected.items():
        data = api(key=key, phase=phase).json()
        assert not data["draft"] and data["comparison"]
        assert data["counts"] == {k: len(v) for k, v in expected.items()}
        assert {item["oid"] for item in data["items"]} == members
    assert api(key=key, phase="added", focus=2).status_code == 404
    with closing(db.connect(path)) as w:
        w.execute("UPDATE objects SET status='archived' WHERE id=1")
    assert api(key=key, phase="before").json()["counts"]["before"] == 1
    assert api(key=key, phase="current").json()["items"] == []
    view_store.archive(log, bucket, key, 2)
    assert api(key=key).status_code == 404
    assert "校样" not in api().text


def test_classification_preview_uses_pinned_union_not_persisted_result_counts():
    path, _, log, bucket, api = sample()
    first = views.normalize(dict(name="原分类", match={"include": [1, 2]}))
    key = view_store.save(log, bucket, "", 0, first)["key"]
    new = views.normalize(dict(name="新版", match={"include": [3]}))
    view_store.save(log, bucket, key, 1, new)
    args = proposal(
        log,
        bucket,
        view=views.normalize(dict(name="建议", match={"include": [2, 3]})),
        based_on=[
            dict(key="works", version=1, matches=999),
            dict(key=key, version=1, removed=999),
        ],
    )
    original = hashlib.sha256(log.path.read_bytes()).hexdigest()
    response = api(**args)
    data = response.json()
    assert data["draft"] and data["version"] == 0
    assert data["counts"] == dict(current=2, before=2, kept=1, added=1, removed=1)
    assert [entry["name"] for entry in data["basis"]] == ["长篇与作品", "原分类"]
    assert api(**args, phase="added").json()["items"][0]["oid"] == 3
    assert api(**args, phase="removed").json()["items"][0]["oid"] == 1
    assert api(**args, key="all").status_code == 400
    assert api(run="example", **{"class": True}).status_code == 404
    assert original == hashlib.sha256(log.path.read_bytes()).hexdigest()
    with closing(db.connect(path)) as w:
        w.execute(
            "INSERT INTO account_groups(account_scope_id,group_scope_id,updated_at) VALUES(3,4,?)",
            (NOW,),
        )
    assert api(room=4, **args).status_code == 404
    assert api(room=4, key=key).status_code == 404


def test_changed_evidence_and_incomplete_task_cannot_be_silently_substituted():
    path, _, log, bucket, api = sample()
    with closing(db.connect(path)) as w:
        stamp = digest(dict(source(w, 2, "m:test:0")))
    args = proposal(
        log,
        bucket,
        evidence=["m:test:0"],
        references={"m:test:0": [stamp, 0]},
        view=views.normalize(dict(name="建议", match={"kinds": ["meme"]})),
    )
    result = api(**args).json()
    assert result["draft"] and not result["items"] and result["counts"]["before"] == 0
    with closing(db.connect(path)) as w:
        w.execute("UPDATE messages SET content='临时变化' WHERE msg_uid='m:test:0'")
    assert api(**args).status_code == 409
    incomplete = proposal(log, bucket, task="unfinished", status="failed")
    assert api(**incomplete).status_code == 409


def test_page_limits_and_explicit_direct_neighbors_across_views():
    path, _, _, _, api = sample()
    with closing(db.connect(path)) as w:
        for i in range(32):
            child = repo.create_object(
                w, "entity", 2, dict(canonical_name=f"第{i}批", entity_type="校样")
            )
            w.execute(
                "INSERT INTO links(src_object_id,dst_object_id,relation,created_at)"
                " VALUES(? ,1,'mentions',?)",
                (child, NOW),
            )
    first = api(key="works").json()
    assert (
        len(first["items"]) == 1
        and not first["links"]
        and first["items"][0]["degree"] == 34
    )
    assert api(key="works", focus=4).status_code == 404
    seen = set()
    for p in range(1, 5):
        data = api(key="works", focus=1, page=p).json()
        assert data["counts"]["current"] == 1 and len(data["items"]) <= 12
        assert data["total"] == 1 and data["focus"]["neighbors"] == 34
        assert data["focus"]["oid"] == 1 and data["focus"]["title"]
        assert data["items"][0]["within"] and data["items"][0]["oid"] == 1
        assert not any(i["within"] for i in data["items"][1:])
        assert len(data["links"]) == len(data["items"]) - 1
        observed = {i["id"] for i in data["items"][1:]}
        assert not seen.intersection(observed)
        seen.update(observed)
    assert len(seen) == 34
    assert api(query="校样未命中").json()["total"] == 0
    assert api(query="第1批").json()["total"] == 1
    with patch.object(data_atlas, "MAX_EDGES", 2):
        assert api().json()["relationLimit"] == 2


def test_empty_workspace_and_disabled_views_do_not_create_example_data():
    path, _, log, bucket, api = sample()
    with closing(db.connect(path)) as w:
        w.execute("UPDATE objects SET status='archived'")
    data = api().json()
    assert data["total"] == 0 and not (data["items"] or data["links"] or data["topics"])
    for key in ("all", "works"):
        view_store.archive(log, bucket, key, 1)
    assert api().json() == {"empty": True}


def test_topic_directory_counts_and_filters_all_pages_and_updates_membership():
    path, _, log, bucket, api = sample()
    with closing(db.connect(path)) as w:
        ids = [repo.create_object(w, "entity", 2, dict(canonical_name=f"整理记录{i}", entity_type="校样")) for i in range(27)]
    key = view_store.save(log, bucket, "", 0, views.normalize(dict(name="项目资料", match={"include": ids})))['key']
    first = api().json()
    topic = next(t for t in first["catalog"] if t["name"] == "项目资料")
    assert topic["count"] == 27 and first["pages"] > 1
    seen = []
    for page in range(1, 4):
        result = api(topic=topic["key"], page=page).json()
        assert result["total"] == 27 and result["activeTopic"]
        assert next(t for t in result["catalog"] if t["key"] == topic["key"])["count"] == 27
        seen.extend(item["oid"] for item in result["items"])
    assert len(seen) == len(set(seen)) == 27 and set(seen) == set(ids)
    assert api(topic="unknown").status_code == 404
    assert api(topic=True).status_code == 400
    with closing(db.connect(path)) as w:
        w.execute("UPDATE objects SET status='archived' WHERE id=?", (ids[0],))
    current = api(topic=topic["key"]).json()
    assert current["total"] == 26 and current["scope"] == dict(account=3, room=2)
    assert all(item["href"].startswith("/") for item in current["items"])
    remaining = api(topic="unclassified").json()
    assert remaining["total"] == 3 and set(ids).isdisjoint(item["oid"] for item in remaining["items"])
    view_store.archive(log, bucket, key, 1)
    assert api(topic=topic["key"]).status_code == 404


def test_topic_directory_includes_later_views_and_respects_search_and_room():
    _, _, log, bucket, api = sample()
    for i in range(11):
        view_store.save(log, bucket, "", 0, views.normalize(dict(name=f"主题{i}", match={"include": [4]})))
    data = api().json()
    assert len([t for t in data["catalog"] if t["name"].startswith("主题")]) == 11
    assert data["otherThemes"] == 0
    topic = next(t for t in data["catalog"] if t["name"] == "主题10")
    assert {item["oid"] for item in api(topic=topic["key"]).json()["items"]} == {4}
    assert api(topic=topic["key"], query="不存在的问法").json()["total"] == 0
    assert api(topic=topic["key"], room=4).status_code == 403


def test_map_facets_count_real_links_and_visible_quotes_independently():
    path, _, log, bucket, api = sample()
    with closing(db.connect(path)) as w:
        w.execute("UPDATE messages SET content='   ' WHERE msg_uid='m:test:2'")
        for oid, uid in ((1, "m:foreign"), (2, "m:test:2"), (3, "m:test:1"), (4, "m:test:1")):
            w.execute("INSERT INTO object_sources(object_id,msg_uid,created_at) VALUES(?,?,?)", (oid, uid, NOW))
        for i in range(18):
            repo.create_object(w, "entity", 2, dict(canonical_name=f"草稿{i}", entity_type="笔记"))
    for name, members in (("首轮校稿", [2, 3, 4]), ("二轮校稿", [2, 4])):
        view_store.save(log, bucket, "", 0, views.normalize(dict(name=name, match={"include": members})))
    first = api().json()
    stats = first["structure"]
    assert first["pages"] == 2 and api(page=2).json()["structure"] == stats
    assert stats["counts"] == dict(all=22, linked=3, overlap=2, sourced=2, missing=20)
    assert stats["pairs"] == 2 and sum(path["count"] for path in stats["paths"]) == 2
    assert stats["pathTotal"] == 2 and all(row["label"] == "属于" for row in stats["paths"])
    # Two topics and the same quotation cannot create an edge between items.
    for lens, expected in (("linked", {1, 2, 3}), ("overlap", {2, 4}), ("sourced", {3, 4})):
        selected = api(lens=lens).json()
        assert {item["oid"] for item in selected["items"]} == expected
        assert selected["total"] == len(expected) and selected["structure"]["counts"] == stats["counts"]
        if lens != "linked":
            assert not selected["links"] and not selected["structure"]["paths"]
    key = next(t["key"] for t in first["catalog"] if t["name"] == "首轮校稿")
    topic = api(topic=key, lens="overlap").json()
    assert topic["structure"]["counts"] == dict(all=3, linked=2, overlap=2, sourced=2, missing=1)
    assert topic["structure"]["pairs"] == 0 and topic["total"] == 2
    assert api(topic=key, lens="overlap", focus=3).status_code == 404
    expanded = api(topic=key, lens="overlap", focus=2).json()
    assert expanded["focus"]["within"] == 0 and expanded["focus"]["neighbors"] == 1
    assert expanded["items"][0]["withinDegree"] == 0
    assert not expanded["items"][1]["within"] and expanded["items"][1]["change"] == "范围外关联"
    assert api(lens="sourced", query="草稿").json()["total"] == 0
    for invalid in ("arbitrary", None, True, []):
        assert api(lens=invalid).status_code == 400
    with closing(db.connect(path)) as w:
        w.execute("UPDATE messages SET content='' WHERE msg_uid='m:test:1'")
    assert api(lens="sourced").json()["total"] == 0


def test_focus_starts_with_in_scope_neighbors_and_preserves_full_counts():
    path, _, log, bucket, api = sample()
    with closing(db.connect(path)) as w:
        for i in range(15):
            last = repo.create_object(w, "entity", 2, dict(canonical_name=f"评注{i}", entity_type="笔记"))
            w.execute("INSERT INTO links(src_object_id,dst_object_id,relation,created_at) VALUES(?,1,'mentions',?)",
                      (last, NOW))
    key = view_store.save(log, bucket, "", 0, views.normalize(dict(name="校读", match={"include": [1, last]})))["key"]
    for page in (1, 2):
        data = api(key=key, focus=1, page=page).json()
        assert data["focus"]["within"] == 1 and data["focus"]["neighbors"] == 17
        assert data["structure"]["pairs"] == 1
        assert data["items"][0]["oid"] == 1 and len(data["items"]) <= 12
        if page == 1:
            assert data["items"][1]["oid"] == last and data["items"][1]["within"]
        else:
            assert all(not i["within"] for i in data["items"][1:])


def test_same_name_chapters_display_only_their_visible_parent():
    path, _, _, _, api = sample()
    with closing(db.connect(path)) as w:
        first = repo.create_object(w, "work", 2, dict(title="第一份文稿", overview="首稿"))
        second = repo.create_object(w, "work", 2, dict(title="第二份文稿", overview="改稿"))
        children = [repo.create_object(w, "chapter", 2, dict(work_object_id=parent, order_no=1,
                    title="第1章（自动分段）", content="待核对的正文")) for parent in (first, second)]
    result = api(query="第1章（自动分段）").json()
    items = {item["oid"]: item for item in result["items"]}
    assert items[children[0]]["parent"] == dict(oid=first, title="第一份文稿", href=f"/bookshelf/{first}")
    assert items[children[1]]["parent"] == dict(oid=second, title="第二份文稿", href=f"/bookshelf/{second}")
    assert items[children[0]]["title"] == items[children[1]]["title"]
    with closing(db.connect(path)) as w:
        w.execute("UPDATE objects SET status='archived' WHERE id=?", (first,))
    result = api(query="第1章（自动分段）")
    assert "第一份文稿" not in result.text
    assert {item["oid"] for item in result.json()["items"]} == {children[1]}


def main():
    tests = [
        (name, fn)
        for name, fn in sorted(globals().items())
        if name.startswith("test_") and callable(fn)
    ]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS " + name)
        except Exception:
            failed += 1
            print("FAIL " + name)
            traceback.print_exc()
    print(f"{len(tests) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
