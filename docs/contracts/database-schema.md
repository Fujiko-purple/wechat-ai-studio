# contracts · 数据库 Schema 契约

> 状态：**已落地**（v1 DDL 逐字取自母文档 §4–§6，未做任何改写；v2 与 v3 的增量见 ADR-005、ADR-018）
> 权威：`world.db` / `index.db` 的表、字段、外键、CHECK 约束与索引。**字段语义变更必须同步 ADR 与测试**（母文档 §5 前言）。
> 来源：架构母文档 §4、§5、§6（V1.2 冻结）
> 实现：`src/wxbot_studio/storage/schema_world.py`、`schema_index.py`、`db.py`

---

## 0. 适用模块

当前世界库结构版本为6。版本6加入独立接入控制、不可变预演计划、模拟端凭据、真实导入批次及旧知识原件快照，分别见 [ADR-030](../adr/ADR-030-independent-local-channel.md) 和 [ADR-031](../adr/ADR-031-original-knowledge-archive.md)。全部既有业务表在升级时保留。版本4加入账号媒体表，版本5仅重建 `runtime_receipts` 的 kind 约束，使其接受 `text`、`sticker`、`image`，逐行保留既有回执。见 [ADR-029](../adr/ADR-029-image-rehearsal-receipts.md)。明文图片接入重试记录位于工作库 `studio_media_intake`，不修改消息身份或正式知识。原始素材与原消息绑定仍在世界库。

| 模块 | 用到本契约的哪些部分 |
|---|---|
| `storage` | 全部（建表、迁移、连接 PRAGMA、备份） |
| `ontology` | world.db 全部写入；复合外键与 `objects.version` 是其乐观锁基础 |
| `search` | index.db 全部；FTS5 维护顺序、向量格式、`index_meta` |
| `curator` | `curator_runs` / `proposals` / `proposal_evidence` / `audit_logs` |
| `pipeline` | `turn_traces` / `usage_logs` / `outbox_events`（只写事件） |
| `tools` | `migrate_from_v3.py`（`migration_map`）、巡检脚本（只读） |

---

## 1. 通用约定（母文档 §4）

### 1.1 数据库文件

| 文件 | 类型 | 职责 |
|---|---|---|
| `data/world.db` | SQLite WAL | 唯一权威真源 |
| `data/index.db` | SQLite WAL | FTS5、Chunks、Embeddings、同步游标 |
| `data/world.db.govern.db` | SQLite WAL | 本机私有工作库，记录治理过程、断点、视图与单日草稿。边界见 [ADR-010](../adr/ADR-010-curator-preview.md) |
| `data/incoming.db` | SQLite WAL | 独立上游事件收件箱、持久来源身份和流序号；不代替世界库的已接收消息 |
| `data/backups/` | 目录 | 世界库单独轮转备份，以及手动创建的 `studio-*` 成套备份。后者在存在时包含工作库与独立收件箱，不参与旧备份轮转 |
| `data/tmp/` | 目录 | 临时索引重建、迁移和导出产物 |

### 1.2 每个连接必须显式配置（逐字）

每个 SQLite 连接均须显式配置并检查：

```sql
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;
```

数据库初始化阶段配置：

```sql
PRAGMA journal_mode = WAL;
```

建议权威库使用 `synchronous = FULL`，派生索引库可根据压测使用 `NORMAL`。如果为了性能调整权威库同步级别，必须有明确的断电丢数据风险说明和备份恢复验证，不能只凭主观感觉调整。

连接池或连接工厂必须保证每个新连接都设置 `foreign_keys = ON`。该设置是连接级选项，不可只在建库时执行一次。

**易错点**：`foreign_keys` 是**连接级**选项，不是建库时执行一次就永久生效。连接工厂必须保证每个新连接都设置。

### 1.3 其余约定

- `journal_mode = WAL` 在建库阶段设置；权威库建议 `synchronous = FULL`，派生索引库可按压测用 `NORMAL`。
  若为性能下调权威库同步级别，**必须有断电丢数据风险说明 + 备份恢复验证**，不能凭感觉调。
- `world.db` 与 `index.db` **各自维护独立 Schema 版本**；用 `schema_migrations(version, applied_at, checksum)` 记录。
- 迁移必须可重复检测；**不允许启动时静默重建权威库**。`index.db` 版本或模型不匹配可重建；`world.db` 只能显式可审计迁移。
- 时间：统一 UTC Unix 毫秒 或 ISO-8601 UTC 字符串，**同一张表不得混用**；消息 `ts_ms` 用 Unix 毫秒。
- JSON 字段统一 UTF-8，写入前按 Schema 校验；运行环境确认 JSON1 可用后可为 JSON 文本加 `json_valid()` 检查。
- 所有状态字段必须用 CHECK 限定枚举。
- 正式对象默认**软归档**，普通业务 API 不做物理删除。权威数据清理、隐私删除与普通归档是三种不同操作。

---

## 2. `world.db` 权威库

### 2.1 Schema 基础表（母文档 §5.1）

```sql
CREATE TABLE schema_migrations (
    version     INTEGER PRIMARY KEY,
    applied_at  TEXT NOT NULL,
    checksum    TEXT NOT NULL
);

CREATE TABLE scopes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_type  TEXT NOT NULL CHECK (scope_type IN ('global', 'account', 'group')),
    scope_key   TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL,
    UNIQUE (id, scope_type)
);

CREATE UNIQUE INDEX uq_scopes_single_global
ON scopes(scope_type)
WHERE scope_type = 'global';

CREATE TABLE accounts (
    scope_id      INTEGER PRIMARY KEY,
    scope_type    TEXT NOT NULL DEFAULT 'account' CHECK (scope_type = 'account'),
    account_id    TEXT NOT NULL UNIQUE,
    subject_wxid  TEXT NOT NULL UNIQUE,
    display_name  TEXT NOT NULL,
    enabled       INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    FOREIGN KEY (scope_id, scope_type)
        REFERENCES scopes(id, scope_type) ON DELETE CASCADE
);

CREATE TABLE groups (
    scope_id       INTEGER PRIMARY KEY,
    scope_type     TEXT NOT NULL DEFAULT 'group' CHECK (scope_type = 'group'),
    wx_group_id    TEXT NOT NULL UNIQUE,
    name           TEXT NOT NULL DEFAULT '',
    enabled        INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    settings_json  TEXT NOT NULL DEFAULT '{}',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    FOREIGN KEY (scope_id, scope_type)
        REFERENCES scopes(id, scope_type) ON DELETE CASCADE
);

CREATE TABLE account_groups (
    account_scope_id  INTEGER NOT NULL REFERENCES accounts(scope_id) ON DELETE CASCADE,
    group_scope_id    INTEGER NOT NULL REFERENCES groups(scope_id) ON DELETE CASCADE,
    state             TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'inactive')),
    version           INTEGER NOT NULL DEFAULT 1,
    updated_at        TEXT NOT NULL,
    PRIMARY KEY (account_scope_id, group_scope_id)
);
```

> 初始化时创建**且仅创建一条** Global Scope。
> 应用**不得假定**它是自增 ID 1；必须按 `scope_type = 'global'` 查出实际 ID 并缓存到运行时配置。

### 2.2 Objects 超类型与六大子表（母文档 §5.2）

```sql
CREATE TABLE objects (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    object_type  TEXT NOT NULL CHECK (
        object_type IN ('member', 'work', 'chapter', 'entity', 'meme', 'episode')
    ),
    scope_id     INTEGER NOT NULL REFERENCES scopes(id) ON DELETE RESTRICT,
    status       TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    version      INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    UNIQUE (id, object_type),
    UNIQUE (id, object_type, scope_id)
);

CREATE INDEX idx_objects_scope_status
ON objects(scope_id, status, object_type);

CREATE TABLE members (
    object_id       INTEGER PRIMARY KEY,
    object_type     TEXT NOT NULL DEFAULT 'member' CHECK (object_type = 'member'),
    scope_id        INTEGER NOT NULL,
    scope_type      TEXT NOT NULL DEFAULT 'global' CHECK (scope_type = 'global'),
    wxid            TEXT UNIQUE,
    display_name    TEXT NOT NULL,
    profile_summary TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (object_id, object_type, scope_id)
        REFERENCES objects(id, object_type, scope_id) ON DELETE CASCADE,
    FOREIGN KEY (scope_id, scope_type)
        REFERENCES scopes(id, scope_type) ON DELETE RESTRICT
);

CREATE TABLE group_members (
    group_scope_id        INTEGER NOT NULL REFERENCES groups(scope_id) ON DELETE RESTRICT,
    member_object_id      INTEGER NOT NULL REFERENCES members(object_id) ON DELETE RESTRICT,
    group_nickname        TEXT NOT NULL DEFAULT '',
    group_profile_summary TEXT NOT NULL DEFAULT '',
    recent_status         TEXT NOT NULL DEFAULT '',
    active                INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    version               INTEGER NOT NULL DEFAULT 1,
    updated_at            TEXT NOT NULL,
    PRIMARY KEY (group_scope_id, member_object_id)
);

CREATE TABLE works (
    object_id          INTEGER PRIMARY KEY,
    object_type        TEXT NOT NULL DEFAULT 'work' CHECK (object_type = 'work'),
    scope_id           INTEGER NOT NULL,
    title              TEXT NOT NULL,
    work_type          TEXT NOT NULL DEFAULT 'novel',
    author_object_id   INTEGER REFERENCES members(object_id) ON DELETE RESTRICT,
    overview           TEXT NOT NULL DEFAULT '',
    worldview_summary  TEXT NOT NULL DEFAULT '',
    UNIQUE (object_id, scope_id),
    FOREIGN KEY (object_id, object_type, scope_id)
        REFERENCES objects(id, object_type, scope_id) ON DELETE CASCADE
);

CREATE TABLE chapters (
    object_id       INTEGER PRIMARY KEY,
    object_type     TEXT NOT NULL DEFAULT 'chapter' CHECK (object_type = 'chapter'),
    scope_id        INTEGER NOT NULL,
    work_object_id  INTEGER NOT NULL,
    order_no        REAL NOT NULL DEFAULT 0,
    title           TEXT NOT NULL DEFAULT '',
    content         TEXT NOT NULL,
    chapter_summary TEXT NOT NULL DEFAULT '',
    char_count      INTEGER NOT NULL DEFAULT 0 CHECK (char_count >= 0),
    FOREIGN KEY (object_id, object_type, scope_id)
        REFERENCES objects(id, object_type, scope_id) ON DELETE CASCADE,
    FOREIGN KEY (work_object_id, scope_id)
        REFERENCES works(object_id, scope_id) ON DELETE RESTRICT
);

CREATE INDEX idx_chapters_work_order
ON chapters(work_object_id, order_no, object_id);

CREATE TABLE entities (
    object_id       INTEGER PRIMARY KEY,
    object_type     TEXT NOT NULL DEFAULT 'entity' CHECK (object_type = 'entity'),
    scope_id        INTEGER NOT NULL,
    canonical_name  TEXT NOT NULL,
    entity_type     TEXT NOT NULL,
    domain          TEXT NOT NULL DEFAULT '',
    summary         TEXT NOT NULL DEFAULT '',
    detail          TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (object_id, object_type, scope_id)
        REFERENCES objects(id, object_type, scope_id) ON DELETE CASCADE
);

CREATE TABLE memes (
    object_id       INTEGER PRIMARY KEY,
    object_type     TEXT NOT NULL DEFAULT 'meme' CHECK (object_type = 'meme'),
    scope_id        INTEGER NOT NULL,
    term            TEXT NOT NULL,
    domain          TEXT NOT NULL DEFAULT '',
    meaning         TEXT NOT NULL DEFAULT '',
    usage_context   TEXT NOT NULL DEFAULT '',
    origin_summary  TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (object_id, object_type, scope_id)
        REFERENCES objects(id, object_type, scope_id) ON DELETE CASCADE
);

CREATE TABLE episodes (
    object_id       INTEGER PRIMARY KEY,
    object_type     TEXT NOT NULL DEFAULT 'episode' CHECK (object_type = 'episode'),
    group_scope_id  INTEGER NOT NULL REFERENCES groups(scope_id) ON DELETE RESTRICT,
    start_ts_ms     INTEGER NOT NULL,
    end_ts_ms       INTEGER NOT NULL,
    topic_title     TEXT NOT NULL DEFAULT '',
    summary         TEXT NOT NULL DEFAULT '',
    transcript      TEXT NOT NULL,
    CHECK (end_ts_ms >= start_ts_ms),
    FOREIGN KEY (object_id, object_type, group_scope_id)
        REFERENCES objects(id, object_type, scope_id) ON DELETE CASCADE
);

CREATE INDEX idx_episodes_group_time
ON episodes(group_scope_id, start_ts_ms, end_ts_ms);
```

**这五条是本节的真正约束**：

1. 每个子表都带 `scope_id`，通过复合外键保证子表与父对象作用域一致。
2. Member 通过复合外键固定为 `scope_type = 'global'`。
3. Chapter 的 `scope_id` 与 Work 的 `scope_id` 由复合外键保证相同。
4. Episode 的 `group_scope_id` 同时作为对象 scope，由复合外键原生保证。
5. 父对象必须与子表记录在**同一 Repository 事务**中创建；数据库外键**无法反向**强制每个父对象都有子表行，因此仍须 `check_ontology_integrity()`。

级联方向：`objects → scopes` 是 **RESTRICT**（作用域不可误删）；`objects → 子表` 是 **CASCADE**（对象删除时子表随行）；`chapters → works` 是 **RESTRICT**（Work 不会因删章节而破坏）。

### 2.3 消息事实表、关系、别名与血缘（母文档 §5.3）

```sql
CREATE TABLE messages (
    msg_uid          TEXT PRIMARY KEY,
    server_id        TEXT UNIQUE,
    group_scope_id   INTEGER NOT NULL REFERENCES groups(scope_id) ON DELETE RESTRICT,
    sender_wxid      TEXT NOT NULL DEFAULT '',
    sender_name      TEXT NOT NULL DEFAULT '',
    msg_type         TEXT NOT NULL DEFAULT 'text',
    content          TEXT NOT NULL DEFAULT '',
    raw_payload      TEXT NOT NULL DEFAULT '',
    media_meta_json  TEXT NOT NULL DEFAULT '{}',
    quote_uid        TEXT NOT NULL DEFAULT '',
    ts_ms            INTEGER NOT NULL,
    parse_version    INTEGER NOT NULL DEFAULT 1,
    identity_version INTEGER NOT NULL DEFAULT 1,
    source_local_id  TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL
);

CREATE INDEX idx_messages_group_time
ON messages(group_scope_id, ts_ms);
CREATE INDEX idx_messages_sender_time
ON messages(group_scope_id, sender_wxid, ts_ms);

CREATE TABLE links (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    src_object_id   INTEGER NOT NULL REFERENCES objects(id) ON DELETE RESTRICT,
    relation        TEXT NOT NULL CHECK (
        relation IN ('appears_in', 'related_to', 'origin_of', 'belongs_to', 'mentions')
    ),
    dst_object_id   INTEGER NOT NULL REFERENCES objects(id) ON DELETE RESTRICT,
    note            TEXT NOT NULL DEFAULT '',
    confidence      REAL NOT NULL DEFAULT 1.0 CHECK (confidence >= 0 AND confidence <= 1),
    created_at      TEXT NOT NULL,
    CHECK (src_object_id <> dst_object_id),
    UNIQUE (src_object_id, relation, dst_object_id)
);

CREATE INDEX idx_links_source ON links(src_object_id, relation);
CREATE INDEX idx_links_target ON links(dst_object_id, relation);

CREATE TABLE aliases (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    alias            TEXT NOT NULL,
    target_object_id INTEGER NOT NULL REFERENCES objects(id) ON DELETE RESTRICT,
    scope_id         INTEGER NOT NULL REFERENCES scopes(id) ON DELETE RESTRICT,
    match_mode       TEXT NOT NULL DEFAULT 'substring'
        CHECK (match_mode IN ('substring', 'word_boundary', 'exact')),
    version          INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    UNIQUE (scope_id, alias, target_object_id)
);

CREATE INDEX idx_aliases_scope_alias ON aliases(scope_id, alias);

CREATE TABLE object_sources (
    object_id       INTEGER NOT NULL REFERENCES objects(id) ON DELETE RESTRICT,
    msg_uid         TEXT NOT NULL REFERENCES messages(msg_uid) ON DELETE RESTRICT,
    source_role     TEXT NOT NULL DEFAULT 'evidence'
        CHECK (source_role IN ('chapter_part', 'origin', 'evidence', 'episode_msg', 'member_evidence')),
    source_order    INTEGER NOT NULL DEFAULT 0,
    sharing_approved INTEGER NOT NULL DEFAULT 0 CHECK (sharing_approved IN (0, 1)),
    approved_by     TEXT NOT NULL DEFAULT '',
    approved_at     TEXT,
    created_at      TEXT NOT NULL,
    PRIMARY KEY (object_id, msg_uid, source_role),
    CHECK (
        (sharing_approved = 0 AND approved_at IS NULL)
        OR (sharing_approved = 1 AND approved_at IS NOT NULL)
    )
);

CREATE INDEX idx_object_sources_message ON object_sources(msg_uid);
```

优先级：

1. 若微信 `server_id` 是经 v3 实测确认的全局稳定正整数，则 `msg_uid = 'svr:' + 十进制 server_id`。
2. 复用 `server_id` 时必须校验原记录的 `group_scope_id` 一致；若同一个 server_id 对应不同群，停止自动合并并记录身份冲突。
3. 无 server_id 时使用稳定备用身份。建议哈希输入使用规范化 JSON 数组：

```text
[
  identity_version,
  wx_group_id,
  sender_wxid,
  ts_ms,
  msg_type,
  normalized_content,
  quote_uid,
  media_content_hash,
  source_local_id
]
```

4. `group_scope_id` 是数据库内部自增 ID，不应进入需要跨数据库重建仍稳定的身份哈希；应使用稳定的 `wx_group_id`。
5. `source_local_id` 如果来自 v3 消息表稳定主键，应优先参与备用身份。
6. **重要限制：** 如果数据源没有任何稳定消息 ID、没有高精度时间、没有可区分的消息序号，而两条真实消息的发送者、时间、类型、正文和引用完全相同，那么任何纯内容哈希都无法同时保证“重放幂等”和“区分两条真实消息”。此时必须使用源端行 ID、采集序号或可持久化的碰撞序号；不能宣称仅靠正文哈希绝对无碰撞。
7. `identity_version` 用于未来升级算法；升级时先生成审计映射，不允许静默批量改变既有 `msg_uid`。

##### 5.3.2 媒体策略

- `media_meta_json` 保存类型、MD5/SHA-256（可用时）、微信缓存路径、解码状态和尺寸等元数据。
- 当前不把数 GB 原始媒体重复复制到 wxbot-studio。
- 媒体路径是缓存引用，不保证长期存在；缓存清理后原始媒体可能不可恢复。
- 未来确有永久归档需求时，新增 `media_assets`，不改变现有 messages 身份。

##### 5.3.3 来源与跨作用域规则

- Group 对象的消息来源必须来自同一 Group。
- Account 对象来源消息必须来自该账号通过 `account_groups` 获准读取的群。
- Global 对象引用 Group 消息必须显式经过发布审批，并将 `sharing_approved = 1`、审批人和时间写入 `object_sources` 与审计日志。
- Link 和 Alias 按 §3.5 的 ScopePolicy 规则执行。
- 任何来源关系变更必须与对应对象变更在同一事务内完成；涉及检索可见内容变化时同事务写出 outbox 事件。

### 2.4 Outbox 事件表（母文档 §5.4）

```sql
CREATE TABLE outbox_events (
    seq               INTEGER PRIMARY KEY AUTOINCREMENT,
    aggregate_type    TEXT NOT NULL CHECK (
        aggregate_type IN ('object', 'message', 'alias', 'group_member', 'group', 'account_group')
    ),
    aggregate_id      TEXT NOT NULL,
    event_type        TEXT NOT NULL CHECK (event_type IN ('upsert', 'archive', 'delete')),
    aggregate_version INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT NOT NULL
);

CREATE INDEX idx_outbox_created ON outbox_events(created_at);
```

`aggregate_id` 规范（**消费者按它回读权威库当前状态**）：

| aggregate_type | aggregate_id |
|---|---|
| object | 对象 ID 的十进制字符串 |
| message | 完整 `msg_uid` |
| alias | alias ID 的十进制字符串 |
| group_member | `{group_scope_id}:{member_object_id}` |
| group | group scope ID |
| account_group | `{account_scope_id}:{group_scope_id}` |

事件只代表「某个聚合需要重新同步」，**不是业务数据副本**。删除事件按 aggregate identity 清理派生数据。

### 2.5 持久化后台任务表（母文档 §5.5）

```sql
CREATE TABLE background_jobs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_type         TEXT NOT NULL CHECK (
        job_type IN ('episode_build', 'summary_roll', 'curator_daily', 'media_decode', 'wiki_export')
    ),
    payload_json     TEXT NOT NULL DEFAULT '{}',
    idempotency_key  TEXT NOT NULL UNIQUE,
    status           TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'running', 'done', 'failed')),
    attempts         INTEGER NOT NULL DEFAULT 0,
    max_attempts     INTEGER NOT NULL DEFAULT 3,
    locked_by        TEXT NOT NULL DEFAULT '',
    lease_token      TEXT NOT NULL DEFAULT '',
    lease_until_ms   INTEGER NOT NULL DEFAULT 0,
    heartbeat_at_ms  INTEGER NOT NULL DEFAULT 0,
    run_after_ms     INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE INDEX idx_jobs_pending
ON background_jobs(status, run_after_ms, id);

CREATE INDEX idx_jobs_lease
ON background_jobs(status, lease_until_ms);
```


### 2.6 Curator、提案、证据与审计（母文档 §5.6）

```sql
CREATE TABLE curator_runs (
    run_id            TEXT PRIMARY KEY,
    trigger           TEXT NOT NULL CHECK (trigger IN ('daily', 'manual', 'scheduled')),
    scope_id          INTEGER NOT NULL REFERENCES scopes(id) ON DELETE RESTRICT,
    time_range_json   TEXT NOT NULL DEFAULT '{}',
    charter_version   TEXT NOT NULL,
    model_info_json   TEXT NOT NULL DEFAULT '{}',
    task_description  TEXT NOT NULL DEFAULT '',
    steps_json        TEXT NOT NULL DEFAULT '[]',
    usage_json        TEXT NOT NULL DEFAULT '{}',
    summary           TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'failed', 'cancelled')),
    created_at        TEXT NOT NULL,
    started_at        TEXT,
    finished_at       TEXT
);

CREATE INDEX idx_curator_runs_scope_time
ON curator_runs(scope_id, created_at);

CREATE TABLE proposals (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id            TEXT REFERENCES curator_runs(run_id) ON DELETE RESTRICT,
    action_type       TEXT NOT NULL CHECK (
        action_type IN (
            'create_object', 'update_object', 'archive_object',
            'add_alias', 'remove_alias', 'add_link', 'remove_link',
            'add_source', 'merge_chapters', 'reorder_chapters'
        )
    ),
    target_object_id  INTEGER REFERENCES objects(id) ON DELETE RESTRICT,
    base_version      INTEGER,
    idempotency_key   TEXT NOT NULL UNIQUE,
    payload_json      TEXT NOT NULL,
    diff_json         TEXT NOT NULL DEFAULT '{}',
    rationale         TEXT NOT NULL DEFAULT '',
    review_status     TEXT NOT NULL DEFAULT 'pending'
        CHECK (review_status IN ('pending', 'approved', 'rejected', 'conflict', 'reverted')),
    reviewed_by       TEXT NOT NULL DEFAULT '',
    review_note       TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    reviewed_at       TEXT
);

CREATE INDEX idx_proposals_status_time
ON proposals(review_status, created_at);

CREATE TABLE proposal_evidence (
    proposal_id  INTEGER NOT NULL REFERENCES proposals(id) ON DELETE RESTRICT,
    msg_uid      TEXT NOT NULL REFERENCES messages(msg_uid) ON DELETE RESTRICT,
    evidence_role TEXT NOT NULL DEFAULT 'support',
    excerpt      TEXT NOT NULL DEFAULT '',
    source_order INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (proposal_id, msg_uid, evidence_role)
);

CREATE TABLE audit_logs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id      INTEGER REFERENCES proposals(id) ON DELETE RESTRICT,
    actor_type       TEXT NOT NULL CHECK (actor_type IN ('owner', 'admin', 'curator_system', 'migration')),
    actor_id         TEXT NOT NULL DEFAULT '',
    action           TEXT NOT NULL,
    target_object_id INTEGER NOT NULL REFERENCES objects(id) ON DELETE RESTRICT,
    from_version     INTEGER,
    to_version       INTEGER NOT NULL,
    before_json      TEXT NOT NULL DEFAULT '{}',
    after_json       TEXT NOT NULL DEFAULT '{}',
    reverted_from    INTEGER REFERENCES audit_logs(id) ON DELETE RESTRICT,
    created_at       TEXT NOT NULL
);

CREATE INDEX idx_audit_target_time
ON audit_logs(target_object_id, created_at);
```

**规则（逐条不可协商）**：

- `audit_logs` 采用**追加写**；业务层不提供 UPDATE / DELETE API。
- SQLite 文件本身不提供面向应用用户的细粒度表权限，因此「不可变」是由 Repository API + 审计检查 + 备份保护共同实现；**不宣称**数据库文件被本机管理员无法修改。
- `target_object_id` 用 RESTRICT，普通对象物理删除会被审计链阻止；默认软归档。
- 新建对象提案的 `target_object_id` 可为空；审批时在同一事务中创建对象、子表、来源、outbox 和 audit。
- 审批必须比较 `objects.version == proposals.base_version`；**创建型提案使用明确的「目标不存在」语义，不虚构版本号**。
- 回滚是补偿操作：恢复目标字段并**增加新版本**，追加新 audit log，**不删除原审计行**。

### 2.7 TurnTrace 与 Usage（母文档 §5.7）

```sql
CREATE TABLE turn_traces (
    trace_id          TEXT PRIMARY KEY,
    account_scope_id  INTEGER NOT NULL REFERENCES accounts(scope_id) ON DELETE RESTRICT,
    group_scope_id    INTEGER NOT NULL REFERENCES groups(scope_id) ON DELETE RESTRICT,
    trigger_msg_uid   TEXT REFERENCES messages(msg_uid) ON DELETE RESTRICT,
    status            TEXT NOT NULL CHECK (status IN ('started', 'completed', 'failed', 'cancelled')),
    trace_json        TEXT NOT NULL DEFAULT '{}',
    started_at        TEXT NOT NULL,
    finished_at       TEXT
);

CREATE INDEX idx_turn_traces_group_time
ON turn_traces(group_scope_id, started_at);

CREATE TABLE usage_logs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id       TEXT REFERENCES turn_traces(trace_id) ON DELETE RESTRICT,
    curator_run_id TEXT REFERENCES curator_runs(run_id) ON DELETE RESTRICT,
    stage          TEXT NOT NULL,
    provider       TEXT NOT NULL DEFAULT '',
    model          TEXT NOT NULL DEFAULT '',
    input_tokens   INTEGER NOT NULL DEFAULT 0,
    output_tokens  INTEGER NOT NULL DEFAULT 0,
    latency_ms     INTEGER NOT NULL DEFAULT 0,
    estimated_cost REAL,
    usage_json     TEXT NOT NULL DEFAULT '{}',
    created_at     TEXT NOT NULL
);

CREATE INDEX idx_usage_trace ON usage_logs(trace_id, stage);
CREATE INDEX idx_usage_time ON usage_logs(created_at);
```

Trace 必须脱敏：不写 API Key、访问令牌、账户密码或不必要的个人敏感信息。完整原文以 `msg_uid` 引用，**不重复复制进 Trace**。

### 2.8 v3 迁移映射（母文档 §5.8）

```sql
CREATE TABLE migration_map (
    source_system  TEXT NOT NULL,
    source_table   TEXT NOT NULL,
    source_pk      TEXT NOT NULL,
    target_type    TEXT NOT NULL,
    target_id      TEXT,
    source_hash    TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL CHECK (
        status IN ('mapped', 'needs_review', 'skipped', 'archived', 'failed')
    ),
    note           TEXT NOT NULL DEFAULT '',
    migrated_at    TEXT NOT NULL,
    PRIMARY KEY (source_system, source_table, source_pk)
);
```

该表保证迁移可重复执行、可解释每条旧数据的去向，**避免靠标题或内容猜测是否已迁移**。

### 2.9 必需查询路径与索引（母文档 §5.9）


除前文定义的索引外，M0 至少检查以下查询路径：

- `objects(scope_id, status, object_type)`
- `chapters(work_object_id, order_no)`
- `aliases(scope_id, alias)`
- `links(src_object_id, relation)`、`links(dst_object_id, relation)`
- `object_sources(msg_uid)`
- `messages(group_scope_id, ts_ms)`、`messages(group_scope_id, sender_wxid, ts_ms)`
- `outbox_events(seq)`（主键已覆盖）
- `background_jobs(status, run_after_ms)`、`background_jobs(status, lease_until_ms)`
- `proposals(review_status, created_at)`

---

### 2.10 v2 增量：Outbox 死信账本（ADR-005，2026-12-10 批准）

仅**新增**一张表，不改动 §2.1–§2.9 的任何字段。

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
```

用途：当某条 `outbox_events` 事件连续 `dead_letter_max_attempts` 次处理失败时，先写死信、再跳过该 seq，避免整条索引流水线永久停摆（ADR-005 §2 的毒丸场景）。

规则：

- `seq` 对应 `outbox_events.seq`，一对一。
- 已跳过但未解决的死信会让 `check_outbox_cursor_integrity()` 的 C6 报 **error**。
- 回补流程：修好数据 → `tools/replay_dead_letter.py --seq N` → 重新投递一条 upsert 事件并写 `resolved_by`/`resolved_at`。

---

### 2.11 连续接收和回执（结构版本 3）

按 [ADR-018](../adr/ADR-018-runtime-checkpoints.md) 增加下表与按群和来源编号区分的消息索引。精确约束见 [DDL_V3](../../src/wxbot_studio/storage/schema_world.py)。结构版本号与线上项目 v3 无关。版本 2 的正式库仍可供只读管理台使用。打开页面和读取体检不会执行迁移。

| 表 | 约束与含义 |
| --- | --- |
| `runtime_channels` | 一个群一个账号，外键绑定有效的账号群对。账号身份、绑定版本和输入源单独核验。首次观察末端与最后已提交位置分别记序号和摘要 |
| `runtime_turns` | 一条原消息最多进入一次队列，同群同来源序号唯一。排队、计算、分段投递、仅模拟、待人工核对、跳过、失败和明确确认分开。运行中的提交须检查租约凭据 |
| `runtime_receipts` | 每轮同一段序号只能登记一次，回执键唯一。只存段类型、内容摘要和状态。模拟回执不证明实际送达 |

### 2.12 账号素材结构版本 4

按 [ADR-024](../adr/ADR-024-account-media.md) 增加 `media_assets`、`media_preferences`、`media_message_refs`、`media_simulations`，精确字段与约束由 [schema_media.DDL](../../src/wxbot_studio/storage/schema_media.py) 定义。图片字节和元数据同事务入世界库，素材按账号隔离，关联指向已有群消息，模拟记录按操作编号去重。

实际 Studio 从版本 2 经 3 升至 4 前创建成套备份，升级后核验旧表内容、完整性及外键。备份恢复包含全部媒体表。打开页面仍不自动执行世界库迁移。

## 3. `index.db` 派生索引

### 3.1 核心原则（逐字）

1. `index.db` 不保存权威业务状态，不承担对象是否存在、是否归档的最终判定。
2. `index.db` 不建立指向 world.db 的外键；SQLite 普通外键不能跨数据库文件。所有跨库关联由 Syncer 从一致的 world.db 快照写入，并由重建/同步巡检验证。
3. 索引中保存的 `scope_id`、对象 ID 和消息 UID 来自 world.db，只作筛选与定位。
4. 每个 chunk 必须能定位到父对象、消息或 Episode。
5. FTS、chunks、embeddings 和 `synced_seq` 的写入必须在同一个 index.db 事务中完成。

### 3.2 DDL（母文档 §6.2）

```sql
CREATE TABLE index_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE chunks (
    chunk_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_type       TEXT NOT NULL CHECK (parent_type IN ('object', 'message', 'episode')),
    parent_id         TEXT NOT NULL,
    scope_id          INTEGER NOT NULL,
    chunk_ord         INTEGER NOT NULL,
    header            TEXT NOT NULL DEFAULT '',
    body              TEXT NOT NULL,
    tokenized_text    TEXT NOT NULL,
    token_count       INTEGER NOT NULL CHECK (token_count > 0),
    source_version    INTEGER NOT NULL DEFAULT 1,
    content_hash      TEXT NOT NULL,
    chunker_version   TEXT NOT NULL,
    tokenizer_version TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    UNIQUE (parent_type, parent_id, chunk_ord, chunker_version)
);

CREATE INDEX idx_chunks_parent
ON chunks(parent_type, parent_id, chunk_ord);
CREATE INDEX idx_chunks_scope
ON chunks(scope_id, parent_type);

CREATE VIRTUAL TABLE fts_chunks USING fts5(
    tokenized_text,
    content='chunks',
    content_rowid='chunk_id',
    tokenize='unicode61 remove_diacritics 0'
);

CREATE TABLE message_docs (
    doc_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    msg_uid          TEXT NOT NULL UNIQUE,
    group_scope_id   INTEGER NOT NULL,
    ts_ms            INTEGER NOT NULL,
    tokenized_content TEXT NOT NULL,
    source_version   INTEGER NOT NULL DEFAULT 1,
    content_hash     TEXT NOT NULL
);

CREATE INDEX idx_message_docs_group_time
ON message_docs(group_scope_id, ts_ms);

CREATE VIRTUAL TABLE fts_messages USING fts5(
    tokenized_content,
    content='message_docs',
    content_rowid='doc_id',
    tokenize='unicode61 remove_diacritics 0'
);

CREATE TABLE episode_docs (
    doc_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    episode_object_id TEXT NOT NULL UNIQUE,
    group_scope_id    INTEGER NOT NULL,
    start_ts_ms       INTEGER NOT NULL,
    tokenized_content TEXT NOT NULL,
    source_version    INTEGER NOT NULL DEFAULT 1,
    content_hash      TEXT NOT NULL
);

CREATE INDEX idx_episode_docs_group_time
ON episode_docs(group_scope_id, start_ts_ms);

CREATE VIRTUAL TABLE fts_episodes USING fts5(
    tokenized_content,
    content='episode_docs',
    content_rowid='doc_id',
    tokenize='unicode61 remove_diacritics 0'
);

CREATE TABLE embeddings (
    chunk_id       INTEGER NOT NULL REFERENCES chunks(chunk_id) ON DELETE CASCADE,
    model_id       TEXT NOT NULL,
    model_revision TEXT NOT NULL,
    dimension      INTEGER NOT NULL CHECK (dimension > 0),
    dtype          TEXT NOT NULL DEFAULT 'float32' CHECK (dtype = 'float32'),
    vector_data    BLOB NOT NULL,
    created_at     TEXT NOT NULL,
    PRIMARY KEY (chunk_id, model_id, model_revision),
    CHECK (length(vector_data) = dimension * 4)
);

CREATE INDEX idx_embeddings_model
ON embeddings(model_id, model_revision, dimension);
```

### 3.3 FTS5 外部内容表维护（逐字）


FTS5 使用 external-content 模式，避免在 FTS 虚表中重复保存全部正文，但外部内容表更新不会自动同步 FTS 索引，因为本项目不依赖触发器。因此 IndexSyncer 必须显式执行 FTS5 的 insert/delete 命令。

新增或更新 chunk 的事务步骤：

1. 找到旧 chunk；若存在，使用旧 `chunk_id` 和旧 `tokenized_text` 向 `fts_chunks` 发出 delete 命令。
2. upsert `chunks` 行。
3. 使用新 `chunk_id` 和新 `tokenized_text` 向 `fts_chunks` 发出 insert 命令。
4. 删除旧 embedding，或按模型版本保留需要的版本。
5. 重新生成 embedding 并写入 `embeddings`。
6. 更新 `index_meta.synced_seq`。
7. 同一事务提交。

`message_docs` / `fts_messages` 和 `episode_docs` / `fts_episodes` 使用相同维护原则。

删除时先取得旧文档内容和 doc_id，再向 FTS 虚表发出 delete 命令，最后删除普通内容表记录。不能只删除普通内容表而忘记 FTS 索引。

### 3.4 向量格式

- `vector_data` 使用**连续 little-endian float32 BLOB**；`dtype` 只允许 `float32`。
- `dimension` 必须与模型输出一致；写入时校验 `length(vector_data) = dimension * 4`（DDL 已用 CHECK 兜住）。
- 加载内存矩阵：`numpy.frombuffer(..., dtype='<f4')`，按稳定的 `chunk_id` 顺序建立矩阵与 ID 映射。
- 余弦计算前检查**范数、NaN、Inf 和维度**；异常向量不得进入在线排序。
- 模型变更由 `embedding_model_id` / `embedding_model_revision` / `vector_dimension` 判定是否重建。

### 3.5 Index Meta 必备键

```text
schema_version
synced_seq
embedding_model_id
embedding_model_revision
vector_dimension
chunker_version
tokenizer_version
message_index_policy_version
last_full_rebuild_at
```

### 3.6 Token 感知切片与中文 FTS

#### 6.6 Token 感知切片

- 450 字是初始目标，不是硬性字符上限。
- 用当前 Embedding 模型真实 Tokenizer 对 `header + body` 计算 Token，且包含模型要求的特殊 Token。
- 默认安全上限为 480 Token，但只有在实际加载模型的 `max_seq_length >= 512` 时才能使用该值；否则按模型实际最大长度减去安全余量计算。
- 超长段落按自然段、句子边界递归拆分，不允许静默截断。
- 60～80 字重叠是初始策略，最终按 Token 和语义边界调优。
- chunk 必须保存 `chunker_version`、`tokenizer_version`、`source_version` 和内容哈希。

#### 6.7 中文 FTS 预分词与高亮

- Python 端统一处理连续 ASCII/数字整词与 CJK 2-gram。
- 索引端和查询端必须使用同一个 tokenizer 实现及版本。
- 预分词结果使用空格隔开，再交给 FTS5 `unicode61`。
- FTS5 命中用于找候选和计算 BM25；最终高亮片段基于原文及查询实词二次定位，不通过简单删除分词空格来还原。
- 无法精确定位的高亮不得伪造字符范围；可以返回无高亮 snippet 并记录 reason code。

---

## 4. 失败语义（约束被违反时上层必须怎么反应）

| 约束 | 触发场景 | 期望行为 |
|---|---|---|
| 复合外键 `(id, object_type, scope_id)` | 子表与父对象的类型或 scope 不符 | 数据库拒绝；Repository 抛 `OntologyViolation`；**不得重试、不得降级写入** |
| `scopes(id, scope_type)` 复合外键 | 引用不存在的 scope | 同上 |
| `uq_scopes_single_global` | 创建第二条 Global Scope | 数据库拒绝；`check_scope_integrity()` 报 error |
| `chapters → works` 复合外键 | 把章节挂到其他群的作品 | 拒绝；属 ScopePolicy 违规 |
| `object_sources` CHECK | `sharing_approved=1` 但 `approved_at IS NULL` | 拒绝；全局发布必须带审批时间 |
| `links` CHECK | `src_object_id = dst_object_id` 或重复三元组 | 拒绝 |
| `objects.version` CHECK | 版本被写成 0 | 拒绝 |
| `embeddings` CHECK | 字节长度 ≠ `dimension * 4` | 拒绝，不得写入损坏向量 |
| FTS5 维护遗漏 | 只改普通表、没发 FTS delete/insert | **不是数据库错误** → 必须由一致性测试（§21-25）与 `check_index_integrity()` 发现 |
| 跨库关联 | index.db 引用 world.db 的行 | **无外键保护** → 只能靠 Syncer 与巡检验证 |

业务层错误码建议：`OntologyViolation` / `ScopeDenied` / `VersionConflict` / `IndexStale`。

---

## 5. 禁止事项

1. **不得**为性能去掉复合外键或 `objects` 的双 UNIQUE。
2. **不得**只在建库时执行一次 `PRAGMA foreign_keys = ON`。
3. **不得**在 `index.db` 建指向 `world.db` 的外键，也不得依赖 `ATTACH` 实现跨库事务。
4. **不得**用触发器代替 `IndexSyncer` 维护 FTS（本项目的 FTS 维护是显式的）。
5. **不得**在 `index.db` 保存「对象是否存在 / 是否归档」的权威判定。
6. **不得**写入 `messages` 而不在同事务写 `outbox_events`。
7. **不得**物理删除被 `object_sources` / `audit_logs` / `proposal_evidence` 引用的行（RESTRICT 会拦，绕过 Repository 直写 SQL 属违规）。
8. **不得**在同一张表混用毫秒与 ISO 字符串表示时间。
9. **不得**改消息身份算法而不升 `identity_version` 并生成审计映射（禁止静默批量改 `msg_uid`）。
10. **不得**在 `index.db` 用 float64 或变长向量编码。

---

## 6. 权威指针

| 内容 | 位置 |
|---|---|
| 本文 DDL 的唯一来源 | 架构母文档 §4、§5、§6 |
| 建表实现 | `src/wxbot_studio/storage/schema_world.py`、`schema_index.py` |
| 连接与 PRAGMA | `src/wxbot_studio/storage/db.py` |
| 一致性巡检 | `tools/check_scope_integrity.py`、`tools/check_ontology_integrity.py`（另有 `check_index_integrity` / `check_outbox_cursor_integrity`，母文档 §21） |
| 成套备份与独立验证 | [工具](../../tools/studio_snapshot.py)与[运维说明](../runbooks/ops-and-troubleshooting.md)。后台任务未结束、两库读快照变化或重要检查失败时不发布新备份。恢复命令只创建新目录 |
| 同步与重建协议 | `docs/contracts/outbox-sync.md` |
| 测试 | `tests/storage/`、`tests/fault_injection/` |

---

## 7. 验收对照（母文档 §21 与本契约的对应关系）

| §21 项 | 验证的 Schema 元素 |
|---|---|
| 1 | 复合外键：引用不存在 `scope_id` |
| 2 | `object_type` CHECK + 子表复合外键 |
| 3 | `objects.id` 主键（一 id 一子表） |
| 4 | `object_sources` / `audit_logs` 的 RESTRICT |
| 12 | `PRAGMA integrity_check` / `foreign_key_check` |
| 13 | 只有 objects 缺子表 —— 由 `check_ontology_integrity()` 发现 |
| 14 | `episodes` 复合外键（group_scope 与对象 scope 一致） |
| 17 | `uq_scopes_single_global` |
| 18 | `episodes` CASCADE |
| 19 | `chapters → works` RESTRICT + 专用递归清理事务 |
| 20 | Member 的 `scope_type='global'` 复合外键 |
| 25 | FTS 与普通表一致性（`fts_chunks` 等 external-content 维护） |

## 离线存档同步进度

治理工作库中的 `studio_archive_sync` 在首次提交时建立，以来源种类、账号和群为联合主键，保存来源身份摘要、绑定版本、位置和末端锚点、上条消息标识、已核对的本地行号、时间和修订号。发现不建表。工作库事务内校验进度版本，先提交世界库中的消息与 outbox，随后保存进度。中断可去重重放，不推进接收器或投递队列。索引追赶失败可再次检查新增，遇未完成的知识事件不得跳过。备份与恢复须成套包含治理工作库。见 [ADR-034](../adr/ADR-034-archive-sync.md)。

## Studio 私有配置迁入

适用管理台、搜索服务与本机迁入工具。`world.db.govern.db` 中的 `studio_imports` 以授权账号、种类和版本保存加密的提示词迁移稿。`studio_services` 中的搜索凭据按账号与固定接口隔离，`studio_search` 按版本保存独立设置。`studio_search_cache` 与 `studio_search_counts` 按群身份隔离公开缓存和每日额度。表由 `storage/worklog.py` 的 `CONSOLE` 管理，缺表的早期库读取时按未配置处理。不能反写旧程序、从索引恢复配置或将密文转存为明文。见 [ADR-022](../adr/ADR-022-settings-import-and-search.md)。
