# ADR-004 · 作用域隔离

> 状态：**Accepted**（随 V1.2 冻结）
> 日期：2026-12-09
> 决策者：项目 owner
> 关联：`docs/contracts/scope-policy.md`、`docs/contracts/database-schema.md`（§2.1–§2.3）、`docs/architecture/02-ontology-model.md`
---

## 1. 背景（v3 的事实）

v3 的 `knowledge` 是一张平表，1,358 条里全局 1,352 / 群级 6，**没有 scope 字段的数量约束**，也没有任何数据库级手段阻止跨群引用。串群防护完全依赖「每处查询都记得写 `WHERE group_id = ?`」。

这类设计的失败模式是：**一次遗漏就是一个事故，而且事故不会报错，只会悄悄多给一段别的群的聊天记录。**

## 2. 必须回答的三个问题

1. 一次查询忘了加作用域条件，会发生什么？
2. 群聊内容凭什么能变成全局知识？
3. 模型能不能自己决定「我能看哪些群」？

## 3. 选项

| 选项 | 做法 | 优点 | 代价 |
|---|---|---|---|
| **A. 运行时开关 / 配置过滤** | 在服务层按配置拼 WHERE | 改动最小 | 依赖「每处都记得写」；无法静态验证；测试覆盖不到的路径就是漏洞 |
| **B. 行级 scope + 复合外键 + 服务端 ScopePolicy** | 每个对象强制属于一个 scope；DB 层用复合外键强一致；服务端唯一入口校验 | 越权在**写入与查询两端**都被拦；可巡检；可审计 | 每个查询都要带 scope；global 成为单点；跨作用域关系被限制 |
| **C. 每群一个数据库文件** | 物理隔离 | 隔离最彻底，泄露不可能 | §3.3 要求 Member 统一身份固定在 Global —— **多库下无法表达**；跨群检索要 UNION；全局知识无处安放 |
| **D. 不做隔离** | 靠人 | — | 直接违反 §1.5 与 §18.4「Scope 违规数必须为 0」 |

## 4. 决策

**选 B。** 三层落地：

1. **数据层**：每个 `objects` 行必须且只能属于一个 scope（`global` / `account` / `group`）。`members` 用复合外键钉死 `scope_type='global'`；`chapters` 用复合外键与 `works` 同 scope；`episodes` 直接把 `group_scope_id` 当对象 scope。`global` 用部分唯一索引保证**恰好一条**。
2. **服务层**：`ScopePolicy` 是所有 Repository 写操作、查询构造和 Agent 工具调用**必须经过**的规则；请求进入时先验 `accounts.enabled`、`groups.enabled`、`account_groups.state='active'`，再生成 `[global, 当前账号, 当前群]` 三元组。
3. **模型层**：`SearchPlan` 只能带查询意图与类型过滤，**不得携带或扩张 `scope_id`**；实际作用域由服务端注入。

另外 §3.6 单独规定：**Group 消息不得自动成为 Global 对象的证据来源**。转为全局知识必须经过「发布为全局知识」流程，写 `sharing_approved=1` + 审批人 + 时间 + 审计事件。

## 5. 后果

### 正面

- 串群从「代码自觉」变成「数据库不允许」——除非有人绕过 Repository 直接拼 SQL，而那是可以巡检出来的。
- 群聊升全局变成一次**需要签字的事件**，不再是模型顺手的一次写入。
- 别名、链接、来源这三类最容易被滥用的关系，全部有明确的跨 scope 规则表（§3.5）。

### 我们接受的代价

- 每个查询都要带 scope 参与索引，所有表都多一列 + 多一个索引。
- `global` scope 成为单点：必须恰好一条，且它一旦被写坏，全系统受影响。
- 跨作用域关系被限制：不同群的私有对象**不能**互相链接，即使业务上看起来有关系。
- 模型的自由度被削：它只能说「我想查作品 Y 第三章」，不能说「我想看 A 群和 B 群」。

## 6. 不可回退边界

1. 让模型提供或扩张 `scope_id`。
2. 允许 Group 消息自动成为 Global 证据（取消 `sharing_approved` 约束）。
3. 取消 `uq_scopes_single_global` 部分唯一索引。
4. 把 scope 降级为运行时配置或请求参数。
5. 允许 Link / Alias 跨不同群的私有对象。

## 7. 验证信号

| 信号 | 判定 |
|---|---|
| §21-11 两个群存在同名 Alias | 按 scope 严格隔离，互不命中 |
| §21-15 A 群 Alias 指向 B 群对象 / A 群对象引用 B 群消息 | ScopePolicy 拒绝 |
| §21-17 创建第二条 Global Scope | 部分唯一索引拒绝 |
| §21-20 在非 Global Scope 创建 Member | Repository 拒绝；巡检能发现绕过写入 |
| §21-24 account_group 停用后检索 | L0 与 Search 入口都拒绝，不返回该群知识 |
| §18.4 | **Scope 违规数 = 0**（硬指标） |
| 巡检 | `check_scope_integrity()` 0 error |

## 8. 待补

- **绕过 Repository 的直写检测**：§3.5 说「完整性巡检还要检测历史数据或绕过 Repository 的直接 SQL 写入」，但没给出检测手法（对比触发器？审计比对？）。M0 需要定下来。
- `accounts.subject_wxid` 设为 UNIQUE，与「同一微信主体跑多个 account_id 做灰度」的设想冲突；需确认语义。
