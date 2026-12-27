# 契约 · 治理链路（提案 → 审批 → 审计）

- 状态：**Active**（2026-12-10，W7 开工前定稿）
- 作者：Lead（三个并行任务按本文件写实现，不再各自解释语义）
- 权威指针：母文档 §9.1 / §9.4 / §9.5 / §13.2 / §13.3；ADR-003（AI 不直写正式对象）
- 适用模块：`ontology/proposals.py`、`ontology/approval.py`、`ontology/audit.py`、`curator/tools_read.py`、`curator/tools_propose.py`

> 本文件只写「谁调谁、输入输出、失败语义、禁止事项」。实现细节在各模块 docstring。

---

## 1. 四段链路（谁负责哪一段）

| 段 | 模块 | 写什么 | 谁触发 |
|---|---|---|---|
| ① 只读探查 | `curator/tools_read.py` | 什么都不写 | Curator 主循环 |
| ② 出提案 | `curator/tools_propose.py` → `ontology/proposals.py` | **只写 `proposals` + `proposal_evidence`** | Curator 主循环 |
| ③ 人审 | `ontology/approval.py` | 正式对象 + `version` + 来源 + `audit_logs` + `outbox` + proposal 状态 | 管理台（人） |
| ④ 审计 | `ontology/audit.py` | **只追加** `audit_logs` | ③ 在同一事务里调用 |

铁律：②**永远**不碰正式对象；③是唯一把 pending 变成真数据的地方；④没有 UPDATE/DELETE API。

---

## 2. 提案（② 的输出）

### 2.1 行级不变量（`proposals` 表已由 DDL 强制一部分，其余由代码强制）

| 字段 | 规则 |
|---|---|
| `action_type` | 只允许 DDL 里那 10 个值；不在表里 → `schema_invalid` |
| `target_object_id` | `create_object` 必须为 NULL；其余类型必须非 NULL 且对象存在（否则 `not_found`） |
| `base_version` | `update_object` / `archive_object` **必填**；`create_object` 必须 NULL；其余可空 |
| `idempotency_key` | 必填、非空、≤200 字符；**重复不报错，返回既有行**（`created=False`） |
| `diff_json` | **服务端算**，不接受模型传入 |
| `rationale` | 截断到 2000 字符 |
| `review_status` | 新建一律 `pending`；②不允许写别的状态 |
| `run_id` | 若给出，必须存在于 `curator_runs`（否则 FK 会炸，先转 `not_found`） |

### 2.2 `payload_json` 按 action_type 的形状与落地映射

| action_type | payload | 落地（③ 调用 `ontology.repo`） |
|---|---|---|
| `create_object` | `{"object_type": str, "scope_id": int, "fields": {...}}` | `repo.create_object` |
| `update_object` | `{"fields": {...}}` | `repo.update_object(expected_version=base_version)` |
| `archive_object` | `{}` | `repo.archive_object(expected_version=base_version)` |
| `add_alias` | `{"alias": str, "scope_id": int, "match_mode"?: "substring"\|"word_boundary"\|"exact"}` | 插 `aliases`（走 `scope_policy.check_alias`；默认 `match_mode='substring'`） |
| `remove_alias` | `{"alias_id": int}` | 删 `aliases` 行（`repo` 不提供，③ 里做，仍需 ScopePolicy） |
| `add_link` | `{"dst_object_id": int, "relation": str}` | 插 `links`（走 `check_link`） |
| `remove_link` | `{"link_id": int}` | 删 `links` 行 |
| `add_source` | `{"msg_uid": str, "source_role"?: "evidence"}` | 插 `object_sources`（走 `check_source`）。`source_role` 只能是 DDL 的五个值：`chapter_part` / `origin` / `evidence` / `episode_msg` / `member_evidence`，默认 `evidence` |
| `merge_chapters` | `{"chapter_ids": [int, ...], "target_chapter_id": int}` | 目标章 `content` 顺序拼接（走 `repo.update_object` 改 `content`/`char_count`），源章节走 `repo.archive_object`（**不物理删除**） |
| `reorder_chapters` | `{"orders": [[chapter_id, order_no], ...]}` | 逐条走 `repo.update_object({"order_no": n})`；每章独立递增 version + outbox |

> ⚠️ 上面三类「关系型写入」（`aliases` / `links` / `object_sources`）**允许**由 ③ 直接 INSERT/DELETE（§9.1 只要求它们过 ScopePolicy，不要求经 Repository）；
> 其余一切 `objects` 与子表的写入**必须**经 `ontology.repo`，否则违反 §9.1。

**两处已裁决的语义，别再各写一套：**

1. `add_source.source_role` **全链路只认 `object_sources` 的 DDL 五值**（`chapter_part / origin / evidence / episode_msg / member_evidence`，默认 `evidence`）。
   早先一版想用 `primary/supporting/mention`（动作语义），但那样提案侧与落地侧各一套词表、审批层要再翻译一次——翻译表一漏就是脏数据。**已废**。
2. `merge_chapters` / `reorder_chapters` 的版本记账：**作品自身 +1**（用 `repo.touch_object`），每章各自 +1（`repo.update_object`）。
   这两类提案**不必**给 `base_version`（它们不比较作品版本），因为章节级写入本来就按各自 version 做乐观锁，冲突会从 repo 直接冒出来。

**暂不打开的通道（有理由，不是漏）：** 「群内知识提案到 Global」目前没有入口——分类方案 A（`docs/design/knowledge-taxonomy.md` §10）已决定派生对象全部挂在主群作用域，Global 只放外部知识且不来自群消息。
将来要多群复用再开，形式是**闭集参数** `target_scope ∈ {group, global}`（服务端仍须校验 ⊆ scope_set），**不许**直接放开 `scope_id`。

- `fields` 的白名单由 `repo._field_spec(object_type)` 决定；出现白名单外的键 → `schema_invalid`，**整条提案不落地**。
- 模型不得提供 `version` / `id` / `status` / `created_at` / `scope_type`；出现即 `schema_invalid`（防越权）。

### 2.3 证据

- `proposal_evidence` 最多 8 行（超出截断并在 `diff_json.notice` 记一句）。
- 每个 `msg_uid` 必须存在于 `messages`；不存在 → 整条提案拒收 `evidence_missing`（不要留半条证据链）。
- `excerpt` 服务端从 `messages.content` 截取（≤200 字），**不接受模型提供的 excerpt**（防止编造引文）。

### 2.4 返回与错误码

```python
create(conn, *, action_type, target_object_id, base_version, payload, rationale,
       evidence_msg_uids, run_id=None, idempotency_key) -> ProposalResult
# ProposalResult: {id, created: bool, review_status: str}
```

错误码（`ProposalError.code`）：`schema_invalid` / `not_found` / `evidence_missing` / `action_not_allowed`。

---

## 3. 审批（③）

### 3.1 签名

```python
approve(conn, proposal_id, *, scope_set, actor_type="owner", actor_id="", note="") -> ApprovalResult
reject(conn, proposal_id, *, actor_type="owner", actor_id="", note="") -> ApprovalResult
approve_many(conn, proposal_ids, *, scope_set, actor_type="owner", actor_id="") -> list[ApprovalResult]
```
`ApprovalResult = {proposal_id, outcome: "success"|"conflict"|"rejected"|"failed", code, message, object_id, to_version}`

### 3.2 approve 的判定顺序（**必须按这个顺序**，§9.4 1–7）

1. 提案存在 → 否则 `not_found`。
2. `review_status == 'pending'` → 否则 `not_pending`（`conflict` 也不允许被再次批准）。
3. 目标对象 scope ∈ `scope_set`（`scope_policy.check_readable` 口径）→ 否则 `scope_denied`。
4. `update_object` / `archive_object`：`base_version` 与当前 `objects.version` 比较；不一致 →
   `UPDATE proposals SET review_status='conflict', reviewed_by, reviewed_at, review_note` 后返回 `conflict`，**业务对象一个字节都不写**。
5. `payload_json` 服务端 Schema 校验（同 §2.2）；失败 → `schema_invalid`，提案保持 `pending`（可修再批）。
6. **同一事务**内：业务写（repo / 关系 / 来源）→ `audit.append` → `outbox_events` → `proposals.review_status='approved'`。
7. 任何一步抛错：整个事务回滚，提案仍是 `pending`（除非是第 4 步的 conflict，它自己已经提交）。

### 3.3 拒绝

`reject` 只改 proposal 状态（`rejected` + `reviewed_by/at/note`）。**不写 audit_logs**：`audit_logs.target_object_id NOT NULL` 且要求 `to_version`，而拒绝没有动对象。理由写进 `review_note`。

### 3.4 批量

`approve_many` 每条**独立事务**（§9.4-8），逐条返回，顺序与入参一致；一条失败不影响其他条。

### 3.5 错误码

`not_found` / `not_pending` / `version_conflict`（结果里是 `outcome='conflict'` + `code='version_conflict'`）/ `scope_denied` / `schema_invalid` / `payload_action_mismatch`（payload 形状与 action_type 不匹配）/ `apply_failed`（落地期兜底：审计或数据库意外的统一出口，message 里带原始异常摘要）。
> 调用方（管理台收件箱）对**未知** code 也要给一句人话，不能只把 code 印出来。

---

## 4. 审计（④）

```python
append(conn, *, target_object_id, action, to_version, actor_type,
       proposal_id=None, actor_id="", from_version=None, before=None, after=None,
       reverted_from=None) -> int   # 返回 audit_logs.id
timeline(conn, object_id, *, limit=50) -> list[dict]
```
- **只追加**；不提供任何 update/delete。
- `actor_type` ∈ `{owner, admin, curator_system, migration}`（DDL CHECK）。
- `before` / `after` 必须是可 JSON 序列化的 dict；None 视为 `{}`。
- **凭据键判定（统一口径，别各写一套）**：整键命中 `token/secret/password/authorization/cookie/api_key/access_token/refresh_token/bot_token/wx_token` 或值像密钥 → 拒收 `credential_in_snapshot`；
  但**计量类放行**：`token_count/max_tokens/token_budget/token_limit/token_usage` 属于统计指标，不是凭据（追踪页的 token 数列就是靠这个口径才不被 ***）。
- `append` **不自开事务**：由调用方（③）在事务里调，保证「业务 + 审计 + outbox + 提案状态」原子。
- `reverted_from` 只在回滚时给（§9.5），且**必须指向同一 `target_object_id` 的审计行**（跨对象指过去是错指针 → `reverted_from_scope_mismatch`）。
- `action` 的取值：审批落地时**原样用 `proposals.action_type`**（10 个值之一）；系统动作另用 `rollback`。`audit.append` 不硬校验词表（`migration` 等场景要能写），但审批层不许发明新词。
- `timeline` 语义（测试已按此固化）：`limit` 默认 50、**超 200 按 200 截断**（页面护栏，不做导出通道）；非 int 或 <1 → `ValueError`；对象不存在 → `not_found`；对象存在但无审计行 → `[]`（不拿空列表把「对象没了」伪装成「没有历史」）。
- 快照只收 **dict**（list / 标量 → `invalid_snapshot`）。要存数组快照必须先改这条契约。
- 时间线只回**摘要**：`has_snapshot` 由 SQL 算，快照正文不 SELECT（避免顺手把大 JSON 拉进页面）。

---

## 5. 只读工具（①）

统一返回形状（便于模型消费、也便于测试）：`{"ok": True, "data": {...}, "truncated": bool}` 或 `{"ok": False, "code": str, "message": str}`。
统一约束：
- `scope_set` 在构造时绑定，**工具参数里没有 scope**（§13.2/§13.3：模型不能要更宽的 scope）；
- 每个列表工具都有 `limit`（默认 20，上限 100），超限返回 `truncated=True` 而不是静默截断；
- 文本工具都有 `max_chars`，返回 `truncated_chars`；
- 不接受 SQL、路径、Python 代码；参数名与类型在 `TOOL_SPECS` 里显式声明。

| 工具 | 参数 | 返回要点 |
|---|---|---|
| `list_chat_episodes` | start_ts_ms, end_ts_ms, limit | episode 列表（没有 episode 时提示「尚无 episode」） |
| `read_messages` | msg_uids（**上限 50 条**）, max_chars | 逐条 content + 元信息；不可见 uid 进 `data.missing`，超 50 条进 `data.dropped`，一律不静默丢 |
| `inspect_ontology_catalog` | limit（可选，默认 20 / 上限 100） | 各类型计数 + 别名/来源覆盖率 + 最近提案 |
| `get_object_detail` | object_id | 对象 + 子表 + 来源 + 别名 + 关系 + 版本 |
| `detect_long_posts` | start_ts_ms, end_ts_ms, min_chars, limit | 疑似该拆成作品/章节的长文（**精确总数不保证**：无长度索引，只给 `limit+1` 判是否还有更多） |
| `find_ontology_gaps` | limit, offset, category | 四类缺口（`no_sources` / `no_aliases` / `work_without_chapters` / `needs_review`），每类给 active 计数 + `archived_excluded` 单列，可分页 |

> 已知口径差异（写在这里免得下次又吵）：`proposals` 与 `migration_map` **没有 scope 列**，所以「最近提案」只能按目标对象 scope 过滤、`create_object` 按 payload 里的 scope 过滤，解析不出 scope 的不展示；`review_status` 计数只能是全库口径（返回里带 `note` 说明）。

---

### 手动补来源保护

在[指定来源核对](manual-governance.md)中，工作稿只引用一条直接原话。其他选中消息的版本仅用于检查背景有没有变化。draft_policy 的可选 review_guard 绑定背景版本及来源判断，不能用背景扩充正式来源数量。送审、审批事务及批准后派生复核必须重新检查，失败时不应用改动。未带此保护的原提案维持原核验流程。

### 注册程序的私有工作回执

适用于[程序结果](../../src/wxbot_studio/curator/program_runtime.py)和[任务回执存储](../../src/wxbot_studio/curator/program_ledger.py)。调用方使用服务端账号群身份绑定、任务、稳定操作键和已解析程序版本、输入摘要；不得让模型指定任务范围或回执归属。发起、恢复和读取前均须由调用方重验授权与材料版本，存储层的标识匹配不能替代授权。

- `start` 返回尝试代次和是否成功领取。相同操作并发只可领取一次，已完成操作不得重放。同键换输入或程序版本拒绝；失败、取消后只能显式申请新的尝试，保留原记录。
- `finish` 必须对应最新已领取代次，核对版本、摘要和产物后在同一工作库事务保存脱敏审计、公开结果与限量字节。终态不可改写，失败不留部分产物。只读查询不建表；回读产物核验大小及摘要。
- 回执不是正式知识，不保存输入原文、凭据、私有推理或宿主路径。程序不得借此批准对象。该接口不提供任意脚本执行环境。见[回执测试](../../tests/curator/test_program_ledger.py)。

`run_program` 的常规调查入口只读当前批次消息片段；手工管家入口只登记本轮实际展示且在指定时间范围内的片段。请求只允许程序名、准确版本、公开目的、引用和专属参数，不采信客户端材料正文、任务归属、路径或命令。对照[输入转换](../../src/wxbot_studio/curator/program_inputs.py)与[手工管家绑定](../../src/wxbot_studio/curator/agent_programs.py)。

恢复时只沿服务端已核实的断点继承链读取同范围已完成回执，重新计算输入、结果和产物摘要；不得用跟进任务代替恢复任务或在缺失时重新执行。授权撤回后不得把旧历史继续发给模型。见[恢复校验](../../src/wxbot_studio/curator/program_recovery.py)。

### 记忆工作稿单项核对与送审

[管理台核对服务](../../src/wxbot_studio/admin/data_memory_review.py)只从服务端所属账号、群、工作稿和条目派生候选，复核可靠确认、触发消息之前或同位置的可见上下文、原文、身份和证据。机器人自述不能独立作证。预览绑定条目、来源、目标与依赖版本和稳定的试查结果，不以执行耗时判断变化。无评分时可以查看，不可送审。

仅操作者显式确认后允许送审。试查在写锁外完成，提交时短事务内重验，用单项稳定标识关联手工治理记录和待审提案。重复确认只可复用同项、同证据的原提案；权限或版本冲突不能自动改绑。多项工作稿的批准、拒绝与冲突分别从正式提案读取。工作稿状态不能替代收件箱审批。

### 人工管家受限重组工具

`propose_reorganization` 要求人工任务、服务端绑定的可用索引及本次运行已完整查阅的同群实体版本。仅支持一对保留与并入对象、受限的字段与关联去向和可选同题试查。不能传任意计划、覆盖版本或指定权限。预演在写锁外完成，事务内复核授权、版本、关联及变更基线；重复请求仅可复用同一运行、计划与试查问题的有效草稿。换题、旧稿被消费或信息不全均应重新核对。

工作稿不等同于提案。管理员从重组工作区核对后另行送审并人工批准。见[工具适配](../../src/wxbot_studio/curator/reorg_tools.py)与[管家分发测试](../../tests/curator/test_agent_reorg_tools.py)。

[人工巡检命令入口](../../tools/run_curator.py) 只在目标群唯一有效授权时自动选择账号；多个有效绑定须明确 `--account` 的账号范围编号，错配拒绝。可用的配置索引必须是与正式库不同的可验证只读库。索引缺失、不可用或结构不匹配时不创建库，仅关闭受限重组草稿工具。执行命令本身可能调用模型、保存工作稿及待审提案，不得用默认配置验收。

### 时间试查与模板来源

- [治理调查入口](../../src/wxbot_studio/curator/investigation.py) 仅为有已核消息批次且任务时窗有限的普通调查提供 [时效试查](../../src/wxbot_studio/curator/timed_trial.py)。仅接受已查阅的成员或话题、批次标签及任务允许的时间；引用后续原话只能标记关联反例待核对，不等于正式撤回。调用前后授权不明即停止，恢复核验结果改变则拒绝。
- [模板提案](../../src/wxbot_studio/ontology/field_templates.py)收集管家显式提供的本群消息证据。去重保序、最多八条，原文以有限摘录及完整来源摘要绑定。提案和证据原子保存，批准时重新核对账号群和原始证据。已记录的证据变化不得批准；既有无证据提案按原契约处理。

## 6. 禁止事项（越界即返工）

1. ② 里出现 `INSERT INTO objects` / `UPDATE objects` / `repo.create_object` 调用 —— 违反 ADR-003。
2. ④ 里出现 `UPDATE audit_logs` / `DELETE FROM audit_logs`。
3. 任何模块自行拼 SQL 的 `ORDER BY` 来自模型输入。
4. 任何工具接受 `scope_id` / `scope_set` 作为模型可见参数。
5. 审批通过时「先改对象，再把 proposals 置 approved」分两个事务提交。
6. 把 `base_version` 不匹配的情况当成 `failed`（必须是 `conflict`，因为它是有意义的数据状态）。

## 管理员归档和恢复

- `ontology/archival.py` 使用 `archive_object` 和空载荷。`studio_archive_v1` 标记绑定明确选中的对象、所属账号和群、当前版本、理由摘要以及原始字段和关联范围的指纹。理由来自管理员选择和可选的管家意见。没有新增聊天事实，不生成聊天证据。管理台的全选操作跳过归档，手动勾选的归档须在批量确认中单列数量。`approval.approve` 在写事务内重新校验，只允许管理员或所有者批准这类提案。
- 批准后状态为 `archived`，同一对象版本增加，审计和同步通知在事务内写入。`POST /inbox/{id}/restore` 只接受 `confirm=true`、`target` 和归档后的 `version`。验证管理员范围、原提案、批准链、原始快照、当前版本及关联。旧记录、身份变化、无效父项、错误版本以及重复撤销均拒绝。
- 恢复写入同一对象的新版本，追加 `restore_object` 审计，`reverted_from` 指向原归档审计。原提案从 `approved` 转为 `reverted`，保留原审核人及审核时间。整个事务失败时回滚。恢复无需增加新对象类型或改动原始消息。
- 归档与恢复可通过原 `/inbox/{id}/sync` 对当前对象执行索引核对。仅移除派生片段或重建当前版本，不改变全库同步游标。同步前校验归档前后快照。作品和章节的索引允许晚于两次审批同步，恢复章节仍需作品在用。向量索引如需补算而缺少原模型，应按同步提示处理。角色和范围见 [ADR-016](../adr/ADR-016-knowledge-archive.md)。
