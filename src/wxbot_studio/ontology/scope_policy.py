"""ontology.scope_policy · 作用域策略（纯函数）。

状态：M0 实现（母文档 §3.4 / §3.5 / §3.6 的规则，全部为纯判定）。

职责：
- 把 §3.5 权限矩阵实现为纯函数：给定输入返回 Decision（allowed + code + message）
- 提供稳定 reason_code，供 TurnTrace 与审计引用

不做：
- 不连数据库、不调 LLM、不读文件、不取当前时间（本模块零依赖，可穷举测试）
- 不接受来自模型或请求参数的 scope；scope 由上层解析后作为参数传入（§3.4）

契约：docs/contracts/scope-policy.md；母文档 §3.4、§3.5、§3.6
"""
from __future__ import annotations

from dataclasses import dataclass

GLOBAL = "global"
ACCOUNT = "account"
GROUP = "group"
SCOPE_TYPES = (GLOBAL, ACCOUNT, GROUP)

ACTIVE = "active"
ARCHIVED = "archived"


@dataclass(frozen=True)
class Decision:
    """一次策略判定的结果。code 为稳定字符串，可直接写进 Trace。"""

    allowed: bool
    code: str
    message: str = ""

    def __bool__(self) -> bool:
        return self.allowed


def _ok(code: str = "ok", message: str = "") -> Decision:
    return Decision(True, code, message)


def _deny(code: str, message: str) -> Decision:
    return Decision(False, code, message)


@dataclass(frozen=True)
class ScopeSet:
    """一次请求的可读作用域三元组。由服务端解析，模型无权扩张（§3.4）。"""

    global_scope_id: int
    account_scope_id: int
    group_scope_id: int

    def readable_ids(self):
        return frozenset({self.global_scope_id, self.account_scope_id, self.group_scope_id})


def resolve_scope_set(global_scope_id: int, account_scope_id: int, group_scope_id: int) -> ScopeSet:
    """按 §3.4 的顺序组装可读集合：[global, 当前账号, 当前群]。"""
    return ScopeSet(global_scope_id, account_scope_id, group_scope_id)


def check_account_group(account_enabled: bool, group_enabled: bool, state: str) -> Decision:
    """在线请求的准入校验（§3.2）。"""
    if not account_enabled:
        return _deny("account_disabled", "账号未启用")
    if not group_enabled:
        return _deny("group_disabled", "群未启用")
    if state != ACTIVE:
        return _deny("account_group_inactive", "该账号当前不可访问该群")
    return _ok()


def check_readable(scope_set: ScopeSet, object_scope_id: int, status: str = ACTIVE) -> Decision:
    """读对象：作用域必须在可读集合内，且对象未归档（§3.5、§9.2-8）。"""
    if status != ACTIVE:
        return _deny("object_archived", "对象已归档，普通检索不返回")
    if object_scope_id not in scope_set.readable_ids():
        return _deny("scope_not_visible", "对象作用域不在本次请求的可读集合内")
    return _ok()


def check_member_scope(scope_type: str) -> Decision:
    """Member 统一身份固定在 Global Scope（§3.3、§5.2）。"""
    if scope_type != GLOBAL:
        return _deny("member_must_be_global", "Member 统一身份必须固定在 Global Scope")
    return _ok()


def check_chapter_scope(chapter_scope_id: int, work_scope_id: int) -> Decision:
    """Chapter 与 Work 的 scope 必须一致（§3.5、§5.2）。"""
    if chapter_scope_id != work_scope_id:
        return _deny("chapter_scope_mismatch", "章节不能挂到其他作用域的作品下")
    return _ok()


def check_episode_scope(episode_group_scope_id: int, object_scope_id: int) -> Decision:
    """Episode 的 group_scope_id 必须等于对象自身 scope（§5.2）。"""
    if episode_group_scope_id != object_scope_id:
        return _deny("episode_scope_mismatch", "Episode 的群作用域必须与对象作用域一致")
    return _ok()


def check_alias(alias_scope_type: str, alias_scope_id: int, target_scope_id: int, global_scope_id: int) -> Decision:
    """别名指向规则（§3.5 表格第 6-8 行）。"""
    if alias_scope_type == GLOBAL:
        if target_scope_id != global_scope_id:
            return _deny("global_alias_target_must_be_global", "Global 别名只能指向 Global 对象")
        return _ok()
    if alias_scope_type in (ACCOUNT, GROUP):
        if target_scope_id in (alias_scope_id, global_scope_id):
            return _ok()
        return _deny("alias_target_out_of_scope", "别名只能指向本作用域或 Global 对象")
    return _deny("unknown_scope_type", "未知的作用域类型：" + str(alias_scope_type))


def check_link(src_scope_id: int, dst_scope_id: int, global_scope_id: int) -> Decision:
    """Link 两端：同一作用域，或一端为 Global 对象（§3.5）。"""
    if src_scope_id == dst_scope_id:
        return _ok()
    if global_scope_id in (src_scope_id, dst_scope_id):
        return _ok()
    return _deny("link_scope_mismatch", "Link 两端必须同作用域，或一端为 Global 对象")


def check_source(object_scope_type: str, object_scope_id: int, msg_group_scope_id: int,
                 sharing_approved: bool, authorized_group_ids=()) -> Decision:
    """来源消息的跨作用域规则（§3.5、§3.6、§5.3.3）。"""
    if object_scope_type == GROUP:
        if object_scope_id != msg_group_scope_id:
            return _deny("source_group_mismatch", "Group 对象的消息来源必须来自同一群")
        return _ok()
    if object_scope_type == ACCOUNT:
        if msg_group_scope_id not in set(authorized_group_ids):
            return _deny("account_source_group_not_authorized", "来源群不在该账号授权可见范围内")
        return _ok()
    if object_scope_type == GLOBAL:
        if not sharing_approved:
            return _deny("global_source_requires_approval", "群聊内容转为 Global 知识必须经过发布审批")
        return _ok()
    return _deny("unknown_scope_type", "未知的作用域类型：" + str(object_scope_type))

