# ADR-005 · Outbox 死信账本（毒丸事件）

> 状态：**Accepted**（2026-12-10 owner 批准，world.db 已升到 v2）
> 日期：2026-12-10
> 决策者：项目 owner
> 关联：`docs/contracts/outbox-sync.md`、`docs/contracts/background-jobs.md`、`docs/contracts/database-schema.md`（§2.4）、ADR-001

---

## 1. 背景

母文档为「后台任务」和「事件消费」设计了两套完全不同的可靠性模型：

| | `background_jobs`（§8.4） | Outbox 事件消费（§7.2） |
|---|---|---|
| 重试计数 | `attempts` ✅ | 无 ❌ |
| 重试上限 | `max_attempts`（默认 3）✅ | 无 ❌ |
| 失败终态 | `status='failed'` + `last_error` ✅ | 无（只有一个整数 `synced_seq`）❌ |
| 人工可见 | 管理台可看失败原因、手动重试、取消 ✅ | 只能看游标差多少，看不出为什么 ❌ |

§7.2 第 7 条写的失败语义是「整个 index.db 事务回滚，游标不前进，下一次从旧游标重放」。
这在**瞬时失败**（锁竞争、磁盘忙）下完全正确，但在**永久失败**下会变成死锁：游标永远停在 N-1，后面所有事件全部积压，而且没有任何错误浮出水面。

## 2. 具体卡死场景

```
Syncer 处理 seq = 100，事件内容为「object 42 变了」

  1. 回读 world.db 的 object 42        ← 抛异常（对象被受控清理物理删除 / 数据损坏 / payload 与 Schema 不符）
  2. index.db 事务回滚
  3. synced_seq 停在 99
  4. 下次从 99 重放 → 再次读到 100 → 再次抛异常
  5. 无限循环
```

**线上表现不是报错，而是「怎么最近的消息搜不到了」**：seq 101、102、103… 全部积压；
§7.4 又规定「初期不主动清理 outbox」，所以积压会持续增长，直到有人去看运维页。

### 哪些原因会造成「永久」失败

| 原因 | 是否被 §7.2-3 覆盖 |
|---|---|
| 对象已归档 / 已删除（正常路径） | ✅ 覆盖了（按 aggregate identity 清理派生数据） |
| 对象被受控清理事务物理删除，但事件仍存在 | ❌ |
| `object_sources` 引用的 `msg_uid` 不存在 | ❌ |
| 数据被绕过 Repository 直接写坏 | ❌ |
| payload 与当前 Schema 不符（字段被删/类型变了） | ❌ |
| `alias` / `group_member` / `group` / `account_group` 的聚合找不到 | ❌（§7.2-3 只写了 object） |
| 写派生表时撞上唯一约束（理论上不该发生，实际会发生） | ❌ |

## 3. 必须回答的两个问题

1. 一条事件永远处理不了时，**索引该继续前进还是原地卡死**？
2. 如果继续前进，**代价如何被记录、被看见、被回补**？

## 4. 选项

| 选项 | 做法 | 优点 | 代价 |
|---|---|---|---|
| **A. 无限重试**（当前 §7.2 字面语义） | 卡住就重放，永不跳过 | 绝不丢一致性；实现最简单 | 一条坏事件让**整个索引永久停摆**，且静默 |
| **B. 死信账本 + 显式跳过** | N 次失败后写一条 dead letter，游标跳过该条继续 | 可用性优先；损失记账、可审计、可回补 | 需要新表与运维流程；存在「短时间内数据不完整」的窗口 |
| **C. 整批停顿 + 人工介入** | 卡住就停，等人修完再手动放行 | 最保守 | 和 A 的区别只是「有人看见」，故障恢复时间更长 |
| **D. 自动修数据** | 检测到异常就自动重建该聚合 | 全自动 | 自动改权威数据，违反 §9.2「不得静默自动修复权威数据」 |

## 5. 决策

**选 B。** 三条硬约束：

1. **跳过必须显式**：先写 dead letter，再推进游标，顺序不可颠倒。
2. **跳过必须可审计**：记录 `seq / aggregate_type / aggregate_id / attempts / reason_code / detail / 时间`。
3. **跳过必须可回补**：修好数据后，可按 aggregate 重新投递一次并标记 `resolved_at`。

**不允许**：捕获异常后直接 `continue`（那样等于把数据静默丢掉，比 A 更糟）。

## 6. 需要的 Schema 变更（world.db v1 → v2）

```sql
CREATE TABLE sync_dead_letters (
    seq            INTEGER PRIMARY KEY,          -- 对应 outbox_events.seq
    aggregate_type TEXT NOT NULL CHECK (
        aggregate_type IN ('object', 'message', 'alias', 'group_member', 'group', 'account_group')
    ),
    aggregate_id   TEXT NOT NULL,
    attempts       INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    reason_code    TEXT NOT NULL,                -- 与 §16.2 同风格，稳定字符串
    detail         TEXT NOT NULL DEFAULT '',     -- 脱敏后的错误摘要，不写正文
    first_seen_at  TEXT NOT NULL,
    last_try_at    TEXT NOT NULL,
    resolved_by    TEXT NOT NULL DEFAULT '',
    resolved_at    TEXT,
    -- 已解决的死信必须写清是谁处理的
    CHECK ((resolved_at IS NULL) OR (resolved_at IS NOT NULL AND resolved_by <> ''))
);

CREATE INDEX idx_dead_letters_unresolved
ON sync_dead_letters(resolved_at, seq);
```

**为什么放 world.db 而不是 index.db**：这是「权威事件流」的账本；index.db 是可丢弃的，账本必须比索引活得久。

## 7. 消费策略

```text
for each batch:
    for each event in batch:
        try:
            处理并写索引
        except 可重试错误:
            attempts += 1; 回滚本批; 不推进游标; 稍后整批重放
        except 永久错误:
            attempts += 1
            if attempts >= dead_letter_max_attempts:
                写 sync_dead_letters(seq, ..., reason_code, attempts)
                跳过该事件，继续处理后续事件
            else:
                回滚本批; 不推进游标; 稍后重放（保留 attempts 计数）
    提交：索引变更 + synced_seq 同一事务
```

注意「attempts 必须持久化」——不能只放在内存里，否则进程重启后计数归零，永远达不到上限。
建议把 attempts 也记在 `sync_dead_letters` 的草稿行（`resolved_at IS NULL` 且 `attempts` 递增），而不是新加一张表。

**reason_code 建议**：`event_aggregate_missing` / `event_payload_invalid` / `derive_constraint_conflict` / `derive_unknown_error`。

## 8. 巡检项：`check_outbox_cursor_integrity()`

母文档 §21 在固定检查里列了这个函数名，但**全文没有定义它要检查什么**。这里补齐 6 条：

| # | 检查 | 判定 | 级别 |
|---|---|---|---|
| C1 | `synced_seq > max(outbox.seq)` | 索引领先于权威库，说明数据错乱或被回滚过 | **error** |
| C2 | `max(outbox.seq) − synced_seq > lag_warn_events` | 同步积压超阈值 | warning |
| C3 | `max(seq) − min(seq) + 1 ≠ count(seq)` | 事件序号有空洞（被人删过 outbox） | warning |
| C4 | `index.chunks.parent_id` 在 world 中查不到对应 object / message / episode | 索引孤儿（正是 v3 那 349 条停用向量） | **error** |
| C5 | world 中 `status='archived'` 的对象仍出现在索引里 | 归档未下架 | **error** |
| C6 | `sync_dead_letters` 中存在 `resolved_at IS NULL` 且 `seq >= synced_seq` 的行 | 死信没有被真正跳过，游标仍被卡住 | **error** |

输出格式与 `check_scope_integrity()` 保持一致：机器可读 JSON，`{ok, errors[], warnings[], stats{}}`。
**error 默认阻止写入服务**（§9.2 的原则）。

## 9. 后果

### 正面

- 一条坏事件不再能让索引永久停摆；可用性从「全部或全无」变成「有损但可控」。
- 损失被记账：能回答「哪条事件被跳过了、为什么、什么时候」。
- 与 §8.4 的任务失败模型对称：任务有 `failed`，事件有 `dead_letter`。

### 我们接受的代价

- 存在**短暂数据不完整窗口**：被跳过的那条聚合在修好前不在索引里。
- 需要新增一张表、一次迁移、一个运维页入口、一个回补工具。
- 死信若不及时处理会堆积，变成新的技术债；因此 C6 必须是 **error** 而不是 warning。

## 10. 不可回退边界

1. 捕获异常后静默 `continue`（无死信、无日志）。
2. 先推进游标再写死信（崩溃时会丢账）。
3. `attempts` 只存在内存里。
4. 允许「自动修复权威数据」来消除死信。
5. 把死信表放进 index.db（跟着索引一起被删掉）。

## 11. 验证信号

| 信号 | 判定 |
|---|---|
| 注入一条必然失败的事件 | 5 次后写入死信，游标跨过它继续前进，后续事件正常入索引 |
| 注入一条瞬时失败（模拟锁冲突） | 不死信，整批回滚重放，最终成功 |
| 死信未处理 | C6 报 error，服务拒绝写入（符合 §9.2 原则） |
| 回补演练 | 修好数据 → 重新投递 → `resolved_at` 有值 → C6 转绿 |
| §21-6 / §21-7 / §21-22 | 原有崩溃恢复与重建水位测试不得回归 |

## 12. 待补

- ~~需要 owner 批准 Schema v2 迁移~~ → **2026-12-10 已批准并落地**：`schema_world.WORLD_SCHEMA_VERSION = 2`，`MIGRATIONS` 逐步应用，`sync_dead_letters` 已建表，C6 已启用。
- 死信回补工具（`tools/replay_dead_letter.py`）的接口未定。
- `lag_warn_events` 的默认值（当前 1000）需要用真实写入速率标定。
- 运维页需要新增「同步健康」区块：游标差、死信数、最近一条死信原因。
