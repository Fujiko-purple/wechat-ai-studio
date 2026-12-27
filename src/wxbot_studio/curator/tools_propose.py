"""curator.tools_propose · 提案工具（治理链路第 ② 段的工具面）。

状态：W7 实现（docs/contracts/governance.md §2 / §5；母文档 §13.2 / §13.3；ADR-003）。

职责：
- 7 个提案工具：propose_create_object / propose_update_object / propose_add_or_merge_chapter /
  propose_add_alias / propose_add_link / propose_add_source / propose_archive_object
- call_tool：服务端做参数校验、作用域越权校验、幂等键生成、base_version 读取，
  再把请求翻译成 ontology.proposals.create

不做：
- **任何工具都不写正式对象**：本模块不 import repo 的写函数，只 import 读函数与异常类型；
  唯一写入口是 proposals.create（只写 proposals + proposal_evidence）
- 不接受模型提供的 idempotency_key / base_version / diff / excerpt（全部服务端算）
- 不接受任何「作用域」参数（scope_id / scope_set / scope）：作用域由服务端按绑定的
  scope_set 推导，越界一律 scope_denied（§13.2、§6-4）
- 不连网络、不调模型、不读文件

返回形状（与只读工具一致，便于模型消费）：
    成功：{"ok": True, "data": {"proposal_id", "review_status", "created"}}
    失败：{"ok": False, "code": str, "message": str}

契约：docs/contracts/governance.md §2、§5、§6；母文档 §13.2、§13.3
"""
from __future__ import annotations

import hashlib
import json

from ..ontology import proposals, repo, scope_policy

#: 提案工具的固定清单（§13.3）。只有这一份，call_tool 用 _SPEC_BY_NAME 反查。
TOOL_SPECS = (
    {
        "name": "propose_create_object",
        "action_type": "create_object",
        "description": (
            "提议新建一个本体对象。作用域由服务端推导：member 一律 Global，chapter 跟它的作品，",
            "其余类型用本次运行绑定的群作用域。只产提案，不写正式对象。",
        ),
        "parameters": (
            {
                "name": "object_type",
                "type": "string",
                "required": True,
                "enum": repo.OBJECT_TYPES,
                "description": "对象类型：" + " / ".join(repo.OBJECT_TYPES),
            },
            {
                "name": "fields",
                "type": "object",
                "required": True,
                "description": (
                    "字段字典（列名 → 值）。白名单由服务端按对象类型决定；",
                    "出现 version / id / status / created_at / scope_type 直接拒绝。",
                ),
            },
            {
                "name": "rationale",
                "type": "string",
                "required": True,
                "description": "为什么提这条提案（≤2000 字，超长服务端截断）",
            },
            {
                "name": "evidence_msg_uids",
                "type": "array",
                "item_type": "string",
                "required": False,
                "description": "支撑证据的 msg_uid 列表（≤8 条，超长截断；uid 必须存在）",
            },
        ),
    },
    {
        "name": "propose_update_object",
        "action_type": "update_object",
        "description": (
            "提议修改一个已存在的对象。base_version 由服务端从当前对象读取，模型不给版本号；",
            "对象已归档或不在本次作用域内会被直接拒绝。",
        ),
        "parameters": (
            {
                "name": "object_id",
                "type": "integer",
                "required": True,
                "description": "要修改的对象 id",
            },
            {
                "name": "fields",
                "type": "object",
                "required": True,
                "description": "要改的字段（列名 → 新值），至少一个；不接受身份/作用域列",
            },
            {
                "name": "rationale",
                "type": "string",
                "required": True,
                "description": "为什么改（≤2000 字，超长服务端截断）",
            },
            {
                "name": "evidence_msg_uids",
                "type": "array",
                "item_type": "string",
                "required": False,
                "description": "支撑证据的 msg_uid 列表（≤8 条）",
            },
        ),
    },
    {
        "name": "propose_add_or_merge_chapter",
        "action_type": "create_object",
        "description": (
            "章节工具，两种模式：",
            "（1）新增章节——给 work_object_id + content（可选 title / order_no），产 create_object 提案；",
            "（2）合并章节——给 chapter_ids（>=2）+ target_chapter_id，产 merge_chapters 提案，",
            "把其余章节正文按顺序并入目标章、源章节归档。",
        ),
        "parameters": (
            {
                "name": "work_object_id",
                "type": "integer",
                "required": False,
                "description": "新增模式必填：章节所属的作品对象 id（作用域跟作品走）",
            },
            {
                "name": "content",
                "type": "string",
                "required": False,
                "description": "新增模式必填：章节正文",
            },
            {
                "name": "title",
                "type": "string",
                "required": False,
                "description": "章节标题（可选）",
            },
            {
                "name": "order_no",
                "type": "number",
                "required": False,
                "description": "章节顺序号（可选，按作品内顺序）",
            },
            {
                "name": "chapter_ids",
                "type": "array",
                "item_type": "integer",
                "required": False,
                "description": "合并模式必填：参与合并的章节 id 列表（>=2，顺序即拼接顺序）",
            },
            {
                "name": "target_chapter_id",
                "type": "integer",
                "required": False,
                "description": "合并模式必填：目标章节 id（保留正文，其余章节并入它）",
            },
            {
                "name": "rationale",
                "type": "string",
                "required": True,
                "description": "为什么新增/合并（≤2000 字）",
            },
            {
                "name": "evidence_msg_uids",
                "type": "array",
                "item_type": "string",
                "required": False,
                "description": "支撑证据的 msg_uid 列表（≤8 条）",
            },
        ),
    },
    {
        "name": "propose_add_alias",
        "action_type": "add_alias",
        "description": (
            "提议给对象加一个别名。别名作用域 = 目标对象的作用域（服务端定，模型不能指定）；",
            "Global 对象只能用 Global 别名，规则由审批层按 ScopePolicy 复核。",
        ),
        "parameters": (
            {
                "name": "object_id",
                "type": "integer",
                "required": True,
                "description": "别名指向的对象 id",
            },
            {
                "name": "alias",
                "type": "string",
                "required": True,
                "description": "别名文本（非空）",
            },
            {
                "name": "rationale",
                "type": "string",
                "required": True,
                "description": "依据（≤2000 字）",
            },
            {
                "name": "evidence_msg_uids",
                "type": "array",
                "item_type": "string",
                "required": False,
                "description": "支撑证据的 msg_uid 列表（≤8 条）",
            },
        ),
    },
    {
        "name": "propose_add_link",
        "action_type": "add_link",
        "description": "提议加一条对象关系（src → dst）。两端都必须在本次作用域内可读，且不能自指。",
        "parameters": (
            {
                "name": "src_object_id",
                "type": "integer",
                "required": True,
                "description": "关系起点对象 id",
            },
            {
                "name": "dst_object_id",
                "type": "integer",
                "required": True,
                "description": "关系终点对象 id",
            },
            {
                "name": "relation",
                "type": "string",
                "required": True,
                "enum": proposals.LINK_RELATIONS,
                "description": "关系类型：" + " / ".join(proposals.LINK_RELATIONS),
            },
            {
                "name": "rationale",
                "type": "string",
                "required": True,
                "description": "依据（≤2000 字）",
            },
            {
                "name": "evidence_msg_uids",
                "type": "array",
                "item_type": "string",
                "required": False,
                "description": "支撑证据的 msg_uid 列表（≤8 条）",
            },
        ),
    },
    {
        "name": "propose_add_source",
        "action_type": "add_source",
        "description": (
            "提议把一条群聊消息登记为对象来源。消息必须存在；这条消息会自动作为本次提案的证据。",
            "跨作用域发布审批由审批层按",
            "ScopePolicy（check_source）判定，本工具只保证「提案能落地」。",
        ),
        "parameters": (
            {
                "name": "object_id",
                "type": "integer",
                "required": True,
                "description": "挂来源的对象 id",
            },
            {
                "name": "msg_uid",
                "type": "string",
                "required": True,
                "description": "来源消息的 msg_uid（必须在 messages 里存在）",
            },
            {
                "name": "source_role",
                "type": "string",
                "required": True,
                "enum": proposals.SOURCE_ROLES,
                "description": "来源角色：" + " / ".join(proposals.SOURCE_ROLES),
            },
            {
                "name": "rationale",
                "type": "string",
                "required": True,
                "description": "依据（≤2000 字）",
            },
            {
                "name": "evidence_msg_uids",
                "type": "array",
                "item_type": "string",
                "required": False,
                "description": "额外的支撑证据 msg_uid 列表（≤8 条）",
            },
        ),
    },
    {
        "name": "propose_archive_object",
        "action_type": "archive_object",
        "description": (
            "提议软归档一个对象（不物理删除）。base_version 由服务端从当前对象读取；",
            "已归档的对象不能再次归档。",
        ),
        "parameters": (
            {
                "name": "object_id",
                "type": "integer",
                "required": True,
                "description": "要归档的对象 id",
            },
            {
                "name": "rationale",
                "type": "string",
                "required": True,
                "description": "为什么归档（≤2000 字）",
            },
            {
                "name": "evidence_msg_uids",
                "type": "array",
                "item_type": "string",
                "required": False,
                "description": "支撑证据的 msg_uid 列表（≤8 条）",
            },
        ),
    },
)

#: 工具名 → 规格（call_tool 的唯一入口表）。
TOOL_NAMES = tuple(spec["name"] for spec in TOOL_SPECS)
_SPEC_BY_NAME = {spec["name"]: spec for spec in TOOL_SPECS}


class ToolError(Exception):
    """提案工具的拒绝。

    code 是稳定字符串，直接进 {"ok": False, "code", "message"}；
    本层专有的 code 有：unknown_tool / invalid_arguments / scope_denied / not_found /
    conflict（对象已归档等状态不允许）。
    """

    def __init__(self, code, message, detail=None):
        self.code = code
        self.message = message or code
        self.detail = dict(detail or {})
        super().__init__(code + ": " + self.message)


# ---------------------------------------------------------------- 参数校验


def _is_int(value) -> bool:
    """真正的整数（排除 bool：True 会被当成 1）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _as_int(value):
    """宽松转 int：整数 / 整值浮点 / 纯数字字符串；其余返回 None。"""
    if _is_int(value):
        return int(value)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("+-").isdigit():
        return int(value.strip())
    return None


def _require_id(args, name):
    """取一个 >=1 的对象/章节 id 参数；不合规抛 invalid_arguments。"""
    number = _as_int(args.get(name))
    if number is None or number < 1:
        raise ToolError(
            "invalid_arguments",
            "参数 " + name + " 必须是 >= 1 的整数，实际 " + repr(args.get(name)),
            {"parameter": name},
        )
    return number


def _coerce_parameter(spec, value):
    """按 TOOL_SPECS 声明的类型归一一参数值；类型/枚举不符抛 invalid_arguments。"""
    name = spec["name"]
    ptype = spec["type"]
    if ptype == "string":
        if not isinstance(value, str):
            raise ToolError("invalid_arguments", "参数 " + name + " 必须是字符串，实际 " + type(value).__name__, {"parameter": name})
        coerced = value
    elif ptype == "integer":
        coerced = _as_int(value)
        if coerced is None:
            raise ToolError("invalid_arguments", "参数 " + name + " 必须是整数，实际 " + repr(value), {"parameter": name})
    elif ptype == "number":
        if _is_int(value) or isinstance(value, float):
            coerced = value
        else:
            number = _as_int(value)
            if number is None:
                raise ToolError("invalid_arguments", "参数 " + name + " 必须是数字，实际 " + repr(value), {"parameter": name})
            coerced = number
    elif ptype == "object":
        if not isinstance(value, dict):
            raise ToolError("invalid_arguments", "参数 " + name + " 必须是对象（dict），实际 " + type(value).__name__, {"parameter": name})
        coerced = dict(value)
    elif ptype == "array":
        if not isinstance(value, (list, tuple)):
            raise ToolError("invalid_arguments", "参数 " + name + " 必须是数组，实际 " + type(value).__name__, {"parameter": name})
        items = list(value)
        if spec.get("item_type") == "string":
            for item in items:
                if not isinstance(item, str):
                    raise ToolError(
                        "invalid_arguments",
                        "参数 " + name + " 的元素必须是字符串，实际 " + repr(item),
                        {"parameter": name},
                    )
        elif spec.get("item_type") == "integer":
            converted = []
            for item in items:
                number = _as_int(item)
                if number is None:
                    raise ToolError(
                        "invalid_arguments",
                        "参数 " + name + " 的元素必须是整数，实际 " + repr(item),
                        {"parameter": name},
                    )
                converted.append(number)
            items = converted
        coerced = items
    else:  # pragma: no cover - 规格表写错是开发期错误
        raise ToolError("invalid_arguments", "参数 " + name + " 的声明类型不支持：" + str(ptype), {"parameter": name})

    enum = spec.get("enum")
    if enum is not None and coerced not in enum:
        raise ToolError(
            "invalid_arguments",
            "参数 " + name + " 只允许 " + " / ".join(str(x) for x in enum) + "，实际 " + repr(coerced),
            {"parameter": name},
        )
    return coerced


def _validate_arguments(spec, arguments):
    """按规格校验入参：不认识的参数、缺必填参数、类型/枚举不符全部 invalid_arguments。

    不认识的参数必须拒绝（而不是忽略）：模型传 idempotency_key / base_version / scope_id
    想绕过服务端判定时，应当立刻拿到明确的失败码。
    """
    name = spec["name"]
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise ToolError("invalid_arguments", name + " 的 arguments 必须是对象（dict）", {})
    declared = {p["name"]: p for p in spec["parameters"]}
    unknown = sorted(set(arguments) - set(declared))
    if unknown:
        raise ToolError(
            "invalid_arguments",
            name + " 不接受这些参数：" + ", ".join(unknown) + "；只允许 " + ", ".join(sorted(declared)),
            {"unknown": unknown},
        )
    validated = {}
    for pname, pspec in declared.items():
        if pname not in arguments or arguments[pname] is None:
            if pspec.get("required"):
                raise ToolError("invalid_arguments", name + " 缺少必填参数：" + pname, {"missing": [pname]})
            continue
        validated[pname] = _coerce_parameter(pspec, arguments[pname])
    return validated


# ---------------------------------------------------------------- 作用域与对象


def _visible_object(conn, object_id, scope_set, what):
    """读一个「本次可见」的对象（objects+子表合并行）。

    失败语义（全部通过 ToolError 返回给模型，不写库）：
    - 对象不存在 → not_found
    - 作用域不在绑定的 scope_set 内 → scope_denied（模型说什么都不算）
    """
    oid = _as_int(object_id)
    if oid is None or oid < 1:
        raise ToolError("invalid_arguments", what + " 必须是 >= 1 的整数，实际 " + repr(object_id), {"parameter": "object_id"})
    try:
        merged = repo.get_object(conn, oid, scope_set=scope_set, allow_archived=True)
    except repo.ScopeDenied as exc:
        raise ToolError(
            "scope_denied",
            what + " 不在本次可写作用域内：object_id=" + str(oid) + "（" + exc.code + "）",
            {"object_id": oid, "reason": exc.code},
        ) from exc
    except repo.RepositoryError as exc:
        raise ToolError(
            "internal_error",
            what + " 读取失败：object_id=" + str(oid) + "（" + exc.code + "）",
            {"object_id": oid, "reason": exc.code},
        ) from exc
    if merged is None:
        raise ToolError("not_found", what + " 不存在：object_id=" + str(oid), {"object_id": oid})
    return merged


def _require_active(obj, what):
    """要求对象未归档；已归档 → conflict（状态不允许，不是权限问题）。"""
    if str(obj["status"]) != scope_policy.ACTIVE:
        raise ToolError(
            "conflict",
            what + " 已归档，不能对它提案修改：object_id=" + str(int(obj["id"])),
            {"object_id": int(obj["id"]), "status": str(obj["status"])},
        )
    return obj


def _create_scope(conn, scope_set, object_type, fields):
    """服务端推导「新建对象落在哪个作用域」（模型看不到也没法改这个决定）。

    规则（§3.3 / §3.5 的对象身份约束）：
    - member → Global（Member 统一身份固定在 Global）
    - chapter → 跟它的作品（跨作用域挂章节会被 check_chapter_scope 拒绝）
    - 其余 → 本次运行绑定的群作用域；群作用域缺省时退到账号、再退到 Global

    推导出的作用域不在 scope_set 内 → scope_denied（正常配置下不可能发生，保留为防线）。
    """
    readable = scope_set.readable_ids()
    if object_type == "member":
        scope_id = int(scope_set.global_scope_id)
        if scope_id not in readable:
            raise ToolError("scope_denied", "本次运行的 scope_set 不含 Global，不能创建 Member", {"scope_id": scope_id})
        return scope_id
    if object_type == "chapter":
        work_id = fields.get("work_object_id")
        if work_id is None:
            raise ToolError("invalid_arguments", "创建 chapter 时 fields 必须带 work_object_id", {"parameter": "work_object_id"})
        work = _visible_object(conn, work_id, scope_set, "章节所属作品")
        if str(work["object_type"]) != "work":
            raise ToolError(
                "schema_invalid",
                "work_object_id 必须指向 work 对象，实际 " + str(work["object_type"]),
                {"object_id": int(work["id"])},
            )
        return int(work["scope_id"])
    for candidate in (scope_set.group_scope_id, scope_set.account_scope_id, scope_set.global_scope_id):
        scope_id = _as_int(candidate)
        if scope_id is not None and scope_id in readable:
            return scope_id
    raise ToolError(
        "scope_denied",
        "本次运行的 scope_set 没有任何可用作用域，拒绝创建 " + str(object_type),
        {"scope_set": sorted(readable)},
    )


# ---------------------------------------------------------------- 幂等键与提交


def _make_idempotency_key(run_id, action_type, target_object_id, payload):
    """服务端生成幂等键：run_id:action:target:sha1(payload)[:12]。

    模型永远拿不到、也传不进这个键：同一次运行里「同样的动作 + 同样的目标 + 同样的负载」
    重复调用只会拿到同一条提案（created=False），而换了负载就是另一条提案。
    目标为 None（create_object）时占位成 null。
    """
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:12]
    target = "null" if target_object_id is None else str(int(target_object_id))
    prefix = "-" if run_id is None else str(run_id)
    return prefix + ":" + action_type + ":" + target + ":" + digest


def _create(conn, action_type, target_object_id, base_version, payload, args, run_id,
            evidence_msg_uids=None):
    """把已校验的请求翻译成 proposals.create，并折成工具层的 data 形状。

    evidence_msg_uids 为 None 时用模型给的 evidence_msg_uids；个别工具（add_source）
    需要把「来源消息本身」也算证据，于是显式传入合并后的列表。
    """
    if evidence_msg_uids is None:
        evidence_msg_uids = args.get("evidence_msg_uids") or []
    key = _make_idempotency_key(run_id, action_type, target_object_id, payload)
    try:
        result = proposals.create(
            conn,
            action_type=action_type,
            target_object_id=target_object_id,
            base_version=base_version,
            payload=payload,
            rationale=args.get("rationale"),
            evidence_msg_uids=evidence_msg_uids,
            run_id=run_id,
            idempotency_key=key,
            allowed_actions=proposals.CURATOR_ACTION_TYPES,
        )
    except proposals.ProposalError as exc:
        raise ToolError(exc.code, exc.message, exc.detail) from exc
    return {
        "proposal_id": int(result.id),
        "review_status": str(result.review_status),
        "created": bool(result.created),
    }


# ---------------------------------------------------------------- 7 个工具的实现


def _handle_create_object(conn, args, scope_set, run_id):
    """propose_create_object：新建对象 → create_object 提案。"""
    object_type = args["object_type"]
    fields = dict(args["fields"])
    scope_id = _create_scope(conn, scope_set, object_type, fields)
    if object_type == "episode":
        given = fields.get("group_scope_id")
        if given is not None and _as_int(given) != scope_id:
            raise ToolError(
                "schema_invalid",
                "episode 的 group_scope_id 必须等于对象作用域（服务端推导为 " + str(scope_id) + "）",
                {"group_scope_id": given, "scope_id": scope_id},
            )
        fields.pop("group_scope_id", None)
    payload = {"object_type": object_type, "scope_id": scope_id, "fields": fields}
    return _create(conn, "create_object", None, None, payload, args, run_id)


def _handle_update_object(conn, args, scope_set, run_id):
    """propose_update_object：改字段 → update_object 提案（base_version 服务端读）。"""
    object_id = _require_id(args, "object_id")
    obj = _require_active(_visible_object(conn, object_id, scope_set, "待修改的对象"), "待修改的对象")
    payload = {"fields": dict(args["fields"])}
    return _create(conn, "update_object", int(obj["id"]), int(obj["version"]), payload, args, run_id)


def _handle_add_or_merge_chapter(conn, args, scope_set, run_id):
    """propose_add_or_merge_chapter：两个互斥模式。

    给了 chapter_ids / target_chapter_id 就走合并，否则走新增；两个模式的必填项不齐 →
    invalid_arguments（不猜模型想干什么）。
    """
    merge_mode = ("chapter_ids" in args) or ("target_chapter_id" in args)
    if merge_mode:
        if "chapter_ids" not in args or "target_chapter_id" not in args:
            raise ToolError(
                "invalid_arguments",
                "合并模式必须同时给 chapter_ids 与 target_chapter_id",
                {"missing": [name for name in ("chapter_ids", "target_chapter_id") if name not in args]},
            )
        chapter_ids = [int(cid) for cid in args["chapter_ids"]]
        if len(chapter_ids) < 2:
            raise ToolError("invalid_arguments", "合并模式至少需要两个章节", {"chapter_ids": chapter_ids})
        target_id = _require_id(args, "target_chapter_id")
        for chapter_id in chapter_ids:
            chapter = _visible_object(conn, chapter_id, scope_set, "参与合并的章节")
            if str(chapter["object_type"]) != "chapter":
                raise ToolError(
                    "schema_invalid",
                    "chapter_ids 里必须都是 chapter 对象：object_id=" + str(chapter_id) + " 是 " + str(chapter["object_type"]),
                    {"object_id": chapter_id},
                )
        payload = {"chapter_ids": chapter_ids, "target_chapter_id": target_id}
        return _create(conn, "merge_chapters", target_id, None, payload, args, run_id)

    if "work_object_id" not in args or "content" not in args:
        raise ToolError(
            "invalid_arguments",
            "新增模式必须同时给 work_object_id 与 content",
            {"missing": [name for name in ("work_object_id", "content") if name not in args]},
        )
    fields = {
        "work_object_id": _require_id(args, "work_object_id"),
        "content": args["content"],
        "char_count": len(args["content"]),
    }
    if "title" in args:
        fields["title"] = args["title"]
    if "order_no" in args:
        fields["order_no"] = args["order_no"]
    scope_id = _create_scope(conn, scope_set, "chapter", fields)
    payload = {"object_type": "chapter", "scope_id": scope_id, "fields": fields}
    return _create(conn, "create_object", None, None, payload, args, run_id)


def _handle_add_alias(conn, args, scope_set, run_id):
    """propose_add_alias：加别名 → add_alias 提案（别名作用域 = 对象作用域）。"""
    object_id = _require_id(args, "object_id")
    obj = _require_active(_visible_object(conn, object_id, scope_set, "别名指向的对象"), "别名指向的对象")
    payload = {"alias": args["alias"], "scope_id": int(obj["scope_id"])}
    return _create(conn, "add_alias", int(obj["id"]), None, payload, args, run_id)


def _handle_add_link(conn, args, scope_set, run_id):
    """propose_add_link：加关系 → add_link 提案（两端都必须在 scope_set 内可见）。"""
    src_id = _require_id(args, "src_object_id")
    src = _require_active(_visible_object(conn, src_id, scope_set, "关系起点对象"), "关系起点对象")
    dst_id = _require_id(args, "dst_object_id")
    _require_active(_visible_object(conn, dst_id, scope_set, "关系终点对象"), "关系终点对象")
    payload = {"dst_object_id": dst_id, "relation": args["relation"]}
    return _create(conn, "add_link", int(src["id"]), None, payload, args, run_id)


def _handle_add_source(conn, args, scope_set, run_id):
    """propose_add_source：登记来源 → add_source 提案（消息存在性由提案层校验）。

    这条消息本身就是提案的证据，所以它会被自动放进 proposal_evidence（去重由提案层做）；
    模型额外给的 evidence_msg_uids 照旧追加。
    """
    object_id = _require_id(args, "object_id")
    obj = _require_active(_visible_object(conn, object_id, scope_set, "挂来源的对象"), "挂来源的对象")
    payload = {"msg_uid": args["msg_uid"], "source_role": args["source_role"]}
    evidence = [args["msg_uid"]] + list(args.get("evidence_msg_uids") or [])
    return _create(conn, "add_source", int(obj["id"]), None, payload, args, run_id,
                   evidence_msg_uids=evidence)


def _handle_archive_object(conn, args, scope_set, run_id):
    """propose_archive_object：软归档 → archive_object 提案（base_version 服务端读）。"""
    object_id = _require_id(args, "object_id")
    obj = _require_active(_visible_object(conn, object_id, scope_set, "待归档的对象"), "待归档的对象")
    return _create(conn, "archive_object", int(obj["id"]), int(obj["version"]), {}, args, run_id)


#: 工具名 → 实现（与 TOOL_SPECS 一一对应）。
_HANDLERS = {
    "propose_create_object": _handle_create_object,
    "propose_update_object": _handle_update_object,
    "propose_add_or_merge_chapter": _handle_add_or_merge_chapter,
    "propose_add_alias": _handle_add_alias,
    "propose_add_link": _handle_add_link,
    "propose_add_source": _handle_add_source,
    "propose_archive_object": _handle_archive_object,
}


def get_spec(name):
    """取一个工具的 TOOL_SPECS 条目；未知工具返回 None（供 prompt 组装与测试自查）。"""
    return _SPEC_BY_NAME.get(name)


def _map_repository_error(exc):
    """把 repository 异常翻译成工具层 code（读路径可能抛，写路径不会）。"""
    if isinstance(exc, repo.ScopeDenied):
        return ToolError("scope_denied", exc.message, exc.detail)
    if isinstance(exc, repo.VersionConflict):
        return ToolError("version_conflict", exc.message, exc.detail)
    return ToolError("ontology_violation", exc.message, exc.detail)


def call_tool(conn, name, arguments, *, scope_set, run_id=None):
    """按名字调用一个提案工具（Curator 主循环的唯一入口）。

    返回：
    - 成功 {"ok": True, "data": {"proposal_id", "review_status", "created"}}
    - 失败 {"ok": False, "code", "message"}

    失败码：unknown_tool / invalid_arguments / scope_denied / not_found / conflict /
schema_invalid / evidence_missing / action_not_allowed / version_conflict / ontology_violation /
internal_error。

    服务端不做的事一律不做：不认模型给的幂等键、不认模型给的版本号、不认模型给的 diff，
    scope_set 未绑定则直接 scope_denied（宁可不干活，也不越权）。
    """
    spec = _SPEC_BY_NAME.get(name) if isinstance(name, str) else None
    if spec is None:
        return {
            "ok": False,
            "code": "unknown_tool",
            "message": "未知提案工具：" + repr(name) + "；只允许 " + ", ".join(TOOL_NAMES),
        }
    if scope_set is None:
        return {
            "ok": False,
            "code": "scope_denied",
            "message": "调用方未绑定 scope_set，拒绝出提案（§13.2：作用域不能由模型指定）",
        }
    try:
        validated = _validate_arguments(spec, arguments)
        data = _HANDLERS[name](conn, validated, scope_set, run_id)
        return {"ok": True, "data": data}
    except ToolError as exc:
        return {"ok": False, "code": exc.code, "message": exc.message}
    except proposals.ProposalError as exc:
        return {"ok": False, "code": exc.code, "message": exc.message}
    except repo.RepositoryError as exc:
        mapped = _map_repository_error(exc)
        return {"ok": False, "code": mapped.code, "message": mapped.message}
    except ValueError as exc:
        return {"ok": False, "code": "invalid_arguments", "message": str(exc)}

