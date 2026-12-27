"""access.sender_safety · 发送安全闸（判定工具，本仓库不存在发送实现）。

状态：M0 实现（W4 分片 A）。恒为拒绝：当前 build 里没有任何发送路径。

职责：
- 提供 assert_send_allowed(cfg, target_scope_type=...) 这一个判定函数：
  shadow_mode 为真 -> SendBlocked(code="shadow_mode")
  send_enabled 为假 -> SendBlocked(code="send_disabled")
  两者都放开时群发仍然禁止 -> SendBlocked(code="group_send_forbidden")
- 未知的 target_scope_type -> SendBlocked(code="unknown_scope_type")（失败即关闭）

不做：
- 本仓库不提供任何发送实现：没有 send()、没有队列、没有开关、没有「以后打开就能用」的旁路。
  本模块只是「假如将来真的有发送，必须先过这道闸」的判定；现在恒为拒绝。
- 不读网络、不调微信、不写库、不做重试与限流（那些要在真有发送之后才有意义）
- 不因为 cfg 缺字段就放行：缺字段按最保守值处理（shadow_mode=True、send_enabled=False）

契约：母文档 §17.3、§17.4；docs/contracts/access-event.md；ADR-004（禁发模式）
"""
from __future__ import annotations

from typing import Mapping

#: 稳定错误码。日志、告警、测试都按这些字符串断言，不许改字面量。
CODE_SHADOW_MODE = "shadow_mode"
CODE_SEND_DISABLED = "send_disabled"
CODE_GROUP_SEND_FORBIDDEN = "group_send_forbidden"
CODE_UNKNOWN_SCOPE = "unknown_scope_type"
#: 兜底码：即使前三条都放开，本仓库也没有发送实现，因此仍然拒绝。
CODE_SEND_NOT_IMPLEMENTED = "send_not_implemented"

#: 允许出现的目标作用域类型。全局作用域不是「发给谁」的对象，这里只收人类可读的三种。
KNOWN_TARGET_SCOPE_TYPES = ("account", "group", "dm")


class SendBlocked(RuntimeError):
    """发送被拒绝。code 是稳定字符串，message 是给人看的说明。"""

    def __init__(self, code, message=""):
        self.code = str(code)
        super().__init__(self.code + ("：" + message if message else ""))

    def as_dict(self) -> dict:
        return {"code": self.code, "message": str(self)}


def _flag(cfg, dotted, default):
    """从 Config 或普通映射里取一个布尔开关；取不到就用默认值（默认值一律取保守侧）。

    为什么同时支持两种入参：core.config.Config 有点号取值接口，而绝大多数测试与脚本只会
    递一个字典进来。用「有 flag 方法就用、否则走映射」的方式，避免本模块绑死配置实现。
    """
    if cfg is None:
        return bool(default)
    if callable(getattr(cfg, "flag", None)):
        return bool(cfg.flag(dotted, default))
    if isinstance(cfg, Mapping):
        cur = cfg
        for part in dotted.split("."):
            if not isinstance(cur, Mapping) or part not in cur:
                return bool(default)
            cur = cur[part]
        if isinstance(cur, bool):
            return cur
        return str(cur).strip().lower() in {"1", "true", "yes", "on"}
    return bool(default)


def assert_send_allowed(cfg, *, target_scope_type) -> None:
    """发送前必须过的唯一闸。现在恒为拒绝——返回 None 在这条代码路径里不会发生。

    判定顺序（顺序即优先级，先命中的错误码就是上报的那个）：
      1. target_scope_type 不在 KNOWN_TARGET_SCOPE_TYPES -> unknown_scope_type
      2. bot.shadow_mode 为真（或缺字段）-> shadow_mode
      3. bot.send_enabled 为假（或缺字段）-> send_disabled
      4. target_scope_type == "group" -> group_send_forbidden
    第 4 条独立于前两条：即使 shadow_mode=False 且 send_enabled=True，群发依然禁止——
    「任何情况下不发群」是本项目的硬约束（STATE.md §8.2 影子模式），不是可配置项。

    参数：cfg 为 Config 或映射（读 bot.shadow_mode / bot.send_enabled）；
          target_scope_type 取 account / group / dm。
    失败语义：抛 SendBlocked（RuntimeError 子类），从不返回「可以发」的信号。
    """
    scope_type = str(target_scope_type or "").strip().lower()
    if scope_type not in KNOWN_TARGET_SCOPE_TYPES:
        raise SendBlocked(
            CODE_UNKNOWN_SCOPE,
            "未知目标作用域类型 " + repr(target_scope_type) + "，拒绝发送（失败即关闭）",
        )
    if _flag(cfg, "bot.shadow_mode", True):
        raise SendBlocked(CODE_SHADOW_MODE, "影子模式开启，任何发送都被禁止")
    if not _flag(cfg, "bot.send_enabled", False):
        raise SendBlocked(CODE_SEND_DISABLED, "send_enabled 为假，任何发送都被禁止")
    if scope_type == "group":
        raise SendBlocked(CODE_GROUP_SEND_FORBIDDEN, "群发在本项目里被永久禁止")
    # 理论上到不了这里：即便送进来也仍然报「未实现」，而不是放行。
    raise SendBlocked(CODE_SEND_NOT_IMPLEMENTED, "本仓库没有发送实现，不存在可放行的路径")
