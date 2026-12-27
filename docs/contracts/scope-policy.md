# contracts · 作用域策略契约

> 状态：**已落地**（判定规则已实现并有测试；Repository 侧的接线在 M0 后续步骤完成）
> 权威：作用域解析顺序、ScopePolicy 权限矩阵、拒绝码。
> 来源：架构母文档 §3.4、§3.5、§3.6；ADR-004
> 实现：`src/wxbot_studio/ontology/scope_policy.py`（纯函数）
> 巡检：`src/wxbot_studio/ontology/integrity.py`（复用同一套判定）

## 1. 适用模块

`ontology.repo`（所有写操作）、`search.engine`（查询构造）、`curator.tools_*`（Agent 工具）、`pipeline.gate`（准入）。

## 2. 解析顺序（§3.4）

```text
请求进来
  → 校验 accounts.enabled = 1
  → 校验 groups.enabled = 1
  → 校验 account_groups.state = active
  → 生成可读集合 [global_scope, current_account_scope, current_group_scope]
```

**服务端解析，模型无权扩张。** `SearchPlan` 只能带查询意图与类型过滤，不得携带或改写 `scope_id`。

## 3. 权限矩阵（§3.5）

| 操作 / 数据关系 | 允许条件 | 禁止条件 |
|---|---|---|
| 读取 Global 对象 | 当前账号已通过群访问校验 | 无授权账号访问运行时数据 |
| 读取 Account 对象 | 对象 scope 等于当前账号 scope | 其他账号对象 |
| 读取 Group 对象 | 对象 scope 等于当前群 scope | 其他群对象 |
| Global Member 关联群 | 通过 `group_members` 建立群内视图 | 将群内近况写入全局 Member |
| Group Alias 指向对象 | 目标是 Global 或同一 Group 对象 | 指向其他群专属对象 |
| Account Alias 指向对象 | 目标是 Global 或同一 Account 对象 | 指向其他账号专属对象 |
| Global Alias 指向对象 | 目标也必须为 Global | Global 别名指向私有对象 |
| Group 对象来源消息 | 来源消息属于同一群 | 引用其他群消息 |
| Account 对象来源消息 | 来源群由该账号授权可见 | 引用无授权群消息 |
| Global 对象来源消息 | 必须经过明确的全局发布/共享审批 | 自动把群聊内容提升为全局知识 |
| Link 两端 | 同一作用域，或一端为 Global 对象 | 跨群私有对象互相链接 |
| Chapter 与 Work | 两者 scope 必须一致 | 章节挂到其他群的作品 |

## 4. 判定接口与拒绝码

每个判定返回 `Decision(allowed, code, message)`，`code` 是稳定字符串，可直接写进 TurnTrace 与审计。

| 函数 | 用途 | 主要 code |
|---|---|---|
| `check_account_group` | 准入校验 | `account_disabled` / `group_disabled` / `account_group_inactive` |
| `check_readable` | 读对象 | `scope_not_visible` / `object_archived` |
| `check_member_scope` | Member 固定 Global | `member_must_be_global` |
| `check_chapter_scope` | 章节与作品同 scope | `chapter_scope_mismatch` |
| `check_episode_scope` | 情景与对象同 scope | `episode_scope_mismatch` |
| `check_alias` | 别名指向 | `alias_target_out_of_scope` / `global_alias_target_must_be_global` |
| `check_link` | 关系两端 | `link_scope_mismatch` |
| `check_source` | 来源消息 | `source_group_mismatch` / `account_source_group_not_authorized` / `global_source_requires_approval` |

## 5. 全局知识发布（§3.6）

Group 消息**不得自动**成为 Global 对象的证据来源。转换必须：

1. 由管理台明确发起「发布为全局知识」；
2. 展示来源消息、目标对象、将被扩大的可见范围；
3. 管理员确认后记录审计事件；
4. `object_sources` 写 `sharing_approved = 1` + 审批人 + 时间；
5. 未获批准的群聊来源不得进入 Global 对象。

## 6. 失败语义

| 情况 | 行为 |
|---|---|
| 判定为拒绝 | 抛 `ScopeDenied(code)`；**不得重试、不得降级写入** |
| Repository 写操作 | 必须先过 ScopePolicy，再进事务 |
| 巡检发现历史违规 | 报 error；不自动修复（§9.2） |
| 绕过 Repository 直接写 SQL | 由 `check_scope_integrity()` 发现并报 error |

## 7. 禁止事项

1. 让模型提供、改写或扩张 `scope_id`。
2. 在路由函数或 SQL 里自行拼作用域条件（必须走 ScopePolicy）。
3. 把「已通过校验」当成本轮可复用的结论跨请求缓存。
4. 允许 Group 消息自动成为 Global 证据。
5. 允许 Link / Alias 跨不同群的私有对象。

## 8. 权威指针

| 内容 | 位置 |
|---|---|
| 判定实现（纯函数） | `src/wxbot_studio/ontology/scope_policy.py` |
| 巡检实现 | `src/wxbot_studio/ontology/integrity.py` |
| 纯函数测试 | `tests/ontology/test_scope_policy.py`（13 条） |
| 巡检测试 | `tests/ontology/test_integrity.py`（5 条） |
| 数据层保障 | `docs/contracts/database-schema.md` §2.1–§2.2（复合外键） |
| 决策背景 | `docs/adr/ADR-004-scope-isolation.md` |
