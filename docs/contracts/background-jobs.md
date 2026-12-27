# contracts · 后台任务租约契约

> 状态：**已落地**（代码：`src/wxbot_studio/storage/jobs.py`；测试：`tests/storage/test_jobs.py`）
> 权威：领取、心跳、业务提交、失败与重试；业务结果、outbox 与 done 状态必须同事务。
> 来源：架构母文档 §8；验收项 §21-9 / §21-16 / §21-23。

## 1. 适用模块

`storage/jobs.py`（唯一实现）｜调用方：`tools/*`、未来的 Curator 调度器与索引同步 Worker。

## 2. 输入 / 输出

| 函数 | 输入 | 输出 |
|---|---|---|
| `enqueue` | job_type、payload、`run_after_ms`、`idempotency_key`、`max_attempts` | `job_id`（幂等键冲突时回读既有行，**不重置**其 `run_after_ms`/payload） |
| `claim` | worker_id、`lease_ms`、可选 job_type | 一行任务 + `lease_token`（`secrets.token_hex(16)`），或 `None` |
| `heartbeat` | job_id、`lease_token`、`lease_ms` | `bool`：`WHERE lease_token=? AND lease_until_ms>now` 命中才算续租成功 |
| `complete` | job_id、`lease_token`、`apply(conn)` 回调 | `bool`：业务写入与 `status='done'` 在**同一事务**内提交 |
| `fail` | job_id、`lease_token`、error、可选 `now_ms` | `"retry"` / `"failed"` / `"lost"` |

`now_ms` 一律可注入（逻辑时钟），只有 `complete`/`fail` 允许缺省取当前 UTC 毫秒。

### 记忆队列消费边界

[记忆工作稿](../../src/wxbot_studio/runtime/memory_drafts.py)只接收可重验的可靠成功事件。消费时核对账号群身份、事件和配置版本、启用/暂停状态及租约。判断和起草的每个候选位置都在调用前、采纳前复查，写阶段结果及工作稿时再次核对；模型调用期间不持有工作库写锁。

消费回调只接收内部账号和群范围、候选、模型参数、限量上下文和剩余时限等必要信息，不接收租约令牌或解密密钥。身份或授权变化使在途结果失效，不继续下一位置；租约换代时旧响应不得覆盖新结果。已知消耗保留，未知消耗不填零。工作稿不是正式知识。见[守卫回归](../../tests/runtime/test_memory_consumer_guards.py)。

`admin.app.create_app` 仅装配 [MemoryWorker](../../src/wxbot_studio/runtime/memory_worker.py)，由 `serve` 负责启停和回收。一次只消费一个任务，每次为一个事件创建[模型适配器](../../src/wxbot_studio/runtime/memory_model.py)，不另造第二条备用链。只允许记忆设置明确授权的服务和模型；判断对应 `screen`、起草对应 `curator`，同位置且服务和模型一致才沿用对应账号行参数，时限、窗口及输出取各层共同允许的范围。禁止向未授权目标切换或在主回复中触发工具。

确认钩子遗漏时，后台按工作库私有游标分批补偿，只核对本批轮次。每轮固定当时已确认的最大轮次编号，再从头轮转以覆盖迟确认；写入进度前比较原游标和轮末，跨进程重启可继续。补偿不追收启用前及暂停期间的旧消息，不重新执行已失败任务，不能用不完整回执生成工作稿。

## 3. 失败语义

| 情况 | 结果 |
|---|---|
| 两个 Worker 同时 claim | 只有一个赢（`BEGIN IMMEDIATE` 串行化）；另一个拿到 `None` |
| 租约过期被他人接管 | 旧 token 的 `heartbeat` / `complete` / `fail` 一律失败，**不得**写入任何业务数据 |
| `apply(conn)` 抛异常 | 整体回滚：业务写入与 `status='done'` 都不生效，任务仍 `running`，异常原样上抛由 Worker 决定是否 `fail` |
| `attempts` 未到上限 | 退回 `pending`，`retry_delay_ms = min(600000, 1000×2^(n-1)) + jitter` |
| `attempts` 到上限 | `status='failed'`，保留 `last_error` |
| 租约失效时 Worker 报告失败 | 返回 `"lost"`，**不改动任何行**（区别于「真的到上限了」） |

## 4. 禁止事项

1. 禁止在 `apply(conn)` 之外另开事务写业务表——那会产生「业务已写、状态没变」的分离状态（§21-23 专门验这个）。
2. 禁止用 job_id 或时间戳代替 `lease_token` 做凭证。
3. 禁止「心跳失败还继续干活」：续租失败即视为失去所有权，必须立刻停手。
4. 禁止把 `failed` 当终态悄悄重排队；重排队必须人工或上层显式决定。

## 5. 权威指针

| 主题 | 去处 |
|---|---|
| 表结构 | `docs/contracts/database-schema.md` §2.5；`storage/schema_world.py` 的 `background_jobs` DDL |
| 实现 | `src/wxbot_studio/storage/jobs.py` |
| 验收 | `tests/storage/test_jobs.py`（16 条，含两连接竞争与回滚） |
| 母文档 | §8.1–§8.4 |
