"""Task-owned analysis inputs, built only from successful server-side reads/trials.

Handles contain no source text. A model can select a handle, never supply its
expected sources, sample text, operations, or retrieval ranks. Instances live in
the existing investigation and are rebuilt by verified operation replay.
"""
from __future__ import annotations

import copy
from collections.abc import Mapping

from ..ontology import repo, reorganization as rz
from . import manifest, task_reorganization
from .programs import canonical_json, sha256_text
from .workspace import binding

ANALYSIS_PROGRAMS = ("provenance.reconcile", "rules.trial", "changeset.verify", "retrieval.compare")
MAX_HANDLES = 64


def _error(code, message):
    from .program_inputs import ProgramInputError
    raise ProgramInputError(code, message)


class AnalysisContext:
    def __init__(self, world, index, scope, *, recheck=None):
        self.world, self.index, self.scope = world, index, scope
        self.recheck = recheck
        self.identity = binding(world, scope)
        self.objects = {}
        self._entries = {}

    def _guard(self):
        try:
            active = manifest.authorize(self.world, self.scope.account_scope_id, self.scope.group_scope_id)
        except manifest.Problem:
            _error("analysis_scope_denied", "分析材料的账号与群已失效。")
        if active != self.scope or binding(self.world, self.scope) != self.identity:
            _error("analysis_scope_denied", "分析材料的账号与群已失效。")
        if self.recheck is not None and self.recheck() is not True:
            _error("analysis_scope_denied", "分析材料授权已失效。")

    def _object(self, oid, version=None):
        obj = repo.get_object(self.world, oid, allow_archived=True)
        if not obj or obj["scope_id"] not in self.scope.readable_ids() or obj["status"] != "active":
            _error("analysis_scope_denied", "分析对象不再可见或已失效。")
        if version is not None and obj["version"] != version:
            _error("analysis_version_changed", "已读对象版本变化，请重新核对。")
        return obj

    def _sources(self, oid, version):
        rows = self.world.execute(
            "SELECT s.*,m.group_scope_id,m.content,m.ts_ms,m.sender_wxid,m.msg_type "
            "FROM object_sources s LEFT JOIN messages m ON m.msg_uid=s.msg_uid "
            "WHERE s.object_id=? ORDER BY s.msg_uid,s.source_role", (oid,)).fetchall()
        if len(rows) > 500:
            _error("analysis_too_large", "来源过多，不能形成完整有界对账输入。")
        result = []
        for row in rows:
            row = dict(row)
            if row["group_scope_id"] != self.scope.group_scope_id:
                _error("analysis_scope_denied", "来源缺失或超出本群授权。")
            # Raw UIDs and original text are never copied into a public receipt.
            result.append({"target_id": oid, "source_uid": sha256_text(row["msg_uid"]),
                           "version": version, "role": row["source_role"],
                           "stamp": sha256_text(canonical_json(row))})
        return result

    def _register(self, program, source, build, *, summary, label_source="server_baseline", limitations):
        self._guard()
        source = copy.deepcopy(source)
        ref = "a:" + sha256_text(canonical_json([program, self.scope.account_scope_id, self.scope.group_scope_id, source]))[7:]
        if ref not in self._entries and len(self._entries) >= MAX_HANDLES:
            _error("analysis_too_large", "本批分析材料已达上限。")
        self._entries[ref] = {"program": program, "source": source, "build": build,
                              "label_source": label_source, "limitations": limitations}
        return {"ref": ref, "program": program, "summary": summary,
                "label_source": label_source, "limitations": limitations}

    def observe_object(self, detail):
        """Called only after an actual complete inspect; source baseline is read now."""
        self._guard()
        if not isinstance(detail, Mapping) or detail.get("truncated") is not False:
            return []
        oid, version = detail.get("id"), detail.get("version")
        if type(oid) is not int or type(version) is not int or detail.get("kind") == "member":
            return []
        obj = self._object(oid, version)
        snapshot = copy.deepcopy(dict(detail))
        from .inventory import Inventory
        catalogue = Inventory(self.world, self.scope).inspect(oid)
        spec = repo.FIELD_SPECS.get(detail.get("kind"))
        full_fields = ({key: str(obj[key]) if obj.get(key) is not None else ""
                        for key in (*spec["required"], *spec["optional"])} if spec else None)
        complete = snapshot.get("fields") == full_fields if full_fields is not None else False
        if not complete and (snapshot.get("fields") != catalogue["fields"] or catalogue["truncated"]):
            return []
        self.objects[oid] = {"detail": snapshot, "object": copy.deepcopy(obj), "catalogue": catalogue}
        # Global/account knowledge can be inspected but does not grant its chat sources.
        if obj["scope_id"] != self.scope.group_scope_id:
            return []
        baseline = self._sources(oid, version)
        def build():
            self._object(oid, version)
            return {"expected": copy.deepcopy(baseline), "observed": self._sources(oid, version)}
        return [self._register("provenance.reconcile", {"object": obj, "sources": baseline}, build,
            summary="对照本次完整读取时的来源基线与当前来源行。",
            limitations="差异仅是来源对账线索，不裁定事实正确性。")]

    def _checked_sample(self, oid, old=None):
        old = self.objects.get(oid) if old is None else old
        if old is None:
            _error("analysis_object_unread", "规则样本必须在本任务完整 inspect。")
        now = self._object(oid, old["detail"]["version"])
        if now != old["object"]:
            _error("analysis_version_changed", "已读样本内容发生变化。")
        detail = old["detail"]
        from .inventory import Inventory
        if Inventory(self.world, self.scope).inspect(oid) != old["catalogue"]:
            _error("analysis_version_changed", "已读样本的名称、别名或可见上下文已变化。")
        return "\n".join([detail.get("name", ""), detail.get("domain", ""),
                          *detail.get("aliases", []), *detail.get("fields", {}).values()])

    def observe_rule_trial(self, arguments, outcome, *, operator_samples=()):
        self._guard()
        match = arguments.get("match", {})
        if (not isinstance(match, Mapping) or any(v for k, v in match.items() if k not in ("any", "all", "none"))
                or outcome.get("truncated") or not outcome.get("tests")):
            return []
        rules = [{"name": "task-rule", **{key: copy.deepcopy(match.get(key, [])) for key in ("any", "all", "none")}}]
        tests = copy.deepcopy(outcome["tests"])
        if any(t.get("manual") or type(t.get("expected")) is not bool or t.get("id") not in self.objects for t in tests):
            return []
        operator = {r["id"]: r["expected"] for r in operator_samples}
        origins = {"operator" if t["id"] in operator and operator[t["id"]] is t["expected"] else "model_proposed" for t in tests}
        label_source = next(iter(origins)) if len(origins) == 1 else "mixed"
        bound_samples = {t["id"]: copy.deepcopy(self.objects[t["id"]]) for t in tests}
        def build():
            return {"rules": copy.deepcopy(rules), "samples": [{"id": "o:" + str(t["id"]),
                "text": self._checked_sample(t["id"], bound_samples[t["id"]]), "expected": t["expected"]} for t in tests]}
        data = build()
        return [self._register("rules.trial", {"input": data, "labels": label_source}, build,
            summary="对已读样本运行有界的 any/all/none 文本规则。", label_source=label_source,
            limitations="这是文本子串规则，不等于正式分类完整语义；模型拟定标签不是独立质量验收。")]

    def observe_retrieval_trial(self, arguments, outcome):
        self._guard()
        if outcome.get("status") not in ("ok", "warning") or not outcome.get("assisted"):
            return []
        target = outcome.get("target")
        if target != arguments.get("target") or target not in self.objects:
            return []
        cases = []
        bound_objects = {}
        questions = []
        for case in outcome.get("cases", []):
            if not case.get("positive"):
                continue  # No qualified non-empty relevant set for negative questions.
            if case.get("text") not in arguments.get("positives", []):
                return []
            row = {"id": "q:" + str(len(cases) + 1), "relevant": ["o:" + str(target)]}
            for side, key in (("baseline", "baseline"), ("candidate", "assisted")):
                actual = case.get(key)
                if not isinstance(actual, Mapping) or not isinstance(actual.get("first"), list):
                    return []
                ranked = []
                for hit in actual["first"]:
                    oid = hit.get("id")
                    if type(oid) is not int:
                        return []
                    obj = self._object(oid)
                    bound_objects[oid] = copy.deepcopy(obj)
                    ranked.append("o:" + str(oid))
                row[side] = ranked
            cases.append(row)
            questions.append({"text": case["text"], "context": case.get("context", "")})
        if not cases:
            return []
        target_obj = self._object(target, outcome.get("version"))
        bound_objects[target] = copy.deepcopy(target_obj)
        data = {"cases": cases}
        def build():
            for oid, obj in bound_objects.items():
                if self._object(oid, obj["version"]) != obj:
                    _error("analysis_version_changed", "实际试查绑定的知识已变化。")
            return copy.deepcopy(data)
        return [self._register("retrieval.compare", {"data": data, "questions": questions, "objects": bound_objects}, build,
            summary="比较本次实际检索与视图辅助的前序列；正例相关集合为指定目标。", label_source="model_proposed",
            limitations="问法及目标相关性由模型提出，仅比较本次前12个入选对象，不代表真实回答质量；反例因缺相关集合不计分。")]

    def observe_work_item(self, item):
        self._guard()
        if item.get("kind") != "reorganization":
            return []
        from .task_workbench import _validate
        _validate(self.world, self.scope, item)
        candidate = copy.deepcopy(item["payload"])
        plan = candidate["payload"]["plan"]
        ops = plan["operations"]
        # This program has no source/alias/hierarchy operations. Refuse those
        # mappings instead of silently dropping them and claiming full validity.
        if any(op["type"] != "merge" for op in ops):
            return []
        ids = set(int(k) for k in candidate["binding"]["objects"])
        for oid in ids:
            obj = self._object(oid)
            if obj["object_type"] not in ("entity", "meme"):
                return []
            for table, predicate, args in (
                ("object_sources", "object_id=?", (oid,)),
                ("aliases", "target_object_id=?", (oid,)),
                ("links", "src_object_id=? OR dst_object_id=?", (oid, oid))):
                if self.world.execute("SELECT 1 FROM " + table + " WHERE " + predicate + " LIMIT 1", args).fetchone():
                    return []
        def build():
            checked = task_reorganization.revalidate(self.world, self.index, self.scope, candidate)
            if not checked["ready"]:
                _error("analysis_changeset_blocked", "重组候选仍有领域冲突。")
            gid = self.scope.global_scope_id
            analysis = rz._analyze_apply(self.world, self.scope, plan, self.scope.account_scope_id, self.scope.group_scope_id, gid)
            state = analysis["_runtime"]["state"]
            objects, operations = [], []
            for oid in sorted(ids):
                obj = self._object(oid)
                objects.append({"id": oid, "type": obj["object_type"], "version": obj["version"], "status": obj["status"]})
            for affected in analysis["impact"]["objects"]:
                oid = affected["object_id"]
                operation = {"op_id": "o:" + str(oid), "target": oid, "expected_version": affected["before_version"]}
                if affected["operation"] == "archive":
                    operation["op"] = "archive_object"
                elif affected["operation"] in ("update", "update_relations"):
                    operation["op"] = "update_object"
                    fields = state.objects[oid]["fields"]
                    names = affected["fields_changed"] or ["canonical_name" if affected["object_type"] == "entity" else "term"]
                    operation["fields"] = {key: fields[key] for key in names}
                else:
                    _error("analysis_mapping_unsupported", "注册程序无法表达这类重组操作。")
                operations.append(operation)
            return {"objects": objects, "relations": [], "operations": operations}
        build()
        return [self._register("changeset.verify", {"item": item["id"], "state": item["state_digest"]}, build,
            summary="核对无来源、别名、关系和父子项的实体/梗合并对象操作。",
            limitations="仅核对对象版本、更新和归档；重定向及完整重组约束仍由领域预览和人工审批重验。")]

    def resolve(self, program, refs, params):
        self._guard()
        if len(refs) != 1 or refs[0] not in self._entries:
            _error("analysis_ref_not_visible", "请选择本任务返回的准确分析材料引用。")
        entry = self._entries[refs[0]]
        if entry["program"] != program:
            _error("analysis_program_mismatch", "该材料引用不属于所选程序。")
        data = entry["build"]()
        if program == "retrieval.compare":
            data["k"] = params["k"]
        self._guard()
        metadata = {"ref": refs[0], "type": "task_analysis", "version": "1",
                    "content_sha256": sha256_text(canonical_json([entry["source"], data]))}
        public = {"label_source": entry["label_source"], "limitations": entry["limitations"]}
        return data, [metadata], public
