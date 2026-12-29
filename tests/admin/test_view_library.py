"""Single-scope library projections use actual view heads, formal rules, links and source receipts."""

from __future__ import annotations

import sys
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_atlas import NOW, authorize, db, proposal, repo, sample, view_store, views
from wxbot_studio.admin import data_atlas
from wxbot_studio.ontology import approval, classification_registry as registry


class Library(unittest.TestCase):
    def setUp(self):
        self.path, self.client, self.log, self.bucket, self.map = sample()
        self.headers = {"origin": "http://127.0.0.1:8889",
                        "x-csrf-token": self.client.cookies.get("wxbot_admin_csrf")}

    def api(self, action="library", **values):
        return self.client.post("/api/views/" + action,
                                json=dict(dict(account=3, room=2), **values), headers=self.headers)

    def query(self, **values):
        response = self.api(**values)
        self.assertEqual(response.status_code, 200, response.text[:300])
        return response.json()

    def save(self, name, match, **extra):
        config = views.normalize(dict(name=name, match=match, **extra))
        return view_store.save(self.log, self.bucket, "", 0, config)["key"]

    def propose(self, w, match, cid=None):
        definition = dict(name="航海资料", definition="可供航海设定复查的条目",
                          positive_examples=["哪些故事写到航海"], negative_examples=["今晚谁值班"],
                          match=match)
        kwargs = dict(account_scope_id=3, group_scope_id=2, definition=definition,
                      target_class_id=cid, expected_head=int(cid is not None))
        scope = authorize(w, 3, 2)
        preview = registry.publication_preview(w, scope, **kwargs)
        return registry.submit_publish(
            w, scope, **kwargs, preview_token=preview["preview_token"], actor_id="tester",
            rationale="按群内设定核对航海资料", review=dict(
                confirmed=True, positive_example="哪些资料介绍航线", negative_example="今晚谁值班"
            )
        )["proposal_id"]

    def approve(self, w, proposal_id):
        result = approval.approve(w, proposal_id, allowed_scope_ids=[1, 2, 3], actor_id="tester")
        self.assertEqual(result.outcome, "success")
        return result.detail["class_id"]

    def test_scope_filters_auth_and_no_initial_write(self):
        self.assertEqual(self.client.post("/api/views/library", json={"account": 3, "room": 2}).status_code, 403)
        for invalid in (dict(page=False), dict(page=0), dict(query=2), dict(topic=True), dict(focus=True),
                        dict(focus=-1), dict(focus=2**53), dict(query="x"*201)):
            self.assertEqual(self.api(**invalid).status_code, 400)
        self.assertEqual(self.api(room=4).status_code, 403)
        self.assertEqual(self.api(topic="view:missing").status_code, 404)
        self.assertEqual(self.api(focus=5).status_code, 404)
        self.assertEqual(self.api(focus=5).json(), self.api(focus=12345).json())
        data = self.query(query="", topic="", focus=None)
        self.assertEqual(data["total"], 4)
        self.assertEqual(data["all_count"], 4)
        self.assertEqual(data["overlaps"], [])
        self.assertIsNone(data["detail"])
        self.assertEqual(data["revision"], self.api("revision").json()["revision"])
        self.assertNotIn("外群词条", str(data))
        self.assertNotIn("全部可见知识", str(data["topics"]))
        self.assertFalse(self.log.path.exists())
        with closing(db.connect(self.path)) as w:
            w.execute("UPDATE objects SET status='archived' WHERE id=1")
        self.assertEqual(self.query()["total"], 1)
        self.assertEqual(self.api(focus=2).status_code, 404)
        with closing(db.connect(self.path)) as w:
            w.execute("UPDATE account_groups SET state='inactive'")
        self.assertEqual(self.api().status_code, 403)

    def test_overlap_is_not_an_edge_and_details_count_only_authorized_sources(self):
        first = self.save("共同主题", dict(include=[1, 4]))
        second = self.save("人物讨论", dict(kinds=["entity"]), description="本群人物资料")
        proposal(self.log, self.bucket, view={"name": "试分尚未生效", "match": {"include": [4]}})
        with closing(db.connect(self.path)) as w:
            shared = repo.create_object(w, "member", 1, dict(display_name="海员", profile_summary="隐藏简介"))
            w.execute("INSERT INTO object_sources(object_id,msg_uid,created_at) VALUES(?,?,?)",
                      (shared, "m:test:0", NOW))
            for uid, role in [("m:test:0","origin"), ("m:test:0","evidence"), ("m:foreign","origin")]:
                w.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(4,?,?,?)",
                          (uid, role, NOW))
        data = self.query(focus=4)
        row = next(r for r in data["items"] if r["id"] == 4)
        self.assertNotIn("sources", row)
        self.assertNotIn("试分尚未生效", str(data))
        self.assertNotIn("另群成员", str(data))
        self.assertNotIn("无权显示", str(data))
        self.assertNotIn("隐藏简介", str(data))
        self.assertEqual(row["topics"], ["view:" + first, "view:" + second])
        self.assertEqual(row["relation_count"], 0)
        self.assertEqual(data["detail"]["relations"], [])
        self.assertEqual(row["source_count"], 1)
        self.assertEqual(len(data["detail"]["sources"]), 1)
        self.assertEqual(data["detail"]["source_href"], "#library-sources")
        self.assertEqual(self.query(focus=shared)["detail"]["source_count"], 0)
        self.assertEqual(self.query(focus=1)["detail"]["relation_count"], 2)
        self.assertEqual(self.query(focus=2)["detail"]["relations"][0]["direction"], "out")
        self.assertEqual(self.query(focus=1)["detail"]["relations"][0]["direction"], "in")
        view_store.archive(self.log, self.bucket, first, 1)
        current = self.query(focus=4)
        self.assertNotEqual(data["revision"], current["revision"])
        self.assertEqual(current["detail"]["topics"], ["view:" + second])
        self.assertEqual(self.api(topic="view:" + first).status_code, 404)

    def test_live_formal_heads_and_followers_across_publish_update_and_retire(self):
        initial = self.query()
        with closing(db.connect(self.path)) as w:
            pending = self.propose(w, {"kinds": ["work"]})
            self.assertNotIn("航海资料", str(self.query()))
            cid = self.approve(w, pending)
        published = self.query()
        self.assertNotEqual(published["revision"], initial["revision"])
        official = f"class:{cid}"
        key = self.save("跟随正式分类", {"kinds": ["chapter"]},
                        membership_source={"kind": "published_class", "class_id": cid})
        data = self.query(topic=official, focus=1)
        self.assertFalse(data["classification_search_enabled"])
        self.assertEqual([i["id"] for i in data["items"]], [1])
        self.assertEqual(set(data["detail"]["topics"]), {"view:works", "view:" + key, official})
        self.assertEqual(data["overlaps"], [dict(key="view:works", count=1)])
        self.assertEqual(self.query(topic="view:" + key)["overlaps"], data["overlaps"])
        search = self.query(topic="view:works", query="没有这样的资料")
        self.assertEqual((search["total"], search["all_count"]), (0, 4))
        self.assertEqual(search["overlaps"], [dict(key=official, count=1)])
        self.assertEqual(self.map(key=key).json()["total"], 1)
        self.assertEqual(self.api("read", key=key, query="示例").json()["total"], 1)
        self.assertEqual(self.api("read", key=key).json()["follow_head"], dict(name="航海资料", version=1))
        config = dict(name="跟随正式分类", match={"kinds": ["chapter"]},
                      membership_source={"kind": "published_class", "class_id": cid})

        def trial(w):
            return {r["id"] for r in views.trial_members(w, authorize(w, 3, 2), [config])[0]}

        self.assertEqual(self.query(topic="view:" + key)["total"], 1)
        with closing(db.connect(self.path)) as w:
            self.assertEqual(trial(w), {1})
            self.approve(w, self.propose(w, {"kinds": ["chapter"]}, cid))
            self.assertEqual(trial(w), {2, 3})
        changed = self.query(topic=official)
        self.assertNotEqual(changed["revision"], data["revision"])
        self.assertEqual(changed["revision"], self.api("catalog", watch=True).json()["revision"])
        self.assertEqual({i["id"] for i in changed["items"]}, {2, 3})
        self.assertEqual(next(t["version"] for t in changed["topics"] if t["key"] == official), 2)
        self.assertEqual(self.query(topic="view:" + key)["total"], 2)
        self.assertEqual(self.map(key=key).json()["total"], 2)
        with closing(db.connect(self.path)) as w:
            scope = authorize(w, 3, 2)
            kwargs = dict(account_scope_id=3, group_scope_id=2, class_id=cid, expected_head=2)
            preview = registry.retire_preview(w, scope, **kwargs)
            request = registry.submit_retire(w, scope, **kwargs, preview_token=preview["preview_token"],
                                             rationale="暂停设定归类")
            self.approve(w, request["proposal_id"])
            self.assertEqual(trial(w), set())
        self.assertNotIn("航海资料", str(self.query()))
        self.assertNotIn("跟随正式分类", str(self.query()))
        self.assertEqual(self.api(topic=official).status_code, 404)
        self.assertEqual(self.map(key=key).status_code, 404)
        self.assertNotIn("跟随正式分类", self.map().text)

    def test_overlap_ranks_by_distinct_object_count_then_stable_key(self):
        main = self.save("人物与章节", dict(include=[2,3,4]))
        others = sorted("view:" + self.save(f"资料{n}", dict(include=[3])) for n in range(9))
        high = self.save("全部章节", dict(kinds=["chapter"]))
        data = self.query(topic="view:" + main)
        self.assertEqual(data["overlaps"], [dict(key="view:" + high, count=2)] +
                         [dict(key=key, count=1) for key in others[:7]])

    def test_manual_class_reference_requires_current_version_and_never_crosses_group(self):
        with closing(db.connect(self.path)) as w:
            cid = self.approve(w, self.propose(w, {"include_refs": [{"object_id": 4, "version": 1}]}))
            w.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,updated_at) VALUES(3,4,?)",
                      (NOW,))
        key = f"class:{cid}"
        self.assertEqual(self.query(topic=key)["total"], 1)
        self.assertEqual(self.api(room=4, topic=key).status_code, 404)
        self.assertNotIn("航海资料", str(self.query(room=4)))
        with closing(db.connect(self.path)) as w:
            w.execute("UPDATE objects SET version=version+1 WHERE id=4")
        self.assertEqual(self.query(topic=key)["total"], 0)
        self.assertNotIn(key, self.query(focus=4)["detail"]["topics"])

    def test_large_catalogue_class_matches_beyond_preview_without_loading_detail_rows(self):
        with closing(db.connect(self.path)) as w:
            cid = self.approve(w, self.propose(w, {"kinds": ["entity"]}))
            with repo.transaction(w):
                w.executemany("INSERT INTO objects(id,object_type,scope_id,created_at,updated_at)"
                              " VALUES(?,'entity',2,?,?)", ((i, NOW, NOW) for i in range(6, 5010)))
                w.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type)"
                          " SELECT id,2,'远航编号'||id,'地点' FROM objects WHERE id>=6")
        for name in ("图册", "清单"):
            self.save(name, {}, membership_source=dict(kind="published_class", class_id=cid))
        with (patch.object(registry, "candidate_metadata", wraps=registry.candidate_metadata) as scan,
              patch.object(data_atlas, "_sources", side_effect=AssertionError("no detail selected"))):
            result = self.query(topic=f"class:{cid}")
            self.assertEqual(scan.call_count, 1)
        self.assertFalse(result["classification_truncated"])
        self.assertEqual(result["total"], 5005)
        self.assertEqual(result["items"][0]["id"], 5009)
        self.assertEqual(len(result["items"][0]["topics"]), 3)
        self.assertEqual(len(result["items"]), 20)

    def test_pages_relation_limits_and_no_full_body_in_list(self):
        with closing(db.connect(self.path)) as w:
            for n in range(29):
                oid = repo.create_object(w, "entity", 2, dict(canonical_name=f"航标{n}", entity_type="地点"))
                w.execute("INSERT INTO links(src_object_id,dst_object_id,relation,created_at)"
                          " VALUES(?,1,'appears_in',?)", (oid, NOW))
            w.execute("UPDATE chapters SET content=? WHERE object_id=2", ("页" * 120000 + "全篇末尾",))
            for n in range(6):
                uid = f"trail-{n}"
                w.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_name,content,ts_ms,created_at)"
                          " VALUES(?,2,'海员',?,?,?)", (uid, "长原话"*300, 1000+n, NOW))
                w.execute("INSERT INTO object_sources(object_id,msg_uid,created_at) VALUES(1,?,?)", (uid, NOW))
        key = self.save("航标", dict(any=["航标"]))
        with patch.object(views, "_catalogue", wraps=views._catalogue) as scan:
            data = self.query(page=2, query="航标", topic="view:" + key, focus=1)
            self.assertEqual(scan.call_count, 1)
        self.assertEqual((data["total"], data["page"], data["pages"], len(data["items"])), (29, 2, 2, 9))
        detail = data["detail"]
        self.assertEqual(detail["relation_count"], 31)
        self.assertTrue(detail["relations_truncated"])
        self.assertEqual(len(detail["relations"]), 10)
        self.assertEqual(detail["source_count"], 6)
        self.assertTrue(detail["sources_truncated"])
        self.assertEqual(len(detail["sources"]), 4)
        self.assertEqual(len(detail["sources"][0]["text"]), 320)
        self.assertEqual({r["id"] for r in self.query(query="全篇末尾")["items"]}, {1, 2})
        self.assertNotIn("全篇末尾", str(self.query()))
        with patch.object(data_atlas, "MAX_EDGES", 3):
            self.assertTrue(self.query()["relations_truncated"])


if __name__ == "__main__":
    unittest.main()
