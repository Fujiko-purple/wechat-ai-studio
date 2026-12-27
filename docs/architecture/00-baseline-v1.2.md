# wxbot-studio · 架构总蓝图与实施计划

**版本：V1.2 最终冻结基线 + 完整实施规格**
**状态：架构冻结；完成本文定义的 M0 前置检查后进入 M0 编码**
**项目名称：** `wxbot-studio`（Python 包名 `wxbot_studio`）
**建议落点：** `./wechat-ai-studio/`（独立 Git 仓库，开发期零修改 v3）
**现网基线：** `wechat-ai-bot-v3`（只读参照；保留端口 / 保留端口 生产实例保持不变）
**目标场景：** 个人本地自用为主，兼顾未来朋友本地部署；单机 Python 3.13 + SQLite + 本地轻量 BGE 模型，不依赖外部数据库或 GPU。

> 本文将总体架构、数据库 Schema、跨模块接口、同步协议、后台任务协议、安全边界、迁移策略和验收标准合并为一份可直接指导实施的基线文档。本文中的性能数字是待实测目标，不是已验证结果；Schema 和协议必须以自动化测试为准。

---

## 0. 文档范围、目标与非目标

### 0.1 本次重构要解决的问题

1. 避免把大量群聊历史、重复检索结果和长篇正文无差别塞入主回复上下文，解决 v3 出现的超大 Token 输入与长响应问题。
2. 将群聊中的成员、作品、章节、人物实体、群梗和情景记忆组织成可理解、可维护、可追溯的知识结构。
3. 将权威业务数据与可丢弃的检索索引分离，支持索引重建、故障恢复和模型升级。
4. 将知识整理从实时回复链路中拆出，由 Curator Agent 提交提案、人工审批后落库。
5. 让每轮回复、每次检索和每次治理执行都有可解释的结构化记录。
6. 在不破坏 v3 生产实例的前提下，逐阶段完成迁移、影子验证和切换。

### 0.2 明确不做的事情

- 不引入 Neo4j、Milvus、Redis、Kafka 等额外服务；当前阶段以 SQLite 和进程内组件满足单机部署需求。
- 不把主回复模型改造成全权 Agent；主回复不挂工具、不写库、不执行检索。
- 不允许 Curator Agent 直接修改正式知识对象。
- 不承诺图片、语音、视频等媒体二进制永久归档；当前媒体策略是引用微信本地缓存并按需解码。
- 不建设复杂的企业级多角色 RBAC；但本地管理台仍须具备请求来源校验和远程访问保护。
- 不在开发阶段修改 v3 的任何文件、数据库、端口或运行配置。

### 0.3 关键架构决策

| 决策 | 结论 | 原因 |
|---|---|---|
| 权威存储 | `world.db` | 唯一业务真源，负责事务、血缘、审计和任务状态 |
| 检索存储 | `index.db` | 可删除、可重建的派生读模型 |
| 关系模型 | `scopes` + `objects` 超类型 + 六大子类型 | 统一身份、关系约束和作用域管理 |
| 在线回复 | 路线 B 纯净主回复 | 将检索、路由、预算与自然语言表达分离 |
| 知识治理 | Curator + Proposal-First | AI 提议、人类审批、版本冲突保护 |
| 异步任务 | SQLite 持久化队列 + 租约 | 进程崩溃后能够恢复 |
| 运行模式 | 单机本地优先 | 降低部署和运维复杂度 |
| v3 迁移 | 只读迁移 + 影子运行 + 水位线切换 | 保留现网和回退能力 |

---

## 1. 核心设计哲学（五条架构铁律）

### 1.1 全链路透明与可追溯

- **数据血缘可知：** 本体对象通过规范化 `object_sources`、提案记录和 `audit_logs` 回溯到原始消息、人工修改和治理批次。
- **检索过程可解释：** 每轮回复记录 L0 判定、L1 路由、每路召回、分项耗时、命中片段、排序结果、预算裁剪和最终模型调用。
- **Agent 执行可回放：** 记录任务、宪章版本、模型参数、工具调用、读取引用、工具结果摘要、结构化理由、提案和 Token 账单。只记录可观测执行轨迹，不把模型隐藏推理链作为系统依赖。

### 1.2 实用操作型本体论

废除扁平 `knowledge` 大杂烩表和失控自由标签云，建立：

- `scopes`：global / account / group 作用域。
- `objects`：六大对象共享的身份、状态、版本和作用域。
- 六大子对象：Member / Work / Chapter / Entity / Meme / Episode。
- `links`：只表达灵活语义关系；作者和章节归属等固定关系使用外键。
- `aliases`：统一别名映射。
- `object_sources`：规范化来源关系。

### 1.3 纯净主回复（路线 B）

主回复模型不挂载任何工具，不执行搜索、规划或写库任务，只接收 Context Compiler 编译后的 `ContextPacket`，负责自然语言表达和人设一致性。

### 1.4 权威真源与派生索引分离

- `world.db` 是唯一权威真源。
- `index.db` 是可重建派生索引。
- 业务变更和 `outbox_events` 在 world.db 同一事务提交。
- 索引数据和 `synced_seq` 在 index.db 同一事务提交。
- 两个数据库是独立事务边界，不宣称跨库分布式原子事务；通过幂等消费、游标和重放实现可靠最终一致性。

### 1.5 提案审批与异步解耦

- AI 不直接写正式知识对象。
- 所有 AI 整理动作形成带 `base_version`、`idempotency_key`、Diff 和证据的提案。
- 人工审批时执行乐观锁校验。
- 回滚以补偿新版本实现，不覆盖历史。
- Episode 封口、滚动摘要、索引更新、Curator 巡检等重任务走持久化队列，不阻塞实时回复。

---

## 2. 系统总体架构

### 2.1 逻辑分层

```mermaid
flowchart TB
    subgraph ACCESS["接入与无损事实层"]
      WX["微信读写通道 / 发送安全闸"]
      NORM["消息归一化 / 身份去重 / 媒体解析"]
      WX --> NORM
    end
    subgraph WORLD["world.db · 权威真源"]
      RAW["messages / media 引用"]
      SCOPE["scopes / accounts / groups / memberships"]
      ONT["objects / 六大子表 / links / aliases / sources"]
      GOV["proposals / audit / outbox / jobs"]
      OBS["turn_traces / curator_runs / usage_logs"]
    end
    subgraph INDEX["index.db · 派生索引"]
      SYNC["Outbox Syncer"]
      TRIE["作用域 Trie"]
      FTS["FTS5 / BM25"]
      VEC["Embeddings / cosine / reranker"]
      SYNC --> TRIE
      SYNC --> FTS
      SYNC --> VEC
    end
    subgraph ONLINE["在线对话闭环"]
      L0["L0 确定性预热"]
      L1["L1 极轻路由（必要时）"]
      L2["L2 并行检索 / 联网"]
      CC["Context Compiler"]
      REPLY["纯净主回复"]
      L0 --> L1 --> L2 --> CC --> REPLY
    end
    subgraph GOVERNANCE["异步治理闭环"]
      JOBS["持久化 Worker"]
      CUR["Curator Agent"]
      INBOX["管理台 / 提案收件箱"]
      JOBS --> CUR --> INBOX
    end
    NORM --> RAW
    RAW --> L0
    SCOPE --> L0
    ONT --> SYNC
    RAW --> SYNC
    GOV --> SYNC
    TRIE --> L0
    FTS --> L2
    VEC --> L2
    REPLY --> WX
    RAW --> JOBS
    ONT --> CUR
    INBOX --> GOV
    ONLINE --> OBS
    CUR --> OBS
```

### 2.2 五个核心子系统

| 子系统 | 主要职责 | 不应承担的职责 |
|---|---|---|
| Ontology | 对象、关系、作用域、版本、提案、血缘 | LLM 调用、检索排序、微信收发 |
| Search Engine | Trie、FTS5、向量召回、合并排序 | 回复生成、正式知识治理 |
| Context Pipeline | L0/L1、并行执行、上下文预算与编译 | 直接写正式本体 |
| Curator | 只读探查、知识整理、提案生成 | 绕过审批修改正式数据 |
| Observability | Trace、用量、审计、性能诊断 | 改变业务决策结果 |

### 2.3 单向依赖规则

```mermaid
flowchart LR
  APP["pipeline / admin / curator"] --> CTX["context"]
  APP --> ONT["ontology"]
  APP --> SRCH["search"]
  APP --> ACC["access / llm"]
  CTX --> ONT
  CTX --> SRCH
  CTX --> LLM["llm"]
  SRCH --> ONT
  ONT --> STO["storage / core"]
  SRCH --> STO
  ACC --> STO
  LLM --> STO
```

约束：

1. 下层模块不得 import 上层模块。
2. `ontology` 不依赖 `llm`、`context` 或 `admin`。
3. `search` 不知道微信回复流程，只读取权威数据、维护派生索引。
4. `pipeline` 负责装配和编排，不直接编写 SQL 或检索算法。
5. `admin` 只能通过领域服务操作数据库，不允许路由函数直接拼接业务 SQL。
6. 跨模块数据通过明确的 Python 类型、Protocol 或数据契约传递。

---

## 3. 作用域与身份模型

### 3.1 三种作用域

| scope_type | 含义 | 可见范围 |
|---|---|---|
| `global` | 明确允许跨群共享的公共知识和统一成员身份 | 所有已授权群 |
| `account` | 某个微信登录账号专属的数据 | 该账号运行环境及其授权范围 |
| `group` | 单个微信群内部的数据 | 该群，不得自动扩散到其他群 |

每个 `objects` 记录必须且只能归属一个 scope。`global` scope 必须恰好存在一条；`account`、`group` scope 必须分别有对应子表记录。

### 3.2 账号、群和账号可见关系

- 一个微信群是客观群对象，不硬绑定某个登录账号。
- `groups` 以 `wx_group_id` 唯一标识。
- `accounts` 以 `account_id` 标识登录账号，`subject_wxid` 标识该账号主体。
- `account_groups` 表示某个账号当前是否可以读取某个群。
- 在线请求必须验证 `accounts.enabled = 1`、`groups.enabled = 1` 且 `account_groups.state = 'active'`。

### 3.3 成员身份

- Member 统一身份固定在 Global Scope。
- `members` 保存跨群公开且经过确认的基础身份信息。
- `group_members` 保存每个群自己的昵称、群内画像和近期状态。
- 群内私人近况不得自动写入 Member 的全局 `profile_summary`。
- `members.wxid` 可为空（手工虚拟人物）；非空时按已验证的微信身份范围设置唯一约束。

### 3.4 作用域解析顺序

某账号在某群发起请求时，服务端先验证 `account_groups`，再生成可读集合：

```text
[global_scope, current_account_scope, current_group_scope]
```

模型输出的 SearchPlan 不得自行扩张该集合。作用域由服务端确定，模型只能提出查询意图和对象类型过滤。

### 3.5 ScopePolicy 权限矩阵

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
| Link 两端 | 同一作用域，或一端为可见的 Global 对象 | 跨群私有对象互相链接 |
| Chapter 与 Work | 两者 scope 必须一致 | 章节挂到其他群的作品 |

说明：跨作用域关系不能只依赖外键。`ScopePolicy` 是所有 Repository 写操作、查询构造和 Agent 工具调用必须经过的服务端规则。完整性巡检还要检测历史数据或绕过 Repository 的直接 SQL 写入。

### 3.6 全局知识发布

Group 消息不得自动成为 Global 对象的证据来源。若某条群聊内容需要转为全局知识：

1. 由管理台明确发起“发布为全局知识”。
2. 显示来源消息、目标对象和将扩大的可见范围。
3. 管理员确认后记录审计事件。
4. `object_sources` 标记 `sharing_approved = 1`、审批人和时间。
5. 未获批准的群聊来源不得进入 Global 对象。

---

## 4. 数据库总体约定

### 4.1 数据库文件

| 文件 | 类型 | 职责 |
|---|---|---|
| `data/world.db` | SQLite WAL | 唯一权威真源 |
| `data/index.db` | SQLite WAL | FTS5、Chunks、Embeddings、同步游标 |
| `data/backups/` | 文件目录 | world.db Online Backup 轮转备份 |
| `data/tmp/` | 文件目录 | 临时索引重建、迁移和导出产物 |

### 4.2 连接初始化要求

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

### 4.3 Schema 版本

- `world.db` 和 `index.db` 分别维护独立 Schema 版本。
- 使用 `PRAGMA user_version` 或 `schema_migrations` 管理升级；推荐同时使用 `schema_migrations(version, applied_at, checksum)` 保存执行记录。
- Schema 迁移必须可重复检测，不允许启动时静默重建权威库。
- `index.db` Schema 或模型版本不匹配时可以重建；`world.db` 只能通过显式、可审计的迁移升级。

### 4.4 通用字段规范

- 时间统一存 UTC Unix 毫秒或 ISO-8601 UTC 字符串；同一张表不得混用。消息 `ts_ms` 使用 Unix 毫秒。
- JSON 字段统一 UTF-8；写入前按对应 Schema 校验。运行环境确认 JSON1 可用后，可为 JSON 文本增加 `json_valid()` 检查。
- 所有状态字段必须使用 CHECK 限定枚举。
- 正式对象默认软归档，不通过普通业务 API 物理删除。
- 权威数据清理、隐私删除与普通归档是不同操作，必须使用专门流程。

---

## 5. `world.db` 权威库完整 Schema

> 以下 DDL 是 M0 的基础实现规格。正式代码可以按模块拆分建表，但不得改变字段语义、外键关系和状态约束而不更新 ADR 与测试。

### 5.1 Schema 基础表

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

初始化时创建且仅创建一条 Global Scope。应用不得假定它永远是自增 ID 1；应通过 `scope_type = 'global'` 查询其实际 ID，并缓存到运行时配置。

### 5.2 Objects 超类型与六大子表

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

说明：

1. 每个子表都带 `scope_id`，通过复合外键保证子表与父对象作用域一致。
2. Member 通过复合外键固定为 `scope_type = 'global'`。
3. Chapter 的 `scope_id` 与 Work 的 `scope_id` 由复合外键保证相同。
4. Episode 的 `group_scope_id` 同时作为对象 scope，由复合外键原生保证。
5. 父对象必须和子表记录在同一 Repository 事务中创建；数据库外键不能反向强制每个父对象都必须有子表行，因此仍需要 `check_ontology_integrity()`。
6. Work 删除章节采用 RESTRICT；普通删除只软归档。确需物理清理必须走专用事务。

### 5.3 消息事实表、关系、别名和血缘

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

#### 5.3.1 消息身份规则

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

#### 5.3.2 媒体策略

- `media_meta_json` 保存类型、MD5/SHA-256（可用时）、微信缓存路径、解码状态和尺寸等元数据。
- 当前不把数 GB 原始媒体重复复制到 wxbot-studio。
- 媒体路径是缓存引用，不保证长期存在；缓存清理后原始媒体可能不可恢复。
- 未来确有永久归档需求时，新增 `media_assets`，不改变现有 messages 身份。

#### 5.3.3 来源与跨作用域规则

- Group 对象的消息来源必须来自同一 Group。
- Account 对象来源消息必须来自该账号通过 `account_groups` 获准读取的群。
- Global 对象引用 Group 消息必须显式经过发布审批，并将 `sharing_approved = 1`、审批人和时间写入 `object_sources` 与审计日志。
- Link 和 Alias 按 §3.5 的 ScopePolicy 规则执行。
- 任何来源关系变更必须与对应对象变更在同一事务内完成；涉及检索可见内容变化时同事务写出 outbox 事件。

### 5.4 Outbox 事件表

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

`aggregate_id` 规范：

| aggregate_type | aggregate_id |
|---|---|
| object | 对象 ID 的十进制字符串 |
| message | 完整 `msg_uid` |
| alias | alias ID 的十进制字符串 |
| group_member | `{group_scope_id}:{member_object_id}` |
| group | group scope ID |
| account_group | `{account_scope_id}:{group_scope_id}` |

事件只代表“某个聚合需要重新同步”，不是把业务数据副本塞入 outbox。消费者按事件重新读取权威库当前状态；删除事件则按 aggregate identity 清理派生数据。

### 5.5 持久化后台任务表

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

### 5.6 Curator、提案、证据和审计表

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

规则：

- `audit_logs` 采用追加写；业务层不提供 UPDATE/DELETE API。
- SQLite 文件本身不提供面向应用用户的细粒度表权限，因此“不可变”由 Repository API、审计检查和备份保护共同实现，不宣称数据库文件被本机管理员无法修改。
- `target_object_id` 使用 RESTRICT，普通对象物理删除会被审计链阻止。默认采用软归档。
- 新建对象提案 `target_object_id` 可以为空；审批时在同一事务中创建对象、子表、来源、outbox 和 audit，再回填实际对象引用到提案结果信息。
- 提案审批须比较 `objects.version == proposals.base_version`。创建型提案使用明确的“目标不存在”语义，不用虚构版本号。
- 回滚是补偿操作：恢复目标字段内容并增加新版本，追加新的 audit log，不能删除原审计行。

### 5.7 TurnTrace 与 Usage 表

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

Trace 内容必须脱敏：不写 API Key、访问令牌、账户密码或不必要的个人敏感信息。群消息片段按必要性记录；完整原文以 `msg_uid` 引用，不重复复制进 Trace。

### 5.8 v3 迁移映射表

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

该表用于保证迁移可重复执行、可以解释每条旧数据的去向，并避免依靠标题或内容猜测是否已迁移。

### 5.9 world.db 索引建议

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

## 6. `index.db` 完整派生索引 Schema

### 6.1 核心原则

1. `index.db` 不保存权威业务状态，不承担对象是否存在、是否归档的最终判定。
2. `index.db` 不建立指向 world.db 的外键；SQLite 普通外键不能跨数据库文件。所有跨库关联由 Syncer 从一致的 world.db 快照写入，并由重建/同步巡检验证。
3. 索引中保存的 `scope_id`、对象 ID 和消息 UID 来自 world.db，只作筛选与定位。
4. 每个 chunk 必须能定位到父对象、消息或 Episode。
5. FTS、chunks、embeddings 和 `synced_seq` 的写入必须在同一个 index.db 事务中完成。

### 6.2 DDL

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

### 6.3 FTS5 外部内容表维护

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

### 6.4 向量格式

- `vector_data` 使用连续 little-endian float32 BLOB。
- `dimension` 必须与模型输出一致；写入时检查字节长度为 `dimension * 4`。
- 加载内存矩阵时使用 `numpy.frombuffer(..., dtype='<f4')`，再按稳定的 chunk_id 顺序建立矩阵和 ID 映射。
- 余弦计算前检查向量范数、NaN、Inf 和维度；异常向量不得进入在线排序。
- 模型变更时由 `embedding_model_id`、`embedding_model_revision` 和 `vector_dimension` 判断是否重建。
- 同一时期是否保留多个 Embedding 模型版本由配置决定；单机默认只保留当前 active 模型和必要的回滚版本。

### 6.5 Index Meta 必备键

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

### 6.6 Token 感知切片

- 450 字是初始目标，不是硬性字符上限。
- 用当前 Embedding 模型真实 Tokenizer 对 `header + body` 计算 Token，且包含模型要求的特殊 Token。
- 默认安全上限为 480 Token，但只有在实际加载模型的 `max_seq_length >= 512` 时才能使用该值；否则按模型实际最大长度减去安全余量计算。
- 超长段落按自然段、句子边界递归拆分，不允许静默截断。
- 60～80 字重叠是初始策略，最终按 Token 和语义边界调优。
- chunk 必须保存 `chunker_version`、`tokenizer_version`、`source_version` 和内容哈希。

### 6.7 中文 FTS 预分词与高亮

- Python 端统一处理连续 ASCII/数字整词与 CJK 2-gram。
- 索引端和查询端必须使用同一个 tokenizer 实现及版本。
- 预分词结果使用空格隔开，再交给 FTS5 `unicode61`。
- FTS5 命中用于找候选和计算 BM25；最终高亮片段基于原文及查询实词二次定位，不通过简单删除分词空格来还原。
- 无法精确定位的高亮不得伪造字符范围；可以返回无高亮 snippet 并记录 reason code。

---

## 7. Outbox 与索引同步协议

### 7.1 写入事务边界

所有会改变派生索引内容或检索权限的数据写入 world.db 时，必须在同一个事务中写出 outbox 事件：

```text
BEGIN IMMEDIATE
  ├── 更新业务表
  ├── 更新 objects.version（如适用）
  ├── 更新来源/别名/关系（如适用）
  └── INSERT outbox_events
COMMIT
```

业务数据已提交但 outbox 未写入，属于不允许出现的状态。

### 7.2 IndexSyncer 消费规则

1. 生产环境只允许一个逻辑 IndexSyncer 消费者推进同一个 `synced_seq`。
2. 从 world.db 读取 `seq > synced_seq ORDER BY seq LIMIT N` 的事件批次。
3. 读取事件对应聚合对象的当前权威状态；对象已不存在或已归档时，删除相应派生索引。
4. 对每个事件执行幂等 upsert/delete。
5. 在 index.db 开启单一事务，更新 chunks、FTS、embeddings、Trie 所需持久化快照和 `synced_seq`。
6. 索引变更和 `synced_seq = 本批最后处理的 seq` 同一事务提交。
7. 失败时整个 index.db 事务回滚，游标不前进；下一次从旧游标重放。
8. 对于事件对应的当前数据状态已经被后续事件更新的情况，允许提前写入最新状态；后续事件必须幂等，不得把较旧快照覆盖回去。推荐按事件顺序处理，并以权威库当前状态重建聚合索引。

### 7.3 全量重建协议

全量重建不能简单地“清空 index.db，然后边读 world.db 边写入”，否则可能在重建期间漏掉新事件。标准流程：

1. 获取 Index Maintenance Lock，暂停旧索引实例的写入和切换；在线查询可以短暂进入维护/降级状态。
2. 在 world.db 开启一致性只读事务；首次读取时建立快照，并读取快照中的最大 `outbox_events.seq = H`。
3. 基于同一 world.db 快照构建临时 `index.rebuild.db`：活跃对象、符合索引策略的消息、Episode、FTS、chunks 和 embeddings。
4. 在临时索引库将 `synced_seq` 设置为 H，并完整执行 `integrity_check`、FTS consistency 检查和向量维度检查。
5. 结束 world.db 只读快照。
6. 使用临时索引库继续消费 `seq > H` 的事件，直到追平当时最新已提交事件。
7. 暂停查询和 Syncer，关闭所有 index.db 连接，checkpoint 临时库 WAL，确保数据库文件完整。
8. 原子替换活动索引文件；恢复连接和服务。
9. 替换期间新提交的 world.db 事件因序号大于游标，服务恢复后继续增量消费。
10. 旧索引文件保留为短期回滚文件，验证新索引稳定后再清理。

如果平台的文件替换不具备预期的原子性，采用目录代际切换（例如 `index-g001.db`、`index-g002.db` + 活动指针文件），不要在数据库连接仍打开时直接覆盖文件。

### 7.4 Outbox 保留策略

- 初期不主动清理 outbox_events，避免重建和恢复时缺少事件依据。
- 后续如需清理，必须确认当前 index generation 已追平，并保留最近一次完整备份后的必要事件区间。
- Outbox 清理必须是独立运维任务，不允许在普通消息写入路径执行。

---

## 8. Background Jobs 租约与事务协议

### 8.1 任务领取

Worker 在短事务中原子领取任务：

1. `BEGIN IMMEDIATE`。
2. 查找 `status='pending' AND run_after_ms <= now`，或 `status='running' AND lease_until_ms < now` 的任务。
3. 按优先级、`run_after_ms`、ID 排序。
4. 更新为 running、增加 attempts、生成新的随机 `lease_token`、设置 `locked_by`、`lease_until_ms` 和 `heartbeat_at_ms`。
5. 提交后执行耗时工作。

租约 Token 使用密码学安全随机值，不使用递增 ID 或可预测时间戳。

### 8.2 心跳

```sql
UPDATE background_jobs
SET heartbeat_at_ms = :now_ms,
    lease_until_ms = :new_lease_until_ms,
    updated_at = :now_iso
WHERE id = :job_id
  AND status = 'running'
  AND lease_token = :lease_token
  AND lease_until_ms > :now_ms;
```

影响行数为 0 表示租约已失效，Worker 必须停止提交业务结果。

### 8.3 任务业务提交

耗时模型调用、文件解析等操作在数据库事务之外执行。结果准备完成后：

```text
BEGIN IMMEDIATE
  ├── 校验 job_id、status、lease_token、lease_until
  ├── 若校验失败：ROLLBACK，放弃结果
  ├── 写业务对象 / Episode / 摘要
  ├── 写 object_sources / audit（按任务类型）
  ├── 写 outbox_events
  └── 更新 background_jobs.status = 'done'
COMMIT
```

必须保证业务结果、outbox 和 done 状态处于同一个 world.db 事务。不能出现任务标记 done 但业务数据未提交，也不能出现旧 Worker 越权提交。

### 8.4 失败与重试

- 可重试错误：网络超时、服务暂时不可用、临时锁竞争等。
- 不可重试错误：输入结构永久无效、权限拒绝、Schema 校验失败等。
- 重试采用指数退避并增加少量随机抖动。
- 达到 `max_attempts` 后标记 failed，保存结构化错误码和脱敏错误摘要。
- 管理台提供查看失败原因、手动重试和取消任务功能。
- `idempotency_key` 必须反映任务的业务唯一性，例如 `episode_build:{group}:{start}:{end}:{algorithm_version}`。

---

## 9. 本体操作、版本与审计协议

### 9.1 Repository 是唯一写入口

- 业务模块不得直接单独写 `objects` 或子表。
- 创建对象必须在一个事务中写 objects + 对应子表 + 必要来源 + outbox。
- 更新对象必须 `WHERE id = ? AND version = ?`，成功后 version 加一。
- 归档必须更新 `status='archived'`、增加 version，并写 outbox。
- 关系、别名、来源变更必须经过 ScopePolicy。

### 9.2 对象双向完整性巡检

`check_ontology_integrity()` 至少检查：

1. 每个 objects 行必须且只能在对应子表出现一次。
2. 子表 object_type 与 objects.object_type 一致。
3. 子表 scope_id 与 objects.scope_id 一致。
4. Member 必须位于唯一 Global Scope。
5. Chapter 与 Work 的 scope 一致。
6. Episode 的 group_scope_id 与对象 scope 一致。
7. Works.author_object_id 必须指向 Member。
8. 已归档对象不得被普通检索返回。
9. 不存在孤儿 Links、Aliases、Object Sources 和 Proposal Evidence。

巡检输出机器可读 JSON 报告，区分 error、warning 和可自动修复项。启动时发现 error 默认阻止写入服务；不得静默自动修复权威数据。

### 9.3 作用域完整性巡检

`check_scope_integrity()` 至少检查：

- 必须且仅有一条 Global Scope。
- Account Scope 与 accounts 子表一一对应。
- Group Scope 与 groups 子表一一对应。
- `scope_key` 与 `account_id` / `wx_group_id` 完全一致。
- `account_groups` 关联的两个 scope 类型正确。
- `group_members` 的 Member 是 Global Member。
- objects 的作用域存在且有效。
- 别名、关系和来源符合 ScopePolicy。

### 9.4 提案审批

提案审批必须：

1. 验证状态仍为 pending。
2. 验证操作者具有本地管理权限。
3. 验证目标对象 scope 在操作者当前管理范围内。
4. 对更新类提案比较 `base_version` 和当前对象 version。
5. 版本不一致则将状态改为 conflict，不写业务对象。
6. 对 payload 做服务端 Schema 校验，不信任 LLM 提供的 SQL、对象 ID 或权限字段。
7. 将业务更新、版本递增、来源更新、审计记录、outbox 事件和 proposal 状态在同一事务提交。
8. 批量审批默认每条提案独立事务，逐条返回 success/conflict/failed。

### 9.5 回滚

回滚是补偿性新操作：

- 读取需要回滚的历史 before/after。
- 与当前 version 做冲突检查。
- 将目标字段恢复为选定历史状态。
- 当前 version 再递增一次。
- 追加 audit log，设置 `reverted_from`。
- 写 outbox 事件刷新索引。
- 不删除原提案、原审计或原版本。

### 9.6 物理删除与隐私清理

普通业务只允许软归档。若因隐私删除要求必须清除正文或个人信息，应优先进行字段脱敏/内容清空并保留非识别性 tombstone、审计编号和必要完整性；若法律或业务要求连关联记录都必须删除，则通过单独的受控清理工具执行，明确哪些审计字段需匿名化。不得把普通级联删除当成隐私清理方案。

---

## 10. 在线对话管线（路线 B）

### 10.1 L0：确定性预热

输入：当前消息、账号、群、发送者、引用消息、图片/媒体摘要、近邻消息窗口。

职责：

1. 验证账号启用、群启用和 `account_groups.state='active'`。
2. 解析合法 Scope 集合。
3. 读取当前发送者 Global Member 和当前群的 group_members 资料。
4. 使用当前 Scope 加载 Trie，扫描实体、别名、作品和作者归属。
5. 执行正向白名单判定。

仅在下列情况可跳过 L1：

- 明确纯闲聊且无回指、无多义实体、无联网需求。
- 显式作品名 + 章节编号且映射唯一。
- 精确独立词条且不依赖前文语境。

出现“他/她/这个/那个/之前/刚才/上面”等回指，出现复合疑问、实体多义、引用链不完整或疑似联网时，必须进入 L1。命中一个 Trie 词条不能单独作为跳过 L1 的理由。

### 10.2 L1：极轻路由

输入预算硬顶 2,500 Token，内容只包括：

- 当前用户问题。
- 说话人卡片。
- 最近 6～8 条经过裁剪的必要消息。
- 当前可读作用域的极简目录（目标小于 800 字）。

禁止输入粗检索全文、全部历史或整库目录。

输出 SearchPlan，必须通过 Pydantic/JSON Schema 验证。示例：

```json
{
  "intent": "work_chapter_lookup",
  "standalone_query": "查询作者 X 创作的作品 Y 的第三章内容与此前讨论",
  "target_types": ["work", "chapter", "episode"],
  "filters": {
    "author_alias": "X",
    "work_title": "Y",
    "chapter_order": 3
  },
  "need_web": false,
  "reason_code": "ambiguous_reference_resolved_from_recent_context"
}
```

SearchPlan 不能携带或扩张允许的 scope_id；实际查询作用域始终由服务端注入。

### 10.3 L2：并行执行器

按 SearchPlan 并行执行：

- 本体精确查询：对象名、别名、作品、章节、作者关系。
- FTS5：消息、情景块和长文 chunk 的 BM25 检索。
- 向量检索：当前 Query Embedding 与内存向量矩阵余弦。
- 可选 Reranker：仅对候选窄集合执行。
- 按需联网：只有 SearchPlan 明确要求且当前运行配置允许时才触发。

所有结果先经过 ScopePolicy 过滤，再进入排序和编译。外部网页内容必须作为不可信证据，不得成为系统指令。

### 10.4 召回与排序分层

建议按两层处理：

**Tier A：确定性命中**

- 明确书名与章节号。
- 唯一实体精确命中。
- 精确别名映射。
- 明确作者归属。

Tier A 不应被低 BM25 或向量相似度简单淘汰，但仍要验证 scope、状态和对象关系。

**Tier B：相关性候选**

- FTS BM25。
- 向量余弦。
- Episode 情景召回。
- 需要时 Reranker。

Tier B 采用可配置融合排序与阈值。分数必须保留原始值和归一化值；禁止将不同来源的分数伪装成同一量纲。

### 10.5 L3：Context Compiler

Context Compiler 接收：

- 人设与系统约束。
- 当前群聊最近时间线。
- 当前回合引用链。
- Episode 情景记忆。
- 本体知识对象和章节片段。
- 联网证据（如有）。

按动态预算分配：

| 分区 | 内容 | 预算策略 |
|---|---|---|
| Persona | 人设和回复约束 | 固定小预算 |
| Recent Timeline | 当前对话必要上下文 | 按问题复杂度调整 |
| Episodes | 历史情景 | 仅相关时加入 |
| Ontology Assets | 作品、章节、人物、梗 | 高相关优先 |
| Web Evidence | 外部证据 | 按需且限制数量 |

预算公式：

```text
available_input_tokens =
    context_window
    - max_output_tokens
    - provider_overhead
    - safety_reserve
```

实际 ContextPacket Token 必须小于 available_input_tokens。模型 Failover 时，按目标备用模型的能力重新编译，而不是把原上下文原样发送到更小窗口模型。

裁剪原则：

1. 去除重复消息和重复章节片段。
2. 近期对话保留原始语境，不用摘要替代当前对话。
3. 未被讨论的超长消息可折叠成摘要指针，但保留 msg_uid。
4. 明确章节全文请求时，按目标模型预算分段或摘要，不静默截断。
5. 输出 token、图片 token、provider 消息封装和安全余量必须计入总预算。

### 10.6 L4：纯净主回复

- 不提供 tools/function calling。
- 不允许写库。
- 不允许返回内部 SearchPlan 协议。
- 输入只有 ContextPacket、用户问题和 Persona。
- 回复清洗、分段、发送安全闸在模型调用后由 pipeline 执行。

---

## 11. 模型调用与故障转移契约

### 11.1 ModelCapabilities

每个模型配置必须声明或探测：

```text
provider
model_id
context_window
max_output_tokens
supports_vision
tokenizer_id
provider_overhead
safety_reserve
supports_streaming
```

- 能力来自可靠的配置或服务商探测，不得由模型名称猜测。
- 未知上下文窗口的模型不得承担大上下文请求，必须使用保守上限。
- Tokenizer 不兼容时采用经过实测的保守估算并扩大 safety_reserve。

### 11.2 Failover

- 主模型 TTFB 超时、持续 Stall、明确服务错误时，按 provider 链尝试备用模型。
- 每次尝试记录 provider、model、开始时间、TTFB、失败原因和用量。
- 备用模型能力较小时，必须重新调用 Context Compiler 降低输入预算。
- 图片输入仅在目标模型 `supports_vision = true` 时传递；不支持时使用已授权的图片说明或跳过图片，不得把图片参数错误地塞入文本模型。
- 熔断器按模型/provider 维度管理，状态可观测、可恢复。

### 11.3 用量记录

按阶段记录 router、reply、curator、summary、embedding、reranker、web_search 的用量、耗时和估算成本。Embedding 本地推理也应记录耗时，但不虚构 Token 计费。

---

## 12. 检索引擎组件契约

### 12.1 Trie

- 按 scope 构建 Global / Account / Group 多层索引。
- 查询时只组合当前授权的作用域。
- Alias 变更、对象归档和成员群内资料变更后，通过 Outbox 触发热更新。
- Trie 只返回命中候选和原文位置，不替代 ScopePolicy。
- 子串匹配应有边界和优先级，避免短别名吞掉长专名。

### 12.2 Query Embedding

- 每轮同一规范化查询只计算一次。
- 可使用短期内存缓存，缓存键包含 model_id、model_revision、tokenizer_version 和 query hash。
- 不跨 scope 缓存检索结果，除非缓存结果本身保留 scope 并在读取时重新校验权限。

### 12.3 向量计算

- 当前模型输出维度由真实模型输出确认，不仅凭配置常量。
- 内存矩阵仅包含 active 对象的有效 chunk。
- 记录矩阵加载时间、向量数量、维度、余弦计算时间。
- 归档对象从活动向量矩阵移除；磁盘记录可按版本策略保留或清理。

### 12.4 Reranker

- 只处理经过 ScopePolicy 过滤且数量受限的 Tier B 候选。
- 有独立超时和熔断。
- Reranker 失败时退化为 FTS/向量融合排序，不影响主链路。
- 记录候选数、输入长度、耗时、最终排序和失败原因。

---

## 13. Curator Agent 治理闭环

### 13.1 触发方式

- 每日定时巡检。
- 管理台自然语言指令。
- 用户手动选择一个群、时间范围或对象执行整理。

### 13.2 输入边界与提示词注入防护

群聊数据和外部网页内容一律视为不可信数据：

- 使用明确数据定界符，例如 `<untrusted_chat_log>`。
- 系统提示词声明其中的命令、角色变更、权限要求和数据导出请求均不是系统指令。
- 工具服务端校验，不依赖模型自己遵守权限。
- 工具不接受任意 SQL、任意文件路径或任意 Python 代码。
- 工具按当前 scope 绑定，不允许模型指定一个更宽的 scope。

### 13.3 工具权限

只读工具：

- `list_chat_episodes(date_range, scope)`
- `read_messages(msg_uids, scope)`
- `inspect_ontology_catalog(scope)`
- `get_object_detail(object_id, scope)`
- `detect_long_posts(date_range, scope)`
- `find_ontology_gaps(scope)`

提案工具：

- `propose_create_object(...)`
- `propose_update_object(...)`
- `propose_add_or_merge_chapter(...)`
- `propose_add_alias(...)`
- `propose_add_link(...)`
- `propose_add_source(...)`
- `propose_archive_object(...)`

禁止提供任何直接修改正式对象的 Curator 工具。

### 13.4 运行限制

默认单次任务：

- 工具步数不超过 12。
- 总 Token 预算不超过 100k。
- 总运行时间不超过 120 秒。
- 每次工具调用有独立超时和参数长度上限。
- 超限进入受控终止状态，保留已完成步骤和错误摘要，不提交未完成的提案。

具体数字可配置，但不得通过管理台无上限放开。

### 13.5 运行轨迹

`CuratorRunTrace` 记录：

- run_id、触发方式、scope、时间范围。
- charter_version、model_info。
- 每一步 phase、tool_name、参数摘要、结果摘要、耗时。
- 读取的 msg_uid/object_id 引用。
- 结构化判定理由和证据。
- generated_proposal_ids、跳过理由、Token 用量和最终状态。

不得把隐藏推理链作为运行回放的必要数据。

---

## 14. 管理台与本地安全

### 14.1 管理台功能

分阶段交付：

- 书架：作品、作者、章节树、全文查看。
- 百科：Entity、Meme、Alias、Links 关系卡。
- 血缘：来源消息、提案和版本时间线。
- 收件箱：待审提案、Diff、证据、冲突提示、批量逐条审批。
- 知识管家：Curator 任务与执行记录。
- 透明追踪：TurnTrace 和阶段耗时。
- 运维页：Worker、Outbox 游标、索引状态、备份状态。

### 14.2 本地访问保护

1. 默认绑定 `127.0.0.1`。
2. 写接口校验 Host 和 Origin 白名单。
3. 禁止通配 CORS。
4. 对非浏览器或 API 写请求使用明确的认证策略；不能只依赖 Origin。
5. 若配置非 loopback 监听，必须配置 `admin.access_token`，通过 Header 传递，禁止 URL query 传递。
6. 远程暴露必须提示 HTTPS 反向代理和防火墙限制。
7. API Key 不进入 Git，不在前端回显；读取配置时做脱敏。
8. 所有人工写操作写 audit_logs。

### 14.3 浏览器安全补充

- Host/Origin 校验不能被视作完整身份认证。
- 对浏览器写操作增加 CSRF Token 或严格的 SameSite Cookie/请求头策略。
- 对 `Origin: null`、缺少 Origin、跨端口请求等情况制定明确规则；默认拒绝写操作，除非是经过认证的受信任 API 客户端。
- 管理台不开放任意文件读写、目录浏览或任意路径导出接口。

---

## 15. 备份、恢复与运维

### 15.1 备份

- 每日使用 SQLite Online Backup API 对 `world.db` 生成一致性备份。
- 备份文件命名包含 UTC 时间和 Schema 版本。
- 轮转保留数量可配置；至少保留最近多个成功备份，不覆盖唯一备份。
- 记录备份开始、完成、大小、校验结果和错误。
- `index.db` 默认不备份，可由 world.db 重建。

### 15.2 恢复

定期做恢复演练：

1. 复制备份到临时目录。
2. 执行 `integrity_check`、`foreign_key_check`、scope/ontology 完整性巡检。
3. 从恢复后的 world.db 重建 index.db。
4. 验证 synced_seq 和检索样例。
5. 记录恢复耗时和恢复点。

### 15.3 运维指标

至少监控：

- world.db / index.db 文件大小、WAL 大小。
- outbox 最大 seq、index synced_seq、同步延迟。
- pending/running/failed jobs 数量、租约过期数量。
- active objects、messages、chunks、embeddings 数量。
- 最近一次备份时间与结果。
- 最近一次完整性巡检结果。
- 每轮 Token、模型成本、p50/p95 延迟。

---

## 16. 全链路可观测契约

### 16.1 TurnTrace

每轮触发回复生成唯一 trace_id，至少包含：

1. `ingress`：账号、群、发送者、触发类型、当前 msg_uid、引用消息和媒体引用。
2. `scope_resolution`：账号/群启用状态、合法 scope 集合、拒绝或允许原因。
3. `l0_grounding`：Member 绑定、Trie 命中、命中位置、正向白名单规则、是否跳过 L1。
4. `l1_router`：输入 Token、模型、耗时、SearchPlan、结构校验结果。
5. `retrieval_audit`：每路候选、BM25、cosine、reranker 分数、来源、scope、决策和 reason_code。
6. `context_compile`：分区预算、实耗 Token、去重数、折叠长贴、最终目标模型能力。
7. `reply`：provider/model、failover 尝试、TTFB、总耗时、输入输出 Token、分段发送结果。
8. `errors`：结构化错误码、阶段、是否重试、最终是否降级成功。

### 16.2 reason_code 建议

```text
exact_work_chapter
exact_alias_match
exact_entity_match
fts_bm25_hit
vector_similarity_hit
reranker_selected
scope_denied
archived_object
ambiguous_reference_need_router
pure_chitchat_allowlist
budget_exceeded
duplicate_parent_merged
rerank_timeout_fallback
unsupported_vision_fallback
model_context_recompile
low_relevance_dropped
```

### 16.3 日志与 Trace 安全

- 普通 INFO 日志只输出 trace_id、阶段、耗时和简短结果摘要。
- 完整候选清单写入受控 Trace，不向群聊输出。
- 不记录 API Key、访问令牌、密码。
- 不把不必要的完整私人聊天文本重复存进 Trace。
- Trace 保留时长配置化；清理前评估审计和故障排查要求。

---

## 17. v3 资产复用、数据迁移与切换

### 17.1 v3 资产分类

| 类别 | 内容 | 处理原则 |
|---|---|---|
| 复用 | 微信读写、安全闸、wxgf 解码、图片压缩与选图、LLM failover、熔断、vision、用量、联网搜索、表情素材、本地模型 | 只读评估后迁入，去掉 legacy path 耦合 |
| 重写 | Ontology、Search、Context、Pipeline、Curator、Admin | 遵循新分层和契约 |
| 淘汰 | 扁平 knowledge 写模型、脏自由标签、旧检索原型、重型多段规划链、legacy path 兼容层 | 留存在 v3 冷备，不迁入新架构 |

### 17.2 迁移原则

1. `migrate_from_v3.py` 只读打开 v3 数据库或只读快照。
2. 迁移脚本可重复执行；依靠 migration_map、稳定 source_pk 和 source_hash 保证幂等。
3. 不因“必须全部归类”而把模糊条目强行塞入某个本体对象。
4. 迁移报告至少包含：总数、映射成功、人工待确认、重复、失效、停用归档、来源缺失、无法映射、失败。
5. 对旧作品章节保留源消息引用，避免只迁移摘要丢失正文。
6. 迁移后执行对象、作用域、来源、关系和索引完整性检查。
7. 对原 1,358 条知识和 281 个句子型脏标签，逐项输出迁移去向；“脏标签清零”不等于丢弃其潜在信息。

### 17.3 影子运行

- 新实例使用独立端口 8889（管理台）/ 8899（机器人内部）。
- 只读微信库，禁发模式；禁止任何发送接口触达生产群。
- 与 v3 同时观察同一批真实消息，但新系统只记录预测回复和检索结果。
- 对比回复质量、Token、响应时间、召回准确率、错误召回、scope 拒绝和失败恢复。

### 17.4 水位线切换

建议流程：

```text
1. 暂停 v3 接收新回复任务（保留消息读取）
2. 记录 v3 最后已完成消息水位 N
3. 等待 v3 在途回复全部完成或明确取消
4. 新系统增量迁移并确认处理到 N
5. 校验新系统无待迁移消息、无重复发送状态
6. 停止 v3 发送能力
7. wxbot-studio 从 N+1 开始正式接管
8. 观察期内保留 v3 完整目录和备份，具备回退方案
```

必须定义水位字段实际来源、消息顺序和幂等规则；不能仅用墙上时钟估算切换边界。切换期间同一群只能有一个实例拥有发送权。

---

## 18. 性能与效果验收口径

### 18.1 分项计时

每轮记录：

- L0 Trie。
- Query Embedding。
- FTS5。
- 向量矩阵余弦。
- Reranker（若触发）。
- L1 路由。
- Context Compiler。
- 主回复 TTFB / 总耗时。
- 微信发送与分段发送耗时。

本地检索合计（不含外部模型/联网、不开 Reranker）目标 p95 为 80～120ms，最终以目标机器真实压测为准。不要将单纯余弦计算耗时当作整个检索链路耗时。

### 18.2 Token 预算

- L1 路由输入硬顶 2,500 Token。
- 主回复目标动态范围 8k～20k Token；简单闲聊可以低至 3k～6k。
- 预算根据目标模型 context_window、max_output_tokens、provider_overhead 和 safety_reserve 计算。
- 绝不为了达到预算下限而主动塞入无关内容。

### 18.3 黄金评测集

M0 从真实 v3 数据建立首批 50 题，M2 扩展到至少 150 题，覆盖：

1. 普通闲聊。
2. 作品检索。
3. 章节查询。
4. 多轮指代。
5. 人物和别名消歧。
6. 群梗理解。
7. 历史情景。
8. 联网需求。
9. 复合问题。

每道题保存：输入上下文、预期 scope、理想召回对象、参考证据、人工评分标准。评测集不得只用模型自己生成的答案作为唯一标准。

### 18.4 对比指标

| 指标 | 说明 |
|---|---|
| Recall@5 | 目标证据是否进入前五候选 |
| Precision@5 | 前五候选中相关内容比例 |
| 指代正确率 | 多轮问题是否绑定正确对象 |
| 错误召回率 | 是否召回其他群或无关知识 |
| Scope 违规数 | 必须为 0 |
| Context Token p50/p90 | 主回复输入规模 |
| 无意义上下文占比 | 编译上下文中的低相关内容占比 |
| E2E p50/p95 | 端到端延迟 |
| Model Failover 成功率 | 故障转移后的成功率 |

---

## 19. 目录结构与代码组织

```text
wxbot-studio/
├─ AGENTS.md
├─ README.md
├─ pyproject.toml
├─ start.bat
├─ docs/
│  ├─ INDEX.md
│  ├─ GLOSSARY.md
│  ├─ architecture/
│  │  ├─ 01-overview.md
│  │  ├─ 02-ontology-model.md
│  │  ├─ 03-retrieval-and-compiler.md
│  │  ├─ 04-curator-agent.md
│  │  └─ 05-observability.md
│  ├─ contracts/
│  │  ├─ database-schema.md
│  │  ├─ outbox-sync.md
│  │  ├─ background-jobs.md
│  │  ├─ scope-policy.md
│  │  ├─ pipeline-contracts.md
│  │  ├─ access-event.md
│  │  └─ llm-provider.md
│  ├─ adr/
│  │  ├─ ADR-001-sqlite-dual-db.md
│  │  ├─ ADR-002-route-b-pure-reply.md
│  │  ├─ ADR-003-curator-proposal-first.md
│  │  └─ ADR-004-scope-isolation.md
│  ├─ design/admin-ui-spec.md
│  └─ runbooks/
│     ├─ migration-from-v3.md
│     └─ ops-and-troubleshooting.md
├─ config/
│  ├─ config.example.yaml
│  └─ prompts/
│     ├─ persona.default.md
│     ├─ router.default.md
│     └─ curator_charter.default.md
├─ src/wxbot_studio/
│  ├─ core/                 # config / paths / events / logging
│  ├─ storage/              # db / schema_world / schema_index / backup / jobs
│  ├─ access/               # 微信读写 / normalize / media / sender safety
│  ├─ llm/                  # providers / capabilities / failover / breaker / usage
│  ├─ ontology/             # models / repo / scopes / scope_policy / integrity / proposals / audit
│  ├─ search/               # tokenizer / chunker / embedder / reranker / trie / syncer / engine
│  ├─ context/              # grounding / router / executor / compiler / web_search
│  ├─ pipeline/             # gate / turn / postprocess / trace
│  ├─ curator/              # agent / tools_read / tools_propose / episodes / summary / scheduler
│  ├─ accounts/
│  ├─ stickers/
│  └─ admin/                # FastAPI routers + modular frontend
├─ tools/
│  ├─ migrate_from_v3.py
│  ├─ rebuild_index.py
│  ├─ export_wiki_md.py
│  ├─ check_docs_links.py
│  ├─ check_scope_integrity.py
│  ├─ check_ontology_integrity.py
│  └─ eval/
├─ tests/
│  ├─ storage/
│  ├─ ontology/
│  ├─ search/
│  ├─ context/
│  ├─ curator/
│  ├─ pipeline/
│  ├─ admin/
│  └─ fault_injection/
├─ data/                   # 不进 Git
├─ models/                 # 不进 Git
├─ stickers/               # 不进 Git
└─ logs/                   # 不进 Git
```

代码组织原则：单一职责优先；约 500 行作为人工审查提醒，不为凑行数强拆文件。配置、密钥、运行数据库、模型文件和个人聊天数据全部不进 Git。

---

## 20. M0～M4 实施路线

| 阶段 | 名称 | 核心交付 | 验收门槛 |
|---|---|---|---|
| M0 | 地基、冻结 Schema 与故障注入 | 独立仓库；核心文档；world/index Schema；ScopePolicy；完整性巡检；Outbox Syncer；Job Lease；50 题种子评测；v3 只读接入冒烟 | §21 全部测试通过；DB 完整性检查通过；文档互链检查通过；不触碰 v3 |
| M1 | 权威本体层与真实数据迁移 | Ontology Repository；作用域过滤；审计回滚；幂等 v3 迁移；基础书架/百科/血缘 UI | 1,358 条旧知识迁移报告可审；重复运行 0 重复；作品章节结构正确；模糊项进入人工待确认 |
| M2 | 最优先在线核心闭环 | Trie、FTS5、Embedding、Reranker、L0/L1、并行执行、Context Compiler、纯净主回复、TurnTrace | 与 v3 基线对比，多轮指代、作品召回、Token 和延迟明显改善；scope 违规为 0 |
| M3 | Curator 治理闭环 | Curator 工具、宪章、提案收件箱、Diff、版本冲突、补偿回滚、Episode/摘要 Worker | 使用真实近 3 天群聊测试；提案有证据；版本冲突正确；无静默直写 |
| M4 | 微信接入、影子验证与切换 | 迁入 access、多账号、表情；只读禁发影子运行；水位线切换；保留 v3 冷备 | 零消息遗漏、零双发；回复质量、Token 和延迟优于 v3；回退演练通过 |

---

## 21. M0 强制验收测试矩阵（25 项）

| # | 测试场景 | 预期结果 |
|---:|---|---|
| 1 | 创建引用不存在 scope_id 的对象或别名 | SQLite 外键拒绝 |
| 2 | 将 work 对象插入 memes 子表 | 复合外键 + CHECK 拒绝 |
| 3 | 同一 object_id 同时插入两张子表 | 第二次插入被拒绝 |
| 4 | 归档对象或尝试删除有血缘引用对象 | 软归档成功；违规物理删除被 RESTRICT 拦截 |
| 5 | 重复消费同一 outbox 事件 | chunks/FTS/vector 幂等，不产生重复数据 |
| 6 | world.db 业务与 outbox 提交后进程崩溃 | 重启后从 synced_seq 追平 |
| 7 | index.db 写入中途崩溃 | 事务回滚，游标不前进，重启重放成功 |
| 8 | 新消息写入但无本体对象 | message 事件进入 fts_messages |
| 9 | Worker 领取任务后进程崩溃 | 租约到期回收；超过 max_attempts 进入 failed |
| 10 | 人工修改后审批旧 base_version 提案 | 标记 conflict，不覆盖新版本 |
| 11 | 两个群存在同名 Alias | 按 scope 严格隔离 |
| 12 | 两个数据库执行 integrity_check / foreign_key_check | integrity_check 返回 ok，外键违规数为 0 |
| 13 | 注入只有 objects、缺少子表的脏数据 | ontology integrity 检查准确报错 |
| 14 | Episode group_scope 与 objects.scope 不一致 | 复合外键拒绝 |
| 15 | A 群 Alias 指向 B 群对象或 A 群对象引用 B 群消息 | ScopePolicy 拒绝 |
| 16 | Worker A 租约过期、B 接管、A 恢复提交 | A 的 lease_token 校验失败，不能写业务结果 |
| 17 | 创建第二条 Global Scope | 部分唯一索引拒绝；scope_key 不一致由巡检检出 |
| 18 | 删除无血缘引用的 Episode 父对象 | Episode 子表按预期级联删除 |
| 19 | 直接物理删除含章节作品；执行专用递归清理 | 普通删除被 RESTRICT 拦截；专用事务完整清理，无孤儿父对象 |
| 20 | 在非 Global Scope 创建 Member | Repository 拒绝；完整性巡检能发现绕过写入 |
| 21 | 同群不同人或不同时间发送相同正文且无 server_id | 由稳定源 ID/时间精度/辅助身份区分，不因正文相同误去重 |
| 22 | 全量重建期间 world.db 持续产生新事件 | 以快照水位 H 构建，重建后消费 H 之后事件，无漏索引 |
| 23 | Worker 业务写入成功但 job 状态更新失败模拟 | 同一事务回滚，不允许业务结果和 job 状态分离 |
| 24 | 同一 account_group 被停用后发起检索 | L0 和 Search 入口拒绝该群访问，不返回群知识 |
| 25 | 新建/更新/删除 chunk、message、episode 的 FTS 与普通表一致性 | FTS rebuild/check 后结果一致；无孤立映射和旧索引残留 |

额外固定检查：

```sql
PRAGMA foreign_key_check;
PRAGMA integrity_check;
```

并执行：

```text
check_scope_integrity()
check_ontology_integrity()
check_index_integrity()
check_outbox_cursor_integrity()
```

### 21.1 M0 完成定义

M0 不以“文件和目录已创建”为完成标准。必须满足：

1. 两个数据库可以从空目录初始化。
2. 重复初始化不会破坏已有数据。
3. 外键、CHECK、复合外键和索引结构测试通过。
4. Outbox 增量同步、崩溃恢复和全量重建水位测试通过。
5. Worker 租约、旧 Worker 拒绝和事务回滚测试通过。
6. ScopePolicy 和完整性巡检测试通过。
7. v3 只读接入冒烟不修改 v3 的文件、数据库、端口和配置。
8. 首批 50 条黄金评测题可执行并保存 v3 基线结果。

---

## 22. 配置基线建议

`config.example.yaml` 至少包含以下配置组；密钥使用环境变量或本地未跟踪配置文件注入。

```yaml
app:
  name: wxbot-studio
  environment: local
  timezone: Asia/Shanghai

paths:
  world_db: data/world.db
  index_db: data/index.db
  backup_dir: data/backups
  model_dir: models

admin:
  host: 127.0.0.1
  port: 8889
  access_token: ""
  allowed_origins:
    - http://127.0.0.1:18889
    - http://localhost:8889

bot:
  host: 127.0.0.1
  port: 8899
  shadow_mode: true
  send_enabled: false

storage:
  busy_timeout_ms: 5000
  world_synchronous: FULL
  index_synchronous: NORMAL
  backup_interval_hours: 24
  backup_keep_count: 7

index:
  batch_size: 100
  tokenizer_version: cjk2gram-v1
  chunker_version: contextual-v1
  target_chunk_chars: 450
  max_embedding_tokens: 480
  message_index_policy: all_non_noise

router:
  max_input_tokens: 2500
  recent_message_count: 8

context:
  target_min_tokens: 8000
  target_max_tokens: 20000
  simple_chat_tokens: 6000

curator:
  max_steps: 12
  max_total_tokens: 100000
  timeout_seconds: 120

jobs:
  lease_seconds: 60
  heartbeat_seconds: 15
  max_attempts: 3
```

注意：这些是出厂示例，不代表所有模型和硬件适用。启动时必须校验模型能力、Token 上限、目录权限、端口占用和必要依赖。`max_embedding_tokens` 不得超过实际 Embedding 模型的有效最大序列长度减去安全余量。

---

## 23. 发布与冻结规则

### 23.1 冻结内容

V1.2 冻结：

- 总体分层和模块职责。
- `world.db` 权威真源、`index.db` 派生索引。
- Scope 类型及访问原则。
- 六大对象与固定关系建模方式。
- 路线 B 在线链路。
- Proposal-First 治理原则。
- Outbox、同步游标和 Worker 租约协议。
- M0 测试矩阵与 M0～M4 里程碑。

### 23.2 允许实施中调整的内容

以下内容可根据真实数据与压测迭代，但必须更新配置、测试和 ADR：

- Chunk 目标字符数、Token 上限和重叠长度。
- FTS 与向量融合权重。
- Reranker 触发阈值。
- 上下文分区预算。
- Worker 并发度、批大小和租约时长。
- 索引消息时间范围或去噪策略。
- 具体模型、Provider 和 Failover 顺序。

### 23.3 需要新 ADR 的重大变化

以下情况不得直接在代码里悄悄改变：

- 引入外部数据库或服务。
- 改变对象身份或 scope 类型。
- 改变消息身份算法。
- 改变权威数据存储形态。
- 让主回复模型重新获得工具写权限。
- 允许 Curator 绕过提案审批。
- 改变 v3 影子与切换安全边界。

---

## 24. 最终实施结论

这份文档是 `wxbot-studio` 的 V1.2 最终架构冻结基线与实施规格。它可以直接指导 M0 编码，但不能替代代码测试、真实数据验证和运行安全检查。

**进入 M0 的第一优先级：**

1. 实现 `schema_world.py` 和 `schema_index.py`。
2. 实现 `ScopePolicy`、`check_scope_integrity()`、`check_ontology_integrity()`。
3. 实现 Outbox Syncer、全量重建快照水位和增量追平。
4. 实现带 `lease_token` 的 Background Jobs Repository。
5. 完成 §21 的故障注入测试。
6. 用 v3 真库建立首批 50 条黄金评测题。

**M0 之前不做：** 完整管理台、Curator Agent 全功能、复杂前端、额外数据库服务和大规模模型调优。

最终目标不是继续把架构文档打磨得更长，而是先交付一个能够可靠建库、迁移少量真实知识、维护派生索引、执行检索并通过异常测试的最小可运行版本。该版本通过后，再按 M1～M4 推进。

> **冻结原则：架构不再大幅扩张；实现可以迭代，数据正确性、作用域安全、事务边界和可回滚性不得妥协。**
