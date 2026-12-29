"""Synthetic scoped investigation, human submission, evidence and current library."""
from __future__ import annotations

from contextlib import ExitStack
import copy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).parent))
from test_govern_workbench_flow import (
    DONE, MODEL, SCOPE, approval, authorize, launch, manual, repo, sample, scripted, submit, tool,
)
from wxbot_studio.admin.data_views import library, prepare_exploration
from wxbot_studio.curator import task_workbench as wb
from wxbot_studio.curator.manifest import Problem
from wxbot_studio.ontology import classification_registry as registry, classification_rules as rules


def seeds(w):
    def add(name, text, group=3):
        return repo.create_object(w, "entity", group, dict(canonical_name=name, entity_type="资料", summary=text))

    return (add("旧港", "船靠岸后靠北侧的石阶上行，尽头就是哨塔。"),
            add("旧港之夜", "本周四开始连载，封面印有海港剪影。"),
            add("哨塔", "旧港码头北边的瞭望设施，退潮可通行。"),
            add("北岸", "记录里只留下一行署名。"),
            add("群外地点", "其他群的资料", 4))


def classify(a, b, c, d):
    return tool("propose_semantic_classification", definition=dict(
        name="步行路线", definition="核对实际可通行的位置", include_when="提供地点之间的走法",
        exclude_when="书名中出现地名", positive_examples=["下船后怎样走"], negative_examples=["哪天开始连载"]),
        decisions=[
            dict(object_id=a, verdict="include", reason="描述了上岸后的方向和终点", quote="靠北侧的石阶上行"),
            dict(object_id=b, verdict="exclude", reason="只有连载信息", quote="本周四开始连载"),
            dict(object_id=c, verdict="include", reason="指出退潮的通行条件", quote="退潮可通行"),
            dict(object_id=d, verdict="defer", reason="还不知道具体地点", quote="只留下一行署名"),
        ], rationale="按通行信息组织资料")


def link(a, c):
    return tool("propose_relation", mode="add", src_object_id=a, dst_object_id=c, relation="related_to",
                predicate="沿石阶通往", src_quote="尽头就是哨塔", dst_quote="旧港码头北边的瞭望设施",
                note="退潮时可以走过去", rationale="两端记载的路线相符")


REQUEST = dict(SCOPE, mode="catalog", model=MODEL, task="逐条核对步行路线与联系", depth="extended",
               acceptance={"semantic": 1, "relation": 1})


class SemanticFlow(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.cfg, self.w = stack.enter_context(sample())
        self.scope = authorize(self.w, 2, 3)
        *self.ids, self.outside = seeds(self.w)
        self.a, self.b, self.c, self.d = self.ids
        self.args = classify(*self.ids)["arguments"]
        self.edge = link(self.a, self.c)["arguments"]
        self.read = tool("inspect_many", ids=self.ids)
        self.first = classify(*self.ids)

    def bench(self, ids=()):
        b = wb.Workbench(self.w, None, self.scope, allowed_uids=set(), task_id="synthetic")
        for oid in ids:
            version = self.w.execute("SELECT version FROM objects WHERE id=?", (oid,)).fetchone()[0]
            b.observe_object(oid, version)
        return b

    def service(self, *actions, **extra):
        llm = scripted(*actions, DONE)
        service = manual.Manual(self.cfg, llm=llm, spawn=lambda fn: fn())
        job = launch(service, dict(REQUEST, **extra))
        self.assertEqual(job["status"], "completed", (job.get("summary"), job.get("error")))
        return service, job

    def approve(self, worker, job, index=0):
        item = job["work_items"][index]
        receipt = submit(worker, job, item)
        self.assertEqual(receipt["review_status"], "pending")
        self.assertEqual(receipt, submit(worker, job, item))
        result = approval.approve(self.w, receipt["proposal_id"], actor_id="fixture", allowed_scope_ids=[1, 2, 3])
        self.assertTrue(result.ok, result)
        return result.detail

    def publish(self):
        return self.approve(*self.service(self.read, self.first, acceptance={"semantic":1}))["class_id"]

    def browse(self, **options):
        return library(self.w, self.scope, [], options)

    def test_agent_work_preview_and_separate_human_approvals(self):
        before = self.w.total_changes
        worker, job = self.service(tool("read_classification_queue"), tool("read_neighborhood", object_id=self.a),
                                   self.read, self.first, link(self.a, self.c))
        self.assertEqual(job["acceptance_result"]["status"], "met")
        self.assertEqual(self.w.total_changes, before)
        self.assertEqual(self.browse()["topics"], [])
        self.assertFalse(self.w.execute("SELECT 1 FROM proposals").fetchone())
        self.assertFalse(self.w.execute("SELECT 1 FROM links").fetchone())
        self.assertEqual(len(job["work_items"]), 2)
        item, relation = job["work_items"]
        self.assertEqual(item["semantic"]["changed"], self.ids)
        self.assertEqual(item["evidence_count"], 0)
        self.assertNotIn("payload", item)
        self.assertIn("沿石阶通往", relation["title"])
        for entry in job["work_items"]:
            result = worker.request("work_preview", dict(SCOPE, id=job["id"], item_id=entry["id"]))
            self.assertEqual(result["sibling_conflicts"][0]["object_ids"], [self.a, self.c])
            if entry is item:
                self.assertEqual(result["preview"]["semantic_review"]["decisions"][0]["quote"], "靠北侧的石阶上行")
            else:
                self.assertEqual(len(result["preview"]["quotes"]), 2)
        topic = "class:" + str(self.approve(worker, job)["class_id"])
        info = self.browse(topic=topic, focus=self.a)
        self.assertEqual(info["total"], 2)
        self.assertEqual(info["detail"]["judgments"][0]["quote"], "靠北侧的石阶上行")
        self.assertNotIn("digest", json.dumps(info))
        self.assertEqual(self.browse(topic=topic, bucket="excluded")["items"][0]["id"], self.b)
        self.assertEqual(self.browse(topic=topic, bucket="defer")["items"][0]["id"], self.d)
        self.approve(worker, job, 1)
        changed = self.browse(topic=topic, bucket="changed", focus=self.a)
        self.assertEqual(changed["total"], 2)
        self.assertEqual(changed["detail"]["relations"][0]["labels"], ["沿石阶通往"])
        from wxbot_studio.admin import data_wiki
        visible = data_wiki.object_links(self.w, self.a)[0]
        self.assertEqual(visible["relation_label"], "沿石阶通往")
        self.assertEqual(visible["note"], "退潮时可以走过去")
        self.assertTrue(changed["detail"]["judgments"][0]["stale"])
        self.assertEqual(changed["detail"]["judgments"][0]["quote"], "")
        self.assertEqual(self.browse(topic=topic)["total"], 0)
        read = self.bench().read("read_neighborhood", dict(object_id=self.c, lane="linked"))
        support = read["items"][0]["links"][0]
        self.assertEqual((support["src_object_id"], support["dst_object_id"]), (self.a, self.c))
        self.assertEqual(support["predicate"], "沿石阶通往")

    def test_read_before_deciding_with_full_scope_and_real_spans(self):
        b = self.bench()
        before = self.w.total_changes
        self.assertEqual(b.read("read_neighborhood", dict(object_id=self.a, limit=1))["next_offset"], 1)
        output = b.read("read_classification_queue", {})
        self.assertEqual(output["counts"], {"unseen": 4})
        self.assertNotIn("群外", str(output))
        self.assertFalse(b.reads)
        with self.assertRaisesRegex(Problem, "完整读取"):
            b.prepare("propose_semantic_classification", self.args)
        with self.assertRaisesRegex(Problem, "完整读取"):
            self.bench([self.a]).prepare("propose_relation", self.edge)
        b = self.bench(self.ids)
        for override in (dict(object_id=self.outside), dict(verdict="guess"), dict(quote="想当然的评论"),
                         dict(quote="旧港"), dict(field="title"), dict(version=5), dict(reason=""), dict(offset=0)):
            args = copy.deepcopy(self.args)
            args["decisions"][0].update(override)
            with self.subTest(override=override), self.assertRaises(Problem):
                b.prepare("propose_semantic_classification", args)
        for argument in (dict(src_quote="正文不存在"), dict(src_quote="旧港", dst_quote="哨塔", dst_object_id=self.d),
                         dict(dst_object_id=self.outside), dict(evidence_msg_uids=["m1"]), dict(scope=3)):
            with self.subTest(argument=argument), self.assertRaises(Problem):
                b.prepare("propose_relation", dict(self.edge, **argument))
        item = b.prepare("propose_semantic_classification", self.args)
        definition = item["payload"]["definition"]
        self.assertNotIn("靠北侧", json.dumps(definition, ensure_ascii=False))
        self.assertEqual(definition["match"]["include_refs"], [dict(object_id=i, version=1) for i in (self.a, self.c)])
        with self.assertRaises(Problem):
            b.prepare("propose_classification", dict(definition=definition, rationale="不可绕过完整阅读"))
        for extra in (dict(any=["旧港"]), dict(include_refs=[]), dict(exclude_ids=[1])):
            with self.assertRaises(rules.ClassificationError):
                rules.normalize_definition(dict(definition, match=dict(definition["match"], **extra)))
        self.assertEqual(self.w.total_changes, before)
        self.w.execute("UPDATE entities SET summary='资料已变更' WHERE object_id=?", (self.a,))
        with self.assertRaises(Problem):
            b.restore(item)
        with self.assertRaises(Problem):
            b.prepare("propose_relation", self.edge)

    def test_versioned_updates_and_queue_do_not_autoclassify(self):
        cid = self.publish()
        topic = f"class:{cid}"
        new = repo.create_object(self.w, "entity", 3, dict(canonical_name="海滨步行路线", entity_type="资料",
                                                           summary="从山上小径通往沙滩。"))
        page = self.browse(topic=topic, bucket="unseen")
        self.assertEqual([r["id"] for r in page["items"]], [new])
        result = self.bench().read("read_classification_queue", dict(class_id=cid))
        self.assertEqual([r["id"] for r in result["items"]], [self.d, new])
        self.assertEqual(prepare_exploration(self.w, self.scope, dict(ids=[new], class_id=cid))["topic"]["name"],
                         "步行路线")
        for bad in ([self.outside], [new, new], [True], ["1"], [2**64]):
            with self.assertRaises(Problem):
                prepare_exploration(self.w, self.scope, {"ids": bad})
        item = dict(object_id=new, verdict="include", quote="小径通往沙滩", reason="给出路径与去向")
        revise = tool("propose_semantic_classification", target_class_id=cid, observed_version=1, decisions=[item],
                      rationale="补充此前未登记的新路径")
        service, job = self.service(tool("read_classifications", class_id=cid), tool("inspect", id=new), revise,
                                    acceptance={"semantic":1})
        self.assertEqual(job["work_items"][0]["semantic"]["changed"], [new])
        self.assertEqual(self.approve(service, job)["version"], 2)
        self.assertEqual(self.browse(topic=topic)["total"], 3)
        self.assertEqual(self.browse(topic=topic, bucket="unseen")["total"], 0)
        self.assertEqual(self.browse(topic=topic, bucket="defer")["total"], 1)

    def test_connect_and_disconnect_existing_classes_without_inheriting_members(self):
        left = self.publish()
        other = copy.deepcopy(self.first)
        other["arguments"]["definition"]["name"] = "港口走法"
        other["arguments"]["decisions"] = other["arguments"]["decisions"][:1]
        right = self.approve(*self.service(self.read, other, acceptance={}))["class_id"]
        connection = tool("propose_class_connection", mode="set", class_id=right, target_class_id=left,
                          predicate="细分自", rationale="直接关联码头的路线是步行路线的专门子集")
        for mode in ("set", "remove"):
            connection["arguments"]["mode"] = mode
            worker, job = self.service(tool("read_classifications", class_id=right),
                                       tool("read_classifications", class_id=left), connection, acceptance={})
            self.approve(worker, job)
            for cid in (right, left):
                info = self.browse(topic=f"class:{cid}")
                self.assertEqual(info["total"], 1 if cid==right else 2)
                links = info["context"]["connections"]
                if mode == "set":
                    self.assertEqual(links[0]["source"], f"class:{right}")
                    self.assertEqual(links[0]["target"], f"class:{left}")
                    self.assertEqual(links[0]["predicate"], "细分自")
                else:
                    self.assertFalse(links)
        with self.assertRaises(Problem):
            self.browse(topic=f"class:{left}", bucket="excluded", intersection=f"class:{right}")
        with self.assertRaises(Problem):
            self.browse(bucket="unseen")

    def test_bad_quote_can_be_repaired_in_place_but_expired_endpoints_cannot(self):
        wrong = copy.deepcopy(self.first)
        wrong["arguments"]["decisions"][1]["quote"] = "改写而非引文"
        worker, job = self.service(self.read, wrong, self.first, link(self.a, self.c))
        self.assertEqual(job["acceptance_result"]["status"], "met")
        self.assertTrue(any("引文" in row["summary"] for row in job["events"] if row["status"] == "error"))
        self.approve(worker, job, 1)
        with self.assertRaises(Problem) as err:
            submit(worker, job, job["work_items"][0])
        self.assertEqual(err.exception.status, 409)
        self.assertEqual(self.browse()["topics"], [])

    def test_counts_do_not_substitute_for_coverage_of_operator_selection(self):
        anchors = dict(kind="semantic", items=[dict(id=i, version=1) for i in self.ids],
                       class_id=None, class_version=None)
        partial = copy.deepcopy(self.first)
        partial["arguments"]["decisions"] = partial["arguments"]["decisions"][:2]
        _, job = self.service(self.read, partial, acceptance={"semantic":1}, exploration=anchors)
        self.assertEqual(job["acceptance_result"]["status"], "unmet")
        self.assertEqual([r["missing"] for r in job["acceptance_result"]["rows"]], [0,2])
        _, job = self.service(self.read, self.first, acceptance={"semantic":1}, exploration=anchors)
        self.assertEqual(job["acceptance_result"]["status"], "met")
        other = dict(anchors, kind="relation", items=[dict(id=self.d, version=1)])
        _, job = self.service(self.read, link(self.a,self.c), acceptance={"relation":1}, exploration=other)
        self.assertEqual(job["acceptance_result"]["status"], "unmet")

    def test_plain_boundary_lines_and_recoverable_missing_fields(self):
        first = copy.deepcopy(self.first)
        first["arguments"]["definition"]["include_when"] = ["明确起点", "有可到达的终点"]
        broken = copy.deepcopy(first)
        broken["arguments"].pop("rationale")
        wrong = copy.deepcopy(first)
        wrong["arguments"]["definition"]["include_when"] = [dict(any=["港"])]
        worker, job = self.service(self.read, wrong, broken, first, acceptance={"semantic":1})
        self.assertEqual(job["acceptance_result"]["status"], "met")
        errors = [e for e in job["events"] if e["kind"] == "tool" and e["status"] == "error"]
        self.assertEqual(len(errors), 2)
        self.assertIn("rationale", errors[-1]["summary"])
        self.assertEqual(len(job["work_items"]), 1)
        item = job["work_items"][0]
        check = worker.request("work_preview", dict(SCOPE, id=job["id"], item_id=item["id"]))
        self.assertEqual(check["preview"]["definition"]["include_when"], "明确起点\n有可到达的终点")
        self.assertIn("所需工作稿已齐", str(worker.llm.messages[-1]))

    def test_handoff_version_conflict_and_preview_cannot_switch_selection(self):
        service = manual.Manual(self.cfg, llm=scripted(DONE), spawn=lambda fn: self.fail("invalid start"))
        anchors = dict(kind="semantic", items=[dict(id=self.a, version=1)], class_id=None, class_version=None)
        args = dict(REQUEST, exploration=anchors)
        result = service.request("preview", args)
        self.assertEqual(result["exploration"]["items"][0]["title"], "旧港")
        for bad in (dict(anchors, items=[dict(id=self.c, version=1)]),
                    dict(anchors, items=[dict(id=self.outside, version=1)]),
                    dict(anchors, items=[dict(id=self.a, version=False)]),
                    dict(anchors, items=[dict(id=self.a, title="来自地址的文字", version=1)]),
                    dict(anchors, class_id=999, class_version=1), dict(anchors, kind="relation")):
            with self.subTest(bad=bad), self.assertRaises(Problem):
                service.request("start", dict(args, exploration=bad, token=result["token"], consent=True))
        with self.assertRaises(Problem):
            service.request("preview", dict(args, catalog_sources=True))
        self.w.execute("UPDATE objects SET version=version+1 WHERE id=?", (self.a,))
        with self.assertRaises(Problem) as caught:
            service.request("start", dict(args, token=result["token"], consent=True))
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(service.llm.calls, 0)


if __name__ == "__main__":
    unittest.main()
