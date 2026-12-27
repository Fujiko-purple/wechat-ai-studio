"""search.plan · L1 路由的输出契约（SearchPlan）。

状态：M0 实现（跨波次共享；L1 产出、L2 消费、TurnTrace 记录）。

职责：
- 定义 SearchPlan 的字段与校验（母文档 §10.2 的示例即本模型的样例）
- 提供「脏 JSON → SearchPlan」的容错解析：剥代码块、raw_decode 取首个对象、逐字段修复
- 提供 G2 降级：路由失败时 fallback_plan() 兜底，而不是让整轮崩掉
- 提供 model_json_schema()，供 L1 提示词内联（schema 只此一份）

不做：
- 不解析自然语言、不调用模型（那是 context/router.py）
- 不决定作用域：SearchPlan 不能携带或扩张 scope（§10.2），本模块主动拒绝这类字段

契约：docs/contracts/runtime-dto.md；母文档 §10.2、§16.2
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

#: 允许出现的对象类型（与 objects.object_type 的 CHECK 一致）。
OBJECT_TYPES: tuple[str, ...] = ("member", "work", "chapter", "entity", "meme", "episode", "record")

#: L2 认识的过滤器键。未列出的键保留在 filters 里但引擎忽略，并记进 trace。
KNOWN_FILTERS: tuple[str, ...] = (
    "author_alias",
    "work_title",
    "chapter_order",
    "entity_name",
    "member_name",
    "tag",
    "time_from_ms",
    "time_to_ms",
)

#: 含这些子串的键一律丢弃：作用域只能由服务端注入（§10.2）。
FORBIDDEN_KEY_PARTS: tuple[str, ...] = ("scope", "account", "group")

Route = Literal["l0_direct", "l1_router", "fallback"]


def is_forbidden_key(key: str) -> bool:
    low = str(key).lower()
    return any(part in low for part in FORBIDDEN_KEY_PARTS)


class ClassRef(BaseModel):
    """本轮目录中已经展示过的分类版本引用；服务端还会再次校验范围。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    class_id: int = Field(ge=1, le=2_147_483_647)
    version: int = Field(ge=1, le=2_147_483_647)


class SearchNeed(BaseModel):
    """单个待核实问题。来源是偏好，不是授权。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    key: str = Field(min_length=1)
    subject: str
    question: str = Field(min_length=1)
    sources: tuple[str, ...] = Field(min_length=1)
    time_from_ms: int | None = None
    time_to_ms: int | None = None
    public_query: str | None = None
    work_title: str | None = None
    chapter_order: int | None = Field(default=None, ge=0, le=2_147_483_647, strict=True)
    edition: str | None = Field(default=None, min_length=1, max_length=80)
    exclude_collections: tuple[str, ...] = Field(default=(), max_length=6)
    class_refs: tuple[ClassRef, ...] = Field(default=(), max_length=3)

    @field_validator("exclude_collections")
    @classmethod
    def _collections(cls, values):
        if any(not v or len(v) > 128 or not v.isprintable() for v in values):
            raise ValueError("排除范围只接受简短名称")
        return tuple(dict.fromkeys(values))

    def grounded_exclusions(self, question, recent=()) -> tuple[str, ...]:
        """语义判断由 L1 完成。只允许当前原话、明确引用或同一提问人上文中出现的名称。"""
        if not self.exclude_collections:
            return ()
        sources = [str(question or "")]
        sources.extend(str(m.get("text") or "") for m in recent or ()
                       if not m.get("is_self") and not m.get("planner_only")
                       and (m.get("quoted") or (m.get("is_asker") and not m.get("nickname_only"))))
        names = []
        for label in self.exclude_collections:
            name = label[1:-1].strip() if label.startswith("《") and label.endswith("》") else label
            if name and any(name in s for s in sources) and name not in names:
                names.append(name)
        return tuple(names)

    @property
    def reply_subject(self) -> str:
        """只给明确查群消息的本地需求补查引用，不跨越版次限制。"""
        return self.subject if "message" in self.sources and not self.edition else ""

    def local_signature(self) -> tuple:
        """Only identical local questions and constraints may share evidence after one lookup."""
        return (self.subject, self.question, frozenset(self.sources) - {"web"},
                self.time_from_ms, self.time_to_ms, self.work_title, self.chapter_order, self.edition,
                frozenset(self.exclude_collections), tuple((r.class_id, r.version) for r in self.class_refs))


class SearchPlan(BaseModel):
    """L1 的结构化输出。字段即契约，增删字段要同步 docs/contracts/runtime-dto.md。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    intent: str = Field(min_length=1, description="意图标签，可扩展，如 work_chapter_lookup")
    standalone_query: str = Field(min_length=1, description="消解回指后的独立检索式")
    target_types: tuple[str, ...] = Field(default=(), description="要检索的对象类型")
    filters: dict[str, Any] = Field(default_factory=dict, description="结构化过滤器，不允许作用域键")
    need_web: bool = Field(default=False, description="是否需要联网证据")
    reason_code: str = Field(default="unspecified", description="为什么这样路由（§16.2）")
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    route: Route = Field(default="l1_router", description="本计划由哪条路径产出")

    needs: tuple[SearchNeed, ...] | None = Field(default=None, max_length=6)
    sticker: str | None = Field(default=None, max_length=80, strict=True,
                               description="从当前可用表情目录选择一个素材编号；不合适或未提供目录时为 null")
    class_catalog_queries: tuple[str, ...] = Field(default=(), max_length=3,
        description="首轮目录不足时请求补查的短查询；服务端最多续规划一次")

    @field_validator("class_catalog_queries")
    @classmethod
    def _clean_catalog_queries(cls, value):
        out = []
        for item in value:
            text = str(item).strip()
            if not text or len(text) > 80 or not text.isprintable():
                raise ValueError("分类目录补查词须为 1 至 80 字的单行文本")
            if text not in out:
                out.append(text)
        return tuple(out)

    @field_validator("needs")
    @classmethod
    def _unique_keys(cls, value):
        if value is not None and len({n.key for n in value}) != len(value):
            raise ValueError("重复需求键")
        return value

    def local_plans(self) -> list[tuple[str, SearchPlan]]:
        """旧计划执行一次。新计划拆分需求，相同查法只执行一次。"""
        if self.needs is None:
            return [("legacy", self)]
        plans = []
        seen = set()
        subjects = {n.subject for n in self.needs if set(n.sources) != {"web"}}
        scoped_orders = any(n.chapter_order is not None and "chapter" in n.sources for n in self.needs)
        for need in self.needs:
            if set(need.sources) == {"web"}:
                continue
            query = f"{need.subject} {need.question}".strip()
            if need.edition and need.edition not in query:
                query = f"{need.edition} {query}"
            filters = dict(self.filters)
            # 单本的过滤条件不能扩散到并列问题中的其他作品。
            if len(subjects) > 1:
                for name in ("work_title", "entity_name", "author_alias", "member_name"):
                    value = self.filter_str(name)
                    if value and value not in need.subject:
                        filters.pop(name, None)
                        if name == "work_title":
                            filters.pop("chapter_order", None)
            if need.work_title:
                if filters.get("work_title") and filters["work_title"] != need.work_title:
                    filters.pop("chapter_order", None)
                filters["work_title"] = need.work_title
            if scoped_orders:
                # 有逐项章号时，公共章号不能扩散到另一本书、整部作品或另一个需求。
                filters.pop("chapter_order", None)
                if need.chapter_order is not None and "chapter" in need.sources:
                    filters["chapter_order"] = need.chapter_order
            for name, merge in (("time_from_ms", max), ("time_to_ms", min)):
                bound = getattr(need, name)
                if bound is not None:
                    old = self.filter_int(name)
                    filters[name] = bound if old is None else merge(old, bound)
            targets = tuple(t for t in OBJECT_TYPES if t in need.sources)
            signature = need.local_signature()
            if signature in seen:
                continue
            seen.add(signature)
            plans.append((need.key, self.model_copy(update={
                "standalone_query": query, "filters": filters, "needs": None,
                "target_types": targets or self.target_types, "need_web": False,
            })))
        return plans

    @field_validator("target_types")
    @classmethod
    def _check_targets(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        seen: list[str] = []
        for item in value:
            if item not in OBJECT_TYPES:
                raise ValueError(f"未知对象类型：{item}（可选 {OBJECT_TYPES}）")
            if item not in seen:
                seen.append(item)
        return tuple(seen)

    @field_validator("filters")
    @classmethod
    def _check_filters(cls, value: dict[str, Any]) -> dict[str, Any]:
        for key in value:
            if is_forbidden_key(key):
                raise ValueError(f"SearchPlan 不允许携带作用域类字段：{key}（§10.2）")
        return value

    def filter_int(self, name: str) -> int | None:
        raw = self.filters.get(name)
        if raw is None or isinstance(raw, bool):
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def filter_str(self, name: str) -> str | None:
        raw = self.filters.get(name)
        return None if raw is None else str(raw)

    @property
    def unknown_filters(self) -> tuple[str, ...]:
        return tuple(k for k in self.filters if k not in KNOWN_FILTERS)

    @property
    def is_weak(self) -> bool:
        """没有结构化过滤、也没指定类型的计划：召回只能靠全文/向量。"""
        return not self.filters and not self.target_types


@dataclass(frozen=True)
class ParseResult:
    """一次解析的结果：要么有 plan，要么有 error。"""

    plan: SearchPlan | None = None
    error: str | None = None
    repairs: tuple[str, ...] = field(default=())
    raw: str = ""

    @property
    def ok(self) -> bool:
        return self.plan is not None


_FENCE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.S)
_DECODER = json.JSONDecoder()


def _first_json_object(text: str) -> tuple[str | None, str | None]:
    """取出第一个能被解析成对象的 JSON 片段（raw_decode 天然处理字符串里的括号）。

    返回 (片段, 错误)。找不到任何 ``{`` 时错误为 None（属于「压根没给 JSON」），
    找到了但一个都解析不出来时给出最后的解码错误（属于「给了坏 JSON」，要分开报）。
    """
    idx = text.find("{")
    if idx == -1:
        return None, None
    last_error: str | None = None
    while idx != -1:
        try:
            obj, end = _DECODER.raw_decode(text, idx)
        except json.JSONDecodeError as exc:
            last_error = exc.msg
            idx = text.find("{", idx + 1)
            continue
        if isinstance(obj, dict):
            return text[idx : idx + end], None
        idx = text.find("{", idx + 1)
    return None, last_error or "no object found"


def _strip_fence(text: str) -> str:
    m = _FENCE.search(text)
    return m.group(1) if m else text


def parse_search_plan(text: str, *, route: Route = "l1_router") -> ParseResult:
    """把模型输出解析成 SearchPlan；失败返回 error，绝不把异常抛给调用方。"""
    if not text or not str(text).strip():
        return ParseResult(error="router_empty_output", raw=str(text or ""))

    raw = str(text)
    candidate, find_error = _first_json_object(_strip_fence(raw))
    if candidate is None:
        if find_error:
            return ParseResult(error=f"router_invalid_json: {find_error}", raw=raw)
        return ParseResult(error="router_no_json_object", raw=raw)

    try:
        loaded = json.loads(candidate)
    except json.JSONDecodeError as exc:
        return ParseResult(error=f"router_invalid_json: {exc.msg}", raw=raw)
    if not isinstance(loaded, dict):
        return ParseResult(error="router_json_not_object", raw=raw)

    repairs: list[str] = []
    known = set(SearchPlan.model_fields)
    clean: dict[str, Any] = {}
    for key, val in loaded.items():
        # 先判作用域字段：它既「未知」又「被禁」，契约要求记成 dropped_scope_field（runtime-dto §2）
        if is_forbidden_key(key):
            repairs.append(f"dropped_scope_field:{key}")
            continue
        if key not in known:
            repairs.append(f"dropped_unknown_field:{key}")
            continue
        clean[key] = val

    clean["route"] = route
    if clean.get("sticker") is not None and (
        not isinstance(clean["sticker"], str) or not re.fullmatch(r"asset_[a-f0-9]{24}", clean["sticker"])
    ):
        clean["sticker"] = None
        repairs.append("dropped_invalid_sticker")
    if "need_web" in clean and not isinstance(clean["need_web"], bool):
        return ParseResult(error="router_schema_violation: need_web", repairs=tuple(repairs), raw=raw)
    if "needs" in clean and not isinstance(clean["needs"], list):
        return ParseResult(error="router_schema_violation: needs", repairs=tuple(repairs), raw=raw)
    if isinstance(clean.get("needs"), list):
        # 分类是辅助：非法引用只丢该项，不拖垮同条有效普通需求。
        fixed_needs = []
        for item in clean["needs"]:
            if not isinstance(item, dict):
                fixed_needs.append(item)
                continue
            row = dict(item)
            if "class_refs" in row:
                refs = row.get("class_refs")
                kept, seen = [], set()
                if isinstance(refs, list):
                    for ref in refs:
                        if (isinstance(ref, dict) and set(ref) == {"class_id", "version"}
                                and type(ref.get("class_id")) is int and type(ref.get("version")) is int
                                and 0 < ref["class_id"] < 2**63 and 0 < ref["version"] < 2**63
                                and (ref["class_id"], ref["version"]) not in seen):
                            seen.add((ref["class_id"], ref["version"]))
                            kept.append({"class_id": ref["class_id"], "version": ref["version"]})
                            if len(kept) == 3:
                                break
                if len(kept) != (len(refs) if isinstance(refs, list) else -1) or not isinstance(refs, list):
                    repairs.append("dropped_invalid_class_ref")
                row["class_refs"] = kept
            fixed_needs.append(row)
        clean["needs"] = fixed_needs
    if "class_catalog_queries" in clean:
        queries = clean.get("class_catalog_queries")
        kept_q = []
        if isinstance(queries, list):
            for query in queries:
                if isinstance(query, str) and 1 <= len(query.strip()) <= 80 and query.strip().isprintable() and query.strip() not in kept_q:
                    kept_q.append(query.strip())
                    if len(kept_q) == 3:
                        break
        if not isinstance(queries, list) or len(kept_q) != len(queries):
            repairs.append("dropped_invalid_class_catalog_query")
        clean["class_catalog_queries"] = kept_q

    targets = clean.get("target_types")
    if isinstance(targets, str):
        clean["target_types"] = [targets]
        repairs.append("coerced_target_types_from_string")
    elif isinstance(targets, list):
        kept = [t for t in targets if t in OBJECT_TYPES]
        if len(kept) != len(targets):
            repairs.append("dropped_unknown_target_type")
        clean["target_types"] = kept

    filters = clean.get("filters")
    if isinstance(filters, dict):
        fixed: dict[str, Any] = {}
        for key, val in filters.items():
            if not isinstance(key, str):
                repairs.append("dropped_non_string_filter_key")
                continue
            if is_forbidden_key(key):
                repairs.append(f"dropped_scope_filter:{key}")
                continue
            fixed[key] = val
        order = fixed.get("chapter_order")
        if isinstance(order, str) and order.strip().isdigit():
            fixed["chapter_order"] = int(order.strip())
            repairs.append("coerced_chapter_order_to_int")
        clean["filters"] = fixed
    elif filters is not None:
        repairs.append("dropped_non_object_filters")
        clean["filters"] = {}

    try:
        plan = SearchPlan.model_validate(clean)
        if not plan.need_web and any("web" in n.sources or n.public_query is not None for n in plan.needs or ()):
            return ParseResult(error="router_schema_violation: need_web", repairs=tuple(repairs), raw=raw)
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(p) for p in first.get("loc", ())) or "(root)"
        msg = str(first.get("msg", "invalid"))
        return ParseResult(error=f"router_schema_violation: {loc}: {msg}", repairs=tuple(repairs), raw=raw)

    return ParseResult(plan=plan, repairs=tuple(repairs), raw=raw)


def fallback_plan(question: str, *, reason: str = "router_fallback") -> SearchPlan:
    """G2 降级：路由超时/坏 JSON 时用原文当检索式，保证不是「整轮静默失败」。"""
    text = str(question or "").strip() or "（空问题）"
    return SearchPlan(
        intent="fallback_recall",
        standalone_query=text[:500],
        target_types=(),
        filters={},
        need_web=False,
        reason_code=reason,
        route="fallback",
    )


def plan_schema_for_prompt(*, include_classification: bool = False) -> dict[str, Any]:
    """给 L1 提示词内联的 JSON Schema（保持单一来源）。

    分类字段只在目录实际出现时展示；无类轮次的提示词与旧版保持同形，
    不增加 token，也不诱导模型输出不存在的 class_id。
    """
    schema = SearchPlan.model_json_schema()
    # 去掉自动生成的展示名和缺省值，保留字段、类型、范围与必填约束。
    for model in (schema, *schema.get("$defs", {}).values()):
        model.pop("title", None)
        for prop in model.get("properties", {}).values():
            prop.pop("title", None)
            prop.pop("default", None)
            prop.pop("description", None)
    # 旧计划可省略 needs，但模型显式输出时必须是数组，不能用 null 代替不查。
    choices = schema["properties"]["needs"]["anyOf"]
    schema["properties"]["needs"] = next(v for v in choices if v.get("type") == "array")
    # The live model states search, edition and exclusions explicitly.
    # Historical plans without these fields still parse as before.
    schema["required"].append("needs")
    schema["$defs"]["SearchNeed"]["required"].extend(("edition", "exclude_collections"))
    if not include_classification:
        schema["properties"].pop("class_catalog_queries", None)
        schema["$defs"]["SearchNeed"]["properties"].pop("class_refs", None)
        schema["$defs"].pop("ClassRef", None)
    return schema


EXAMPLE_PLAN: dict[str, Any] = {
    "intent": "work_chapter_lookup",
    "standalone_query": "查询作者 X 创作的作品 Y 的第三章内容与此前讨论",
    "target_types": ["work", "chapter", "episode"],
    "filters": {"author_alias": "X", "work_title": "Y", "chapter_order": 3},
    "need_web": False,
    "reason_code": "ambiguous_reference_resolved_from_recent_context",
}