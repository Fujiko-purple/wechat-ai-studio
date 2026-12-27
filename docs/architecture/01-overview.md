# architecture · 分层总览

`admin/offline.py` 在显式离线治理进程中检查外部存档及监听范围，并按路由和动作限制操作。`admin/app.py` 负责界面能力与后台生命周期，`tools/run_admin.py --offline-govern` 选择这个模式。沿用原群选择、治理、审批和工作库。见[管理台契约](../contracts/studio-console.md)和[部署说明](../runbooks/private-runtime.md)。

> 状态：**已落地**（分层与依赖为冻结内容；各层实现进度见 `docs/INDEX.md`）
> 权威：逻辑分层、子系统职责边界、单向依赖规则。
> 来源：母文档 §2；`docs/architecture/00-baseline-v1.2.md`

**当前扩展**：[ADR-032 分类发布与检索联动](../adr/ADR-032-classification-publication.md)已有实现。ontology负责分类规则、正式版本与审批，search负责有限目录和证据补查，context负责规划输入，pipeline装配与复核；curator与admin通过同一契约使用它们。正式分类、模板、record与受支持重组已接入同一治理任务，实际范围见[当前状态](../STATUS.md)。运行时不得反向导入curator工作区。

`curator/reading_coverage.py`负责版本绑定的字段区间与缺段；`task_workbench.py`提供read_material和已读权限；`source_paging.py`负责固定授权来源及长消息分页；`reading_recovery.py`折叠已确认纯读并重验断点。`session.py`只在成功模型请求确实收到完整观察后回调，`investigation.py`据此激活工作稿证据与注册程序输入。`manual.py`提供公开进度，管理台执行时间线按真实事件显示。见[完整阅读契约](../contracts/governance-reading.md)。

`admin/data_public_search.py` 和 `search/public_providers.py` 分别承担搜索管理和三家只读搜索接口。只有授权群的获准查询词能进入外部请求，`context/web_search.py` 只输出公开证据和尝试摘要。

`tools/migrate_account_settings.py` 只读核对 v3 文件，将提示词迁移稿和搜索配置分开写入 Studio 工作库。`storage/settings_import.py` 负责加密版本，`search/public_settings.py` 负责搜索授权和服务专用凭据。决定见 [ADR-022](../adr/ADR-022-settings-import-and-search.md)。

`curator/model_routes.py` 在预览和执行前核对治理任务使用的服务、模型与备用。`curator/session.py` 在同一预算下逐次记录实际尝试。`runtime/daily.py` 将可使用的成员动态模型绑定到日程确认内容。

`llm/routing.py` 解析账号每个阶段的模型与备用顺序，`llm/catalog.py` 合并该账号可用的服务，并在明确请求时读模型清单。`storage/local_secrets.py` 保护本机凭据。`admin/data_services.py` 处理服务登记与固定短句测试。管理台和执行路径共用同一份阶段定义。见[服务与模型](../contracts/llm-provider.md)与 [ADR-021](../adr/ADR-021-model-routing.md)。

检索层的 `search/chapter_links.py` 在单轮流程与检索实验室共用，只在规划已指明的章节中补找正文。治理工具仍按各自的授权范围取材。见[检索与编排](03-retrieval-and-compiler.md)。

`core/message_text.py` 提供只读的可见文字。`curator/discussions.py` 在限定知识范围内核对原话线索。`curator/ordered_sources.py` 核对有序长帖，`curator/trials.py` 在内存里分步试放改动，最后只向回放页提供比较结果。管理台 `admin/data_discussions.py` 复用真实时间线与本地试查，后文按需单独读取。见[试查接口](../contracts/studio.md)。

滚动备忘由 `ontology/conversation_memo.py` 保存管理员确认的正文与范围，`runtime/memo.py` 生成和管理草稿，`runtime/memo_calendar.py` 按显式启用的水位创建后台草稿。`curator/memo.py` 提供同一套固定提示，模型配置使用独立 `memo` 阶段。群回复把有效备忘送入 `rolling_memo` 分区。见[备忘契约](../contracts/rolling-memo.md)。

素材由 `ontology/media_assets.py` 在世界库内管理，`context/media_context.py` 按账号、群、原消息和时间准备图片载荷。`storage/schema_media.py` 是世界库版本 4 的增量。玩法由 `runtime/games/` 管理运行与试玩状态，显式命令接入接收队列及模拟回执。见[素材契约](../contracts/account-media.md)与[玩法决定](../adr/ADR-025-group-activities.md)。

独立事件接入由 `access/channel_feed.py` 保存上游事件，`runtime/channels.py` 控制账号群范围、接收会话与有限试答，`runtime/delivery.py` 保存不可变回复计划并核对模拟端凭据。管理台入口为 `/channels`。世界库版本6增加控制、计划与模拟账本；收件箱 `incoming.db` 一并备份。它不代表微信采集和真实发送适配器已实现。见[独立接入契约](../contracts/independent-channel.md)。

真实资料迁入由 `runtime/archive_import.py` 追加原消息及原知识快照，`runtime/identity_import.py` 补齐明确账号群关系，`admin/media_archive.py` 导入按账号去重的明文素材。`ontology/original_knowledge.py` 按现有授权读取原件，`curator/original_tools.py` 提供管家查询，`admin/routers/originals.py` 与 `/originals` 管理页展示来源差异。原件保留与正式治理对象更新分开，见[导入契约](../contracts/original-archive-import.md)。

## 1. 五个子系统

| 子系统 | 主要职责 | **不应承担** |
|---|---|---|
| Ontology | 对象、关系、作用域、版本、提案、血缘 | LLM 调用、检索排序、微信收发 |
| Search Engine | Trie、FTS5、向量召回、合并排序 | 回复生成、正式知识治理 |
| Context Pipeline | L0/L1、并行执行、上下文编译与拼装 | 直接写正式本体 |
| Curator | 只读探查、知识整理、提案生成 | 绕过审批修改正式数据 |
| Observability | Trace、用量、审计、性能诊断 | 改变业务决策结果 |

## 2. 目录 → 职责

```text
src/wxbot_studio/
├─ core/        配置、路径、进程内事件、日志与脱敏
├─ storage/     连接工厂、两库建表与迁移、备份、任务队列
├─ access/      微信读写、归一化、媒体、发送安全闸
├─ llm/         provider、能力声明、failover、熔断、用量
├─ ontology/    模型、Repository、作用域策略、完整性、提案、审计
├─ search/      分词、切片、向量化、重排、Trie、同步器、检索引擎、按需求筛选候选（selection.py）
├─ context/     L0 预热、L1 路由、L2 执行、L3 编译、联网
├─ pipeline/    准入、单轮编排、后处理、Trace
├─ curator/     手工管家、隔离工作区、视图定义和试查。旧脚本与新入口独立
└─ admin/       FastAPI 路由与管理台。routers/studio.py 和 data_studio.py 提供只读工作台、回复记录和试查
```

`context/numbered.py` 供本机有序原帖核对和规划输入共用。它只按开头编号、可靠发帖人和时间计算结构上的差异，不识别作品归属或改写问题。

媒体链路由 `access/media_intake.py` 校验明文清单和文件，`runtime/media_intake.py` 在已授权的本地账号群内完成原子入库和消息绑定，`runtime/media_calendar.py` 仅扫描显式启用账号。`access/image_payload.py` 生成有界模型图片，`context/media_context.py` 保持当前图、引用、提问者近图顺序。`context/sticker_selection.py` 提供只读目录和选择复核，`runtime/worker.py` 在模拟成功后记录表情次数。原件与历史发送计数不改写。

群内玩法已按用户要求收敛为塔罗。`runtime/games/service.py` 确定每日牌面，`policy.py` 管账号默认与群覆盖；`pipeline/game_reply.py` 可用主回复模型链追加人设解读，原抽牌结果始终由程序保留。其他玩法代码和入口已移除，已有工作库历史保留。

`context/timeline.py` 只做本轮发言人标记、时间显示与连续窗口选择。`context/grounding.py` 在当前群权限内读取记录，`context/compiler.py` 负责渲染。群回复和实验室共用这些函数，规划器与治理 Agent 均不能重排主回复的群聊。见 [ADR-015](../adr/ADR-015-continuous-group-timeline.md)。

[分段提示词](../adr/ADR-017-prompt-sections.md)由 `admin/prompt_sections.py` 说明位置和预览边界。`curator/prompt_rules.py` 在任务确认时绑定适用段，独立核对与正式审批不受偏好控制。

群 AI 的账号偏好由 `pipeline/preferences.py` 在单轮开始时读取。`pipeline/recording.py` 汇集规划和回复阶段实际尝试与可选的脱敏诊断。`core/logging.py` 提供凭据过滤。账号版本、试验用量和诊断写入同目录管家工作库，由 `storage/worklog.py` 管理。记录失败不阻断群 AI，正式知识仍只认世界库。范围见 [ADR-014](../adr/ADR-014-studio-console.md)。

管理台沿用原安全中间件。所有主页面继承 `templates/base.html`，图标集中在 `_symbols.html`。解锁页单独加载公开样式，不暴露其他管理资源。

| 页面与职责 | 维护位置 |
|---|---|
| 导航、侧栏、快速查找、帮助、同源请求 | `app.py`、`static/admin.js`、`admin.css` 与 `studio.css`，后者提供基础样式和群工作区布局 |
| 工作台、回复记录、试查、跨页知识查找 | `routers/studio.py`、`data_studio.py`、`studio.js`，复用检索器和上下文编译器。隔离对照由 `curator/view_trials.py` 组织，不被群聊入口调用 |
| 主回复的编排对照 | `static/reply-layout.js`、同名样式和固定的虚构群记录，入口为 `/studio#lab/layout`。`tools/eval/reply_layout.py` 构建配对的 L4 请求，`tools/eval/model_turns.py --live --continuous` 在临时库检查实际群回复链 |
| 知识库与动态视图 | `routers/views.py`、`static/views.*`、`templates/views.html`。选择与投影由 `curator/views.py` 校验，`curator/view_store.py` 追加偏好版本 |
| 编号缺项草稿 | `curator/ordered_sources.py` 只读对齐原帖。`curator/sequence_review.py` 核对三条原帖的衔接、试查并提出单条草稿。`ontology/draft_policy.py` 在人工送审和批准时复查依据与相邻版本 |
| 群消息价值筛查 | `curator/screening.py` 为普通群消息任务按需筛查原话，检查候选的直接依据、时效与私人信息，输出可复查的逐条结果 |
| 群聊原题回答对照 | `curator/topic_turn.py` 复用普通规划、检索与主回复，`curator/shadow.py` 固定模型并过滤敏感标识。`admin/data_topic_turn.py` 处理预览、确认及用量，`static/topic-turn.js` 展示三组差异。[约束](../contracts/studio.md#分类草稿与群聊原题的回答对照) |
| 撤下与恢复知识 | `curator/archive_review.py` 核对明确名单与评估结果。`ontology/archival.py` 在批准、恢复、同步时验证同一对象与审计关系。`static/govern-archive.js` 提供条目选择和影响预览，`admin/routers/inbox.py` 处理人工决定。见 [ADR-016](../adr/ADR-016-knowledge-archive.md) |
| 按内容发现主题 | `curator/discovery.py` 在管理员确认后，用现有知识节选归纳主题、对照建议、逐条试分与复核。结果随任务存入工作库，不增加正式对象类型 |
| 试分后的检索 | `curator/topic_probe.py` 用管理员输入的问题核对草稿的用途，`curator/semantic_trial.py` 复用选材与补查。`admin/data_atlas.py` 可按同批主题的并集和交集展示，不改正式关系 |
| 分类草稿与对照 | `curator/suggestions.py` 按当前账号和群校验已完成的管家试分。`curator/view_audit.py` 支持规则草稿和已保存版本的独立抽查。`static/suggestions.*` 在知识视图内显示任务、主题与逐条对照。`static/topic-flow.js` 呈现原有归属与新主题的对应关系、同名线索及有效比对意见 |
| 当前知识地图与复查 | `admin/data_atlas.py`、`static/atlas-live.*` 与共用地图组件。群内变化标记由 `curator/views.py` 计算，`static/knowledge-watch.js` 协调前台刷新。复查样本使用 `curator/view_checks.py` 与 `static/view-checks.js`，只在工作库记录 |
| 知识可视化原型 | `routers/views.py` 的 `/views/demo`。独立模板 `atlas.html` 和 `static/atlas*` 共用合成条目与选择状态，不访问数据库或模型 |
| 对话式治理 | `routers/govern.py`、`static/govern.*`、`templates/govern.html`。服务入口 `curator/manual.py`，范围 `manifest.py`，进度 `workspace.py`，每日覆盖与批次明细 `coverage_report.py` 和 `static/govern-coverage.js`，执行 `runner.py`，目录 `inventory.py`，工具循环 `investigation.py`，旧规则查阅、版本比较与重组 `view_tools.py` |
| 正式分类与历史试算 | `ontology/classification_registry.py` 提供版本和定向元数据，`search/classifications.py` 控制辅助预算，`pipeline/turn.py` 核对授权与证据，`curator/topic_turn.py` 区分当前、历史分类与草案对照。见[分类契约](../contracts/classification-publication.md) |
| 重组与试查 | `admin/data_reorg.py` 只读选择对象，`curator/reorganization_store.py` 校验草稿，`ontology/reorganization.py` 管理正式变更集，`curator/reorg_trial.py` 在副本比较，`curator/reorg_index.py` 在审批后同步。见[同步契约](../contracts/outbox-sync.md) |
| 注册程序回执 | `curator/program_inputs.py` 校验可见引用，`curator/program_dispatch.py` 在三处重验后使用已有注册执行器，`curator/program_ledger.py` 在工作库分任务、操作与尝试保存公开记录和限量产物。见[治理契约](../contracts/governance.md) |
| 模型能力观测 | `llm/capabilities.py` 保留服务声明和按账号的显式观测；`admin/data_services.py` 校验当前行，`admin/static/model-settings.js` 负责确认与过期结果隔离。见[服务与模型](../contracts/llm-provider.md) |
| 人工管家与回执 | `curator/agent_programs.py` 绑定可见材料，`curator/reorg_tools.py` 只保存重组工作稿，`curator/program_recovery.py` 核实原任务回执，`curator/program_view.py` 返回受限详情。接口见[治理契约](../contracts/governance.md) |
| 时效原话 | `ontology/timed_evidence.py` 绑定对象、窗口、消息和身份，`search/timed_classifications.py` 接入分类补查，`curator/timed_trial.py` 用于治理任务反例核验。见[分类契约](../contracts/classification-publication.md) |
| 工作稿人工核对 | `admin/data_memory_review.py` 逐项验证、预览和提交，`admin/data_internal.py` 提供管理台授权投影。见[治理契约](../contracts/governance.md) |
| 记忆工作稿消费 | `runtime/memory_drafts.py` 核对确认事件和队列，`runtime/memory_model.py` 仅适配当前授权位置，`runtime/memory_worker.py` 由 `admin/app.py` 启停，不由主回复或页面读取动作启动。见[后台契约](../contracts/background-jobs.md) |
| 成员单日工作稿 | `curator/summary.py` 根据精确成员身份按日期试算，`admin/static/govern-day.js` 选择日期、核对授权和原话。仅使用私有任务记录，不写现行动态 |
| 分类样本与独立抽查 | `curator/view_checks.py` 绑定已指定样本和版本，`rule_trial.py` 实测自动规则，`view_audit.py` 在明确授权后独立核对其他静态条目。视图页预览并启动，管家页呈现差异 |
| 管家执行历史与断点 | `curator/session.py` 管模型步进、上下文和用量，`activity.py` 管公开记录与按需明细，`recovery.py` 管重验条件，`admin/static/govern-activity.*` 按批次和轮次显示，`admin/static/govern-history.js` 查找同群旧任务 |
| 查找群聊原话 | `curator/source_match.py` 和 `curator/source_review.py` 查找当前群原文、核对被选片段和独立证据。`admin/static/govern-sources.js` 管理候选、背景与确认。依据和时效核对见[契约](../contracts/manual-governance.md) |
| 调查与实测 | `curator/catalog_tools.py` 核对目录，`comparison.py` 与 `static/govern-comparison.js` 负责同名、相同正文与同源核对，`rule_trial.py` 在真实可见集合上试算分类条件和反例，`curator/evidence_tools.py` 定位原段、试查目录和区分命中与可答性 |
| 试查、送审与批准 | `curator/trials.py` 使用 `storage/db.py` 内存连接模拟改动。`curator/drafts.py` 管理草案、重复决策和提案。`ontology/draft_policy.py` 与 `approval.py` 执行来源和权限复核 |
| 语义选材实验 | `curator/semantic_trial.py` 核对材料编号、动态视图候选与补查，`curator/question_review.py` 将操作者选定的对照作为可重验步骤，`tools/eval/semantic_replay.py` 固定合成规划、按输入指纹离线复测 |
| 审批后复测 | `ontology/approved.py` 定位审核目标和依据，`search/approved_sync.py` 核对或补齐单项索引，`curator/recheck.py` 复用原问法与检索编译器。单项同步不消费队列 |
| 全库概览、全库检索、长文阅读 | `data.py`、`overview.css`、`data_wiki.py`、`data_bookshelf.py`、`static/library.*` |
| 管家任务、审核与操作确认 | `data_curator_runs.py`、`data_inbox.py`、`review.css`、`inbox.js`。写操作仍走审批服务 |
| 回复详情、上下文与虚构示例 | `routers/activity.py`、`data_context.py`、`templates/context.html`、`static/context.*`。`static/turn-example.json` 来自虚构群一次实测，不带真实账号或群链接 |
| 人工复测题 | `data_cases.py`、`routers/studio.py`、`templates/_cases.html`、`static/cases.*`。操作者的标记在 `storage/worklog.py` 的工作库内。复用实验室的本地检索，先取材，后按标记核对。不会将预期传给检索器 |
| 实时日志 | `core/events.py` 按管理台实例保留有限事件，`routers/runtime.py` 负责绑定、增量推送和主动巡检，`templates/runtime.html` 与 `static/runtime.*` 展示。群 AI、管家、模型切换和工具各自在实际执行处发布，不从历史表倒放 |
| 执行记录与用量 | `routers/activity.py`、`data_activity.py`、`model_records.py`、`templates/activity.html` 与 `static/activity.*`。按实际请求和可核对的历史合计汇总 |
| 人设与模型顺序 | `routers/assistant.py`、`data_assistant.py`、`templates/assistant.html` 与 `static/assistant.*`。上述三组页面共用 `static/console.css` 和 `static/console.js`，见[接口](../contracts/studio-console.md) |
| 来源、调用与运行诊断 | `data_lineage.py`、`data_traces.py`、`data_ops.py`、`inspect.css`、`ops-refresh.js` |

演练入口 `tools/eval/practice.py` 用虚构资料创建独立目录和本机管理台，复用当前管家、审核与视图。显式加 `--new --reply-demo` 才会在新演练群内运行一次带诊断的群 AI 回复。运行方法和失败样本见[演练记录](../../tools/eval/README.md)。

本机成套备份工具 `tools/studio_snapshot.py` 使用只读连接核对世界库和工作库，恢复到独立目录。管理台只展示文件元数据，使用步骤见[运维说明](../runbooks/ops-and-troubleshooting.md)。

运行状态通过 `search/index_integrity.py` 核对知识版本。离线 `tools/align_index.py` 按 [同步契约](../contracts/outbox-sync.md) 生成独立对照副本。

数据范围、错误语义与交互入口见 [管理台接口与试查范围](../contracts/studio.md)。

连续处理按 [ADR-018](../adr/ADR-018-runtime-checkpoints.md) 实施。`access/tail.py` 从指定群只读分页。`runtime/inbox.py` 核对授权并同事务入库和排队。`runtime/queue.py` 管理每群领取及分段回执。`runtime/worker.py` 调用已有的单轮管线，并在本机预演回执。接入边界和故障处理见[接入契约](../contracts/access-event.md)。

`runtime/isolated.py` 在临时目录准备独立的库，`search/text_snapshot.py` 复用全文核对逻辑，`runtime/observe.py` 管理观察时长、触发和清理。`admin/data_rehearsal.py` 提供本群预览和确认。命令行入口是 `tools/watch_group.py`。两者在 `pipeline/trials.py` 记录经授权的模型尝试与用量。参考[操作手册](../runbooks/studio-console.md#观察新群消息和试答)。

`admin/data_rooms.py` 将存档和当前只读来源分开，按当前账号群核对发言者和原话。`runtime/archive.py` 只在确认后追加缺失消息。`storage/snapshot.py` 为管理台与 `tools/studio_snapshot.py` 复用同一份成套备份逻辑。详见 [ADR-019](../adr/ADR-019-room-archive.md)。

[每日动态](../adr/ADR-020-member-schedule.md)由 `runtime/calendar_service.py` 在服务运行时检查已启用的日程，`runtime/daily.py` 核对本群身份、预算与来源。管理员配置通过 `admin/data_daily.py` 保存。`curator/summary.py` 只生成与原话关联的成员工作稿。

## 3. 单向依赖（硬约束）

```text
admin / curator / runtime
        │
        ├──▶ pipeline
        │
        ├──▶ context ──▶ ontology ──▶ storage
        ├──▶ search  ──▶ ontology ──▶ storage
        ├──▶ access  ──────────────▶ storage
        └──▶ llm     ──────────────▶ storage
```

规则：

1. **下层不得 import 上层**。
2. `ontology` 不依赖 `llm`、`context`、`admin`。
3. `search` 不知道微信回复流程，只读权威数据、维护派生索引。
4. `pipeline` 负责装配，不直接写 SQL、不实现检索算法。
5. `admin` 只通过领域服务操作数据库，路由函数不拼业务 SQL。
6. 跨模块数据用明确的 Python 类型 / dataclass 传递。

## 4. 两条数据流（目标分工，部分尚未接线）

**写入侧（记忆怎么长出来）**

```text
微信消息 → access 归一化 → messages(world) + outbox(同事务)
                                  ├─▶ Syncer ─▶ index.db（可搜索）
                                  └─▶ Worker ─▶ episodes（情景封口，幂等）
Curator 只读探查 ─▶ proposals ─▶ 人工审批 ─▶ objects/子表 + audit + outbox
```

**读取侧（一轮回复）**

```text
gate ─▶ L0(纯代码定 scope、扫 Trie) ─▶ 每轮 L1(出 SearchPlan)
     ─▶ L2(本体精确 / FTS / 向量 / 可选 rerank，全过 ScopePolicy)
     ─▶ L3(去重、排序、拼装 ContextPacket) ─▶ L4(只写字) ─▶ postprocess ─▶ 发送闸
```

群回复设置由 `ontology/room_policy.py` 读取和校验，`runtime/room_controls.py` 在世界库事务内应用设置并结束旧队列。管理台与接收、流水线共用这些规则。接口及暂停恢复语义见[接入契约](../contracts/access-event.md#本群回复规则)。

## 5. 实现状态和下一步

管理台治理新增的模块只适配既有能力：`curator/task_workbench.py`统一正式分类/模板/record工作稿的纯准备、依据重验和人工提交；`task_reorganization.py`将只读重组候选接入原工作区；`program_context.py`从真实任务操作构造注册分析程序的可信输入。`Manual → runner → investigation → Session`仍是任务主循环，Journal保留草案，world保留人审提案、提交审计及生效知识，索引仍派生。

前端`govern-workbench.js/css`集中显示成果和核对操作，`govern.js`继续负责任务/范围及原模式；重组页通过已授权范围和draft定位接续。工具/恢复/人审约定见[工作区契约](../contracts/manual-governance.md)，没有新增通用Harness或独立审批系统。

进度以 STATE 当前交接 为准。已有模块不等于端到端接线完成，特别注意 Trie、情景构建、每日成员动态、按需治理和检索效果。[V2 总纲](00-memory-v2.md) 与 [实施顺序](06-delivery.md) 复用上述目录，不新增服务。当前 access 仅只读接入，不提供发送实现。

## 6. 权威指针

| 内容 | 位置 |
|---|---|
| 分层与依赖原文 | `00-baseline-v1.2.md` §2 |
| 状态快照 | `docs/INDEX.md` |
| 波次计划 | `docs/PLAN.md` |
| 跨模块契约 | `docs/contracts/`（运行时共享类型见 `runtime-dto.md`） |
| 关键决策 | `docs/adr/` |
