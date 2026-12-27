# contracts · Outbox 与索引同步契约

> 状态：**已落地**（代码：`src/wxbot_studio/search/syncer.py`；测试：`tests/search/test_syncer_consume.py`）
> 权威：写入事务边界、消费者规则、全量重建快照水位、outbox 保留策略、永久失败（死信）处理。
> 来源：架构母文档 §7；死信扩展见 `docs/adr/ADR-005-outbox-dead-letter.md`（Accepted）。

## 1. 适用模块

`storage/jobs.py`（写 outbox 的唯一位置在 Repository 等写入口的事务里）｜`search/syncer.py`（消费）｜`tools/replay_dead_letter.py`（回补）。

## 2. 输入 / 输出

| 环节 | 输入 | 输出 |
|---|---|---|
| 业务写入 | 一次 world.db 事务 | 业务行 + `outbox_events` 行（`aggregate_type` / `aggregate_id` / `event_type` / `aggregate_version`）**同事务** |
| 消费 | `synced_seq` 之后的 N 条事件 | index.db 派生写入 + `index_meta.synced_seq` **同事务**推进 |
| 巡检 | world + index 两个连接 | `check_outbox_cursor_integrity()` 的 C1–C6 报告 |
| 回补 | 死信 id | 重投 + 标记 `resolved` |

## 3. 失败语义

| 情况 | 结果 |
|---|---|
| 单条事件处理失败且 `attempts < dead_letter_max_attempts` | 该条 `SAVEPOINT` 回滚，**整批回滚**，游标不前进；`attempts` 已在 world.db 持久化 |
| 单条事件处理失败且 `attempts >= 上限` | **先**在 world.db 写 `sync_dead_letters`（独立事务），**再**在 index 事务内把 `synced_seq` 推过该 seq 并继续（顺序不可颠倒） |
| 重放同一事件 | 幂等：先按旧 `doc_id` 向 FTS5 发 delete，再 upsert 内容行、插新项；行数与 FTS 命中都不重复 |
| 消息被删除 | 该事件的 `payload` 标 deleted → 从 `message_docs` 与 `fts_messages` 同时移除 |
| 未知 `aggregate_type` | 按 payload 非法进死信，**不允许**无限重试堵住队列 |
| 死信被跳过后 | 巡检 C6 会**如实报错** `dead_letter_not_skipped`，直到回补完成才转绿 |

## 4. 禁止事项

1. **禁止跨库事务**：world 与 index 是两个文件，必须在各自事务里提交；顺序与失败语义由上表钉死。
2. **禁止 index.db 反向写 world.db**：派生索引永远只读权威（铁律 2）。
3. **禁止静默 `continue`**：永久失败必须进死信账本并可回放，不许「跳过就算了」。
4. **禁止反向回退游标**：`synced_seq` 只增不减；需要重建走全量重建协议。
5. 同一时刻只允许**单逻辑消费者**（并发由调用方的单例保证，代码内不强制）。

## 5. 幂等与重建

- `synced_seq` 与派生写入同事务，崩溃时要么都进要么都不进，重启后从游标重放即可收敛。
- 全量重建：新建空 index.db → 按 world.db 全量回填 → 用 `index_meta.last_full_rebuild_at` 与 `synced_seq` 标定水位（见母文档 §7.3）。
- `index_meta` 里 `embedding_model_id` / `chunker_version` / `tokenizer_version` 为空串表示「尚未配置，读取方按需要重建处理」。

### 5.1 单条审批后的索引核对

- 适用范围为 `ontology/approved.py`、`search/approved_sync.py`、`curator/recheck.py` 与 [审核详情](manual-governance.md)。`sync_approved(world, index, proposal_id, *, embedder=None, target_chars=450)` 使用两个已有的独立连接。输入为已人工批准的手工整理提案或单项归档。返回单对象写入统计。
- 校验唯一审计、当前目标、账号群、证据、版本与该对象最新通知。仅当标题、正文、切片、分词、哈希、范围、全文条目及已配置向量一致时可复用旧切片。归档只清该条派生数据。修改前后重验审核结果。授权、来源、向量不完整或异常时回滚。
- `embedding_mode` 是可选构建标记。旧库已有向量时按向量库处理，空表且未记录模式时拒绝猜测。未记录模型修订的索引只能复用已经核对的内容。新写向量要求真实本地模型的名称、非空已知修订号、维度均相符。
- 命令 `python -B tools/sync_approved.py --data-dir <Studio数据目录> --proposal <编号>` 默认只查审批，加 `--apply` 才更新单条索引。需要向量时额外指定独立的 `--model-dir`。分片长度用 `--target-chars` 对齐。禁止以此修改世界库、标记死信已解决、改变全库游标或推断其余对象已同步。
- 依据见 [测试](../../tests/curator/test_recheck.py)。普通消费者仍会递延对象。核对游标不能替代核对具体知识。

### 5.2 旧索引版本对账

`index_integrity.object_versions` 比较可见有效知识与切片所属范围和版本。运行状态页分别展示变更队列差额、版本不符、缺片、多余和仅名称。快速计数没有核验正文。

`python -B tools/align_index.py --data-dir data` 在只读快照核对标题、正文、切片顺序、哈希、分词、全文匹配、向量结构、版本方向、作用域和对应事件。加 `--copy` 才在数据目录新建副本。只允许在副本中改旧切片的来源版本，保留全文、向量字节与全库游标。完成前复查完整性与源库变更。任何不一致拒绝生成可用副本。禁止把范围变化、正文变更或丢失的向量当作版本修复。

用 `python -B tools/run_admin.py --index-db <副本的index.db>` 只对本次管理台生效。退出后按原命令重开可回退。新副本仍含私有索引，按原库保护。世界库或原索引后续变化要重新核对，副本不会自动跟随另一份索引。见 [测试](../../tests/tools/test_align_index.py)。

### 5.3 重组批准、补偿与试查

适用[收件箱](../../src/wxbot_studio/admin/routers/inbox.py)、[重组工作区](../../src/wxbot_studio/admin/routers/reorg.py)和[变更集同步器](../../src/wxbot_studio/curator/reorg_index.py)。

- `submit_draft` 绑定当前账号与群、已保存计划、草稿修订和预览基线。可选同题试查在写事务外执行；事务内重验权限、修订、计划和影响，再一起创建提案与消费草稿。改稿、放弃或基线失效时不得为旧稿创建提案。同一已消费修订只返回核对过归属和关联的回执。
- 单条或批量人工批准后，同步器按当前权威版本重建活跃对象、清除归档对象，补偿批准后执行同样的核对。同步失败不撤销审批，不把已提交审批报告为失败；工作库仅保存尝试、租约和结果，不写回权威库。旧尝试不得覆盖新租约。
- `sync_status`、`get`、`list` 在当前授权范围返回正式应用状态和同步状态。`synced` 须核对当前索引；丢失、不可读、损坏、与权威库同文件或版本不符时，旧成功回执无效。修复索引配置或重建后调用 `retry_sync`，无需重新批准。
- `trial` 使用独立临时副本运行变更前后同题本地检索，不修改原库。输出只解释目标对象的入选变化；无收益、退步、混合结果、失败与未评分必须区分。见[完整流程回归](../../tests/admin/test_reorg_flow.py)。
- 治理任务首次交接到工作区时，`run_task_trial` 在世界库写事务内使用同一连接序列化的临时副本，包含本事务待提交内容。普通 `run_trial` 不接受打开的事务。两条路径均拒绝未提交索引。任务交接检查索引变化，快照失败不能伪造成功或用另一连接的旧世界库代替。该步骤只保存草稿，与上面的工作区送审分开。

## 6. 已知缺口（下一步要补的）

| # | 缺口 |
|---|---|
| 1 | `object` / `alias` / `member` 等聚合目前只累计 `last_deferred`，不落 chunk；接上 chunk 写入方后要补真实处理 |
| 2 | 消息删除只清 `message_docs` + `fts_messages`，未清 `chunks(parent_type='message')`；等 chunk 有写入方后必须补，否则会留 C4 孤儿 |
| 3 | 全量重建 CLI（`tools/rebuild_index.py`）可运行，局部重建不能当作证明全库一致的手段 |

### 独立全文副本

- `python -B tools/build_text_index.py --data-dir data` 从 Studio 的 world.db 只读快照生成新的 `data/text-*/index.db`。只访问原始消息和知识所需数据，不打开旧索引、配置中的向量模型或外部服务。每次创建独立目录，不接受覆盖路径。
- 完整扫描有效知识和消息，最后的消息事件若为归档或删除则略过。全部完成且校验通过时，新副本水位为取快照时的最大事件编号。发生死信、期间源库改变、写入不完整或校验失败时，不交付该副本。
- 仅本次管理台使用 `python -B tools/run_admin.py --host 127.0.0.1 --port 8889 --index-db <生成路径>`。显式路径需通过索引结构、抽样来源和水位核对。运行状态页标明全文副本，不使用向量。副本只隔离检索数据，**审批仍作用于该 Studio 的真实 world.db**。
- 之后的单项同步仅补上对应知识，不覆盖全库水位。需要重建全量时创建新副本并按新路径启动。回退时先停止管理服务，省略 --index-db 或指定原先的有效副本。副本不迁回正式库。原索引过期时仍会拒绝旧知识。
- 回归见 [独立全文索引](../../tests/tools/test_text_index.py)。旧 `rebuild_index.py` 有覆盖现有索引的选项，不要用于这份隔离试验。

## 7. 权威指针

| 主题 | 去处 |
|---|---|
| 表结构 | `docs/contracts/database-schema.md` §2.4、§3；`storage/schema_index.py` |
| 死信设计 | `docs/adr/ADR-005-outbox-dead-letter.md` |
| 实现 | `src/wxbot_studio/search/syncer.py` |
| 验收 | `tests/search/test_outbox_cursor_integrity.py`（6）＋ `tests/search/test_syncer_consume.py`（8） |
| 母文档 | §7.1–§7.4 |
