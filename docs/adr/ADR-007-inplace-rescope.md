# ADR-007 · 允许「迁移修复」原地改对象作用域

- 状态：**Accepted**（2026-12-10）
- 决策者：owner（口头选择方案 B）+ Lead
- 影响面：`ontology/repo.py`（新增 `rescope_object`）、`tools/w9_rescope.py`、`docs/contracts/governance.md`
- 与 §9.1 的关系：**这是那条规则的唯一受控例外**，不是废除

## 1. 背景（实测数字）

母文档 §9.1 规定：「更新对象必须 `WHERE id = ? AND version = ?`」「改作用域等于换身份，必须归档 + 新建」。理由充分：静默改作用域会让引用、别名、来源的语义全部失配。

但这次是**导入时就错了**，不是业务变更：

- v3 的 `knowledge.group_id` 在 1,358 行里只有 6 行有值 —— **全丢了**；
- 迁移只能把 1,090 / 1,097 个对象塞进 Global（scope 1）；
- 而这些知识**确实来自主群**（实测：主群里「示例作品05」出现 181 次、某角色名 69 次）；
- 后果不只是「违反 §3.6 发布规则」，更要命的是：`scope_policy.check_source` 对 Global 对象挂群消息来源要求 `sharing_approved=1` + 审批人，所以 **`object_sources` 一条都写不进去**，证据链永远建不起来。

## 2. 决策

新增 `ontology.repo.rescope_object(conn, object_id, target_scope_id)`：在**一个事务内**把对象及其子表的 `scope_id` 原地改成目标作用域，`version + 1`，写一条 `outbox upsert`，并把新版本返回给调用方（审计由调用方写，与 `update_object` 一致）。

**这条函数只给迁移修复用**，不给业务代码用，也不暴露成 HTTP/工具。

## 3. 守卫（缺一不可）

| 守卫 | 原因 |
|---|---|
| 对象必须 `active` | 归档对象改作用域没有意义（不参与检索），且 `repo` 对归档对象一律拒 |
| Member 的目标必须是 Global | §3.3 铁律：Member 统一身份固定在 Global |
| Episode 的目标必须是 group，且 `group_scope_id` 一起改 | §5.2：Episode 必须与它记录的群同作用域 |
| Chapter 的目标必须等于它作品**当前**的 scope | `check_chapter_scope`：章节与作品必须同作用域 |
| 有 `aliases` 指向它 → 先过 `check_alias` | 别名作用域与目标作用域的关系不能变坏 |
| 有 `links` 指向它 → 先过 `check_link` | Link 两端必须同作用域或一端 Global |
| 已在目标作用域 → `ValueError` | 幂等由调用方判断；这里是「不该被调到」，撞到就是代码 bug |
| `version + 1` + outbox | 索引必须能看见这次变化（§8.3） |

## 4. 被否方案

| 方案 | 否决理由 |
|---|---|
| 严格按 §9.1 归档 + 新建 | 实测：对象 1,097 → **2,052**（882 个新建 + 882 条永久墓碑），所有对象 id 漂移，`migration_map` 要做二次手术，章节要重映射 `work_object_id`。为遵守规则而制造 882 条墓碑不值 |
| 直接 SQL UPDATE 绕过 repo | 违反「Repository 是唯一写入口」（§9.1 第一条），没有任何守卫 |
| 保留 Global，靠 `sharing_approved` 审批补证据 | 等于承认 1,090 条不该在 Global 的东西合法化，且 §3.6 要求逐条审批，人工成本比搬家高得多 |

## 5. 时机（为什么是现在）

做这件事的最佳窗口是**现在**：`aliases`、`links`、`object_sources` 当前全是 **0 行**，没有跨作用域引用需要跟着改。等这三张表有数据了再改作用域，就必须逐个重算 ScopePolicy，风险和成本都上一个量级。

## 6. 后果与约束

- `repo` 从此有一个「改作用域」的入口，但它是**具名、带守卫、只服务迁移**的；代码里任何业务路径调用它都应视为违规（评审要求）。
- 每次调用必须写 `audit_logs`（`actor_type='migration'`，`action='w9_rescope'`，`before/after` 带 `from_scope/to_scope`），由调用方在同一事务里写。
- 本 ADR 只覆盖「导入错误」这一类修复。**未来任何因业务原因改作用域，仍按 §9.1 归档 + 新建**。

## 7. 权威指针

| 内容 | 位置 |
|---|---|
| 唯一的写入口规则 | 母文档 §9.1 |
| 作用域判定 | `ontology/scope_policy.py`、`docs/contracts/scope-policy.md` |
| 本章程的调用点 | `tools/w9_rescope.py`、`tools/w9_samplebook.py`（读作用域，不改） |
| 分类口径 | `docs/design/knowledge-taxonomy.md` §10 / §11 |
