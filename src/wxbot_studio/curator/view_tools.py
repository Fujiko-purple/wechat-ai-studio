"""同一批次内按需查阅已启用的视图。模型只能引用读取过的版本，不能写视图。"""

from __future__ import annotations

from . import view_checks, view_store, views
from .inventory import Inventory
from .manifest import Problem, authorize
from .workspace import binding

TOOLS = {"list_views": "查找已有视图", "read_view": "核对视图规则", "compare_views": "对比视图范围"}
_PAGE = 8
_MANUAL = 24


class ViewTools:
    """The work journal, identity and scope come from the worker, never from model arguments."""

    def __init__(self, log, bucket, inventory, versions=None):
        self.versions = versions
        self.log, self.bucket = log, bucket
        self.inventory = inventory
        self.world, self.scope = inventory.world, inventory.scope
        self.opened = {}
        self.observed = {}
        self.seen = set()

    def _heads(self):
        scope = authorize(self.world, self.scope.account_scope_id, self.scope.group_scope_id)
        if scope != self.scope or binding(self.world, scope) != self.bucket:
            raise Problem("账号或群身份已变化，需重新预览。", 403)
        heads = {
            v["key"]: v
            for v in view_store.catalog(self.log, self.bucket)
            if not v["archived"] and (self.versions is None or self.versions.get(v["key"]) == v["version"])
        }
        if any(heads.get(k, {}).get("version") != v for k, v in self.observed.items()):
            raise Problem("查阅的视图已变化，请重新核对规则。", 409)
        return heads

    def verify(self):
        """撤权、停用或改版后不能继续把带旧规则的会话交给模型。"""
        if self.observed:
            self._heads()
        if self.opened and self.inventory.signature() != Inventory(self.world, self.scope).signature():
            raise Problem("视图涉及的知识目录发生变化，请重新核对。", 409)

    def review_topics(self, *, question, recent, candidates, stats):
        """Only current, signed rules. Manual examples and links never enter an independent request."""
        from .semantic_trial import available_views

        self._heads()
        active = view_store.active_definitions(self.log, self.bucket)
        versions = {entry["key"]: entry["version"] for entry in active}
        if self.versions is None or self.versions != versions:
            raise Problem("用于语义对照的分类已变化，请重新预览。", 409)
        topics = available_views(active, question=question, recent=recent, candidates=candidates, stats=stats)
        self.observed.update(versions)
        return topics

    def _samples(self, ids):
        sample = sorted(ids)[:4]
        return [{"id": oid, "name": self.inventory.item(oid)["name"][:80]} for oid in sample]

    def _read(self, ref, heads):
        if (
            not isinstance(ref, dict)
            or set(ref) - {"key", "name", "version"}
            or ("key" in ref) == ("name" in ref)
        ):
            raise Problem("请用视图 key 或名称 name 指定一个视图，可选 version。")
        key = ref.get("key")
        if "name" in ref:
            name = views._key(views._text(ref["name"], 48))
            key = next((k for k, v in heads.items() if views._key(v["name"]) == name), None)
        if not isinstance(key, str) or key not in heads:
            raise Problem("找不到当前账号和群中已启用的视图。请使用 list_views 读到的名称和编号，领域名不能当视图名。")
        version = ref.get("version", heads[key]["version"])
        if type(version) is not int or not 1 <= version <= heads[key]["version"]:
            raise Problem("请核对视图版本。")
        entry = view_store.read(self.log, self.bucket, key, version)
        if entry["archived"] or entry["latest"] != heads[key]["version"]:
            raise Problem("该版本已停用或视图存在变化，请重新查阅。")
        original = entry["definition"]
        ids = views.members(self.world, self.scope, original, strict=False)
        safe = views.sanitize(self.world, self.scope, original)
        # 限制模型可见的手动清单；截断或无权读取的清单不得被自动继承。
        omitted = []
        for field in ("include", "exclude"):
            shown = safe["match"][field][:_MANUAL]
            if shown != original["match"][field]:
                omitted.append(field)
            safe["match"][field] = shown
        checks = view_checks.report(
            self.world, self.scope, original, view_store.samples(self.log, self.bucket, key, version)
        )
        return ids, dict(
            key=key,
            verification=checks,
            version=version,
            latest=entry["latest"],
            definition=safe,
            incomplete=omitted,
            matches=len(ids),
            samples=self._samples(ids),
            versions=[r["version"] for r in entry["revisions"] if not r["archived"]][:_PAGE],
        )

    def _remember(self, ids, data):
        self.observed[data["key"]] = data["latest"]
        self.opened[data["key"], data["version"]] = (data["definition"], ids, data["incomplete"])
        for name in ("include", "exclude"):
            self.seen.update(data["definition"]["match"][name])
        self.seen.update(row["id"] for row in data["samples"])
        if data["verification"]:
            self.seen.update(row["id"] for row in data["verification"]["tests"])

    def call(self, tool, args):
        heads = self._heads()
        if tool == "list_views" and not set(args) - {"query", "page"}:
            query = views._key(views._text(args.get("query", ""), 80, allow_empty=True))
            page = args.get("page", 1)
            if type(page) is not int or not 1 <= page <= 2**31:
                raise Problem("页码无效")
            found = [v for v in heads.values() if query in views._key(v["name"] + " " + v["description"])]
            rows = []
            for item in found[(page - 1) * _PAGE : page * _PAGE]:
                self.observed[item["key"]] = item["version"]
                rows.append(
                    dict(
                        key=item["key"],
                        version=item["version"],
                        name=item["name"],
                        layout=item["layout"],
                        description=item["description"][:100],
                    )
                )
            return dict(views=rows, total=len(found), page=page, more=page * _PAGE < len(found))
        if tool == "read_view":
            ids, result = self._read(args, heads)
            self._remember(ids, result)
            return result
        if tool == "compare_views" and set(args) == {"left", "right"}:
            (a, left), (b, right) = (self._read(args[name], heads) for name in ("left", "right"))
            if (left["key"], left["version"]) == (right["key"], right["version"]):
                raise Problem("请选择两份不同的视图或版本。")
            only_a, only_b = self._samples(a - b), self._samples(b - a)
            # 一侧不可见或参数有误时，不能让另一侧未返回的规则变成已核对来源。
            self._remember(a, left)
            self._remember(b, right)
            self.seen.update(row["id"] for row in only_a + only_b)
            return dict(
                left=left,
                right=right,
                shared=len(a & b),
                left_only=len(a - b),
                right_only=len(b - a),
                left_examples=only_a,
                right_examples=only_b,
            )
        raise Problem("视图工具参数不符合约定。")

    def derive(self, refs, patch, name):
        """单份按字段覆盖，多份需明确重组。返回完整独立定义，不创建运行时依赖。"""
        if not isinstance(refs, list) or not 1 <= len(refs) <= 3 or not isinstance(patch, dict):
            raise Problem("请提供 1 至 3 份已查阅的来源版本和新视图规则。")
        if any(views._key(h["name"]) == views._key(name) for h in self._heads().values()):
            raise Problem("请给新视图使用独立名称，不能覆盖已有视图。")
        sources = {}
        for ref in refs:
            if (
                not isinstance(ref, dict)
                or set(ref) != {"key", "version"}
                or not isinstance(ref["key"], str)
                or type(ref["version"]) is not int
            ):
                raise Problem("每份来源必须包含 key 和 version。")
            pair = ref["key"], ref["version"]
            if pair not in self.opened or pair in sources:
                raise Problem("只能引用本批已读过的版本，请用 read_view 或 compare_views 核对。")
            sources[pair] = self.opened[pair]
        match = patch.get("match", {})
        if not isinstance(match, dict):
            raise Problem("请使用结构化的 match 规则。")
        if len(sources) == 1:
            base, _, omitted = next(iter(sources.values()))
            if set(omitted) - match.keys():
                raise Problem("手动清单不完整，请明确重新设置 incomplete 所列字段，或填空数组清除。")
            patch = {**base, **patch, "match": {**base["match"], **match}}
        elif not match:
            raise Problem("合并多份视图时须明确填写新的 match。")
        return patch, sources


def comparison(sources, selected):
    """给管理员看来源版本与变化数量，不保存视图内容副本或整份 ID 集合。"""
    return [
        dict(
            key=k,
            version=v,
            name=base["name"],
            matches=len(ids),
            added=len(selected - ids),
            removed=len(ids - selected),
        )
        for (k, v), (base, ids, _) in sources.items()
    ]
