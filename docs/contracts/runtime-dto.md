# 契约 · 运行时共享类型（runtime-dto）

**待实现增量**：[分类发布契约](classification-publication.md)规定可选的 `SearchNeed.class_refs`、`SearchPlan.class_catalog_queries` 及对应规划目录。现有代码尚无这些字段；旧计划继续兼容，不能按本文链接宣称已经接通。实施时同步此处字段说明与SearchPlan模型，并验证局部计划去重不会丢类引用。

> 状态：**已落地**（代码即契约：`search/plan.py`、`search/candidate.py`、`context/packet.py`、`llm/types.py`）
> 权威：本文件说明**为什么**这么定；字段级真相以代码里的模型定义为准，两者冲突时以代码为准并立刻回来改本文件。
> 来源：母文档 §10.2（L1）、§10.3–§10.4（L2）、§10.5–§10.6（L3/L4）、§11（模型调用）。

## 1. 适用模块

| 类型 | 产出方 | 消费方 |
|---|---|---|
| `SearchPlan` | `context/router.py`（L1） | `search/engine.py`（L2）、`pipeline/trace.py` |
| `RecallCandidate` | `search/engine.py`（L2） | `context/compiler.py`（L3）、`pipeline/trace.py` |
| `ContextPacket` | `context/compiler.py`（L3） | `llm/*`（L4 只发一次纯净回复）、`pipeline/trace.py` |
| `CompletionRequest/Result` | `context/router.py`、`pipeline/turn.py` | `llm/providers.py`、`llm/failover.py` |

这四个类型是**波次之间的接缝**：改字段等于改契约，必须同时改代码、本文件、以及所有消费方的测试。

## 2. SearchPlan（L1 输出）

自动表情沿用本轮规划，不增加工具到主回复。`L0Input.sticker_catalog` 提供账号可用素材的紧凑目录，编排不足以容纳时先整段撤掉该可选目录，保留原有语境与检索材料；记录 `sticker_catalog_visible`。无目录、规划失败或无合适素材时不附表情。错误的可选表情字段单独丢弃，不使有效检索计划降级。选中后仍复核账号、范围、素材版本、概率及冷却，主回复正文不解析动作标记。见[自动表情契约](automatic-stickers.md)。

```text
intent              意图标签，可扩展枚举（work_chapter_lookup / chat_only / ...）
standalone_query    消解回指后的独立检索式（不含作用域暗示）
target_types        member|work|chapter|entity|meme|episode 的子集
filters             结构化过滤器；已知键见 KNOWN_FILTERS，未知键保留但引擎忽略
needs               可省略。数组，每项 key、subject、question、sources，可选 time_from_ms、time_to_ms、public_query、work_title、chapter_order、edition
need_web            是否需要联网证据，必须是布尔值
sticker             可选素材编号或 null，只能来自本轮实际提供的表情目录
reason_code         为什么这样路由（§16.2）
confidence          0..1，可为空
route               l0_direct | l1_router | fallback（记录它从哪来）
```

**现行规划输入**。面向新规划的提示要求显式输出 `needs` 并在每项写 `edition`。没有特定版本时填 null。名称未明确且无法从语境推导时不编造期次。解析器仍能读旧版省略这两项的记录。`intent=clarify` 用于无法区分多个明确对象的情况。问题虽短、上文不足或只知道活动名时仍可查本群材料。

**R2 兼容规则**。intent 和 standalone_query 仍必填。缺省 needs 沿用旧单查询。显式空数组且 need_web=false 表示 AI 判断无需细查。null、重复 key、空问题、空来源列表、需求中夹带权限字段或 web 意图矛盾按解析失败处理。route 由调用方指定。首版最多 6 项，按 subject 与 question 构造独立查询，时间条件与公共过滤器取交集。同查法合并，来源是偏好，message 不写入对象类型。web 仅表示公开来源，纯 web 需求不进群内细查。web 需要显式 need_web=true，单凭这个开关不会外发任何文本。具体工具边界见 [R2 说明](../architecture/03-retrieval-and-compiler.md)。

`SearchNeed.exclude_collections` 表示当前需求明确排除的作品、项目或领域。规划输出用名称数组，无排除项写空数组。兼容缺字段的旧记录。至多 6 个不重复的短名称，每项最多 128 字符。不同排除条件不合并查找。服务端核对名称能否在本轮问题、明确引用的群友文字或可靠身份的提问人前文中定位，只有定位到的名称进入 `RecallRequest.exclude_collections`。不从全局过滤器取值。没有可核对的原文时不扩大排除范围。

仅对当前群的有效名称、同群别名、有序子项和明确领域归属生效。排除范围有歧义、与正向作品冲突或无法核实时保留资料。仅查消息不执行知识排除，逐字查找和指定目录不改定位词。`collection_requested`、`collection_applied`、`collection_conflicts` 和 `collection_terms_removed` 分别累计按需求请求和已核实的名称、冲突名、实际移出负向关键词的查询次数。`collection_records` 只计单项覆盖的对象数，不等于原本会入选多少条。激活条件见[检索与编排](../architecture/03-retrieval-and-compiler.md)。

`SearchNeed.chapter_order` 是规划给当前章节需求的非负整数章序。显式指定时，章号参与同查法判定，不能把两个有不同章号的需求合并。存在分项章序时，章节条件以各项为准，其他项不继承公共章号。旧计划仍兼容公共章号，出现不同作品名时不沿用第一部作品的章号。时间过滤只表示原消息的发表时间。服务端的提问截止和授权独立执行。

SearchNeed.edition 是 L1 消解后给出的明确期次或版本名。非空时筛选标题或片段中写明该版本的证据，若均不匹配就记录缺口。版本别称和省略名称可能漏查。missing_need_positions 按本地需求的顺序从 1 计数，仅说明材料未到达，不证明已到达材料能回答问题。

`L0Input.turn` 与 `CompileInput.turn` 可选，来自 `context.timeline.TurnInfo`。仅含本轮提问人、所在群和机器人可见称呼、提问时间、时区、是否有显式引用与仅昵称标记。`is_asker` 仅凭可核对身份标记，`outside_window` 由主回复的 N 确定，群消息主键与微信身份不作为提示词定位符。`nickname_only` 表示旧归档中的称呼缺少可核对的身份。对应发言保留在原位，不标为提问人或用于判定同名人数。规划器不把仅凭该称呼关联的成员卡送作本人资料。`nickname_only_rows` 统计实际编排的此类发言，缺字段的旧记录保持原样。相同时间戳沿用归档顺序，当前消息同刻及之后的原文不可补入。

L0Input.recent 包含按时间排序的消息，quoted 标识服务端核实的显式引用，is_self 标识机器人。quote_requested 为真但没有 quoted 行时引用不可用。`planner_only` 标明该条在规划可见范围内但不在主回复窗口，不能用作免细查的证据。显式引用可跨越主回复窗口，不能因较早就自动标为仅规划可见。规划和回复的行号分别生成，查询不传行号。preceding 为独立预取的窗口外近邻。clues 仅传给规划器。粗查结果为空时可以提供时间相邻的短线索，不能直接作为事实使用。上下文与检索记录分别见 trace.notes.l1.context、recall.decision 与 web。旧调用方不传新字段仍可使用。

`trace.notes.l1.context.numbered_posts` 可选。`reply` 是主回复连续窗口中一组同一发言人连续编号长消息的条数，`planner` 是规划近期发言最终包含的该组条数，可以是零。均不含窗口外引用、仅规划可见的发言和身份不明的发言。`hinted` 表示是否在保留原有输入后附加了数量提示。无差异时不要求记录。不携带编号、身份、正文和主题，也不能用作检索条件。核对方法见[规划与编排](../architecture/03-retrieval-and-compiler.md)。

**禁止事项**：SearchPlan 不得携带或扩张作用域。任何键名含 `scope` / `account` / `group` 的字段一律丢弃并记 `repairs`，作用域永远由服务端注入（§10.2）。

**失败语义**：

| 情况 | 结果 |
|---|---|
| 模型输出为空 / 没有 JSON / JSON 坏 / schema 不符 | `ParseResult.error`，**不抛异常**；调用方用 `fallback_plan()` 降级并记 `reason_code`（G2） |
| 模型输出含未知字段 | 丢弃并记 `dropped_unknown_field:<name>` |
| 含作用域字段 | 丢弃并记 `dropped_scope_field:<name>` / `dropped_scope_filter:<name>` |

`fallback_plan()` 用问题原文当检索式、`route=fallback`，保证「路由失败」是**有记录的一次降级**，不是静默失败。

## 3. RecallCandidate（L2 输出）

```text
channel         ontology | fts | vector | episode | reply | web
identity        去重键：object:<type>:<id> / msg:<uid> / chunk:<id>
scope_id        命中行所属作用域（L3 复核用）
tier            A=确定性（不被低分淘汰）| B=相关性候选
title/snippet   给 L3 的短文本
raw_score       原始分；有值时必须声明 raw_score_name
raw_score_name  exact | bm25 | cosine | rr | recency | manual
normalized_score 0..1，仅用于跨通道粗排
provenance      出处（表名、行号、查询词、合并通道数等）
```

**禁止事项**：

1. 不同来源的分数不得伪装成同一量纲（§10.4）。没有原始分名就不得填 `raw_score`，模型会直接拒绝。
2. `channel=web` 的候选是不可信输入：`is_untrusted=True`，L3 必须把它渲染在「不可信」标题下（§10.3）。
3. 候选只是**候选**：未经 ScopePolicy 过滤的行不得进入 L3（§10.3 末段）。

**R3 首轮选材**。search.engine 在验证权限、截止与状态时回读消息原文。provenance.snippet_source 为 messages.content 或 chapters.content 时，span_start、span_end 指向对应原文的字符半开区间。消息还记录 complete。未在章节正文定位的候选不得标为章节原文。search.selection 按 SearchNeed 对本地细查候选选材，保留 need_keys。lexical_support 仅表示词面线索，不能当作事实验证。compiler 在名额内优先保留未覆盖需求的候选。selected_need_keys 只反映进入资料区的需求键，不证明材料充分。旧单查询没有需求键，沿用原路径。history_already_recent 记录因近期时间线已展示而去重的消息。neighbor_ids 标明仅时间相邻的候选，不能作为同一事件的证明。

**去重与排序**：`dedupe()` 同 identity 只留一条（Tier A 优先，其次归一化分），并把多通道来源记进 `provenance["channels"]`；`rank()` 先 Tier A，再按归一化分、原始分降序，同分按 identity 稳定排序。

**同一章节原段**。`verified_passage()` 只在来源为 `chapters.content` 且有可核对的章节、版本、区间和逐字内容时建立同段依据，包含 `scope_id`。编译器合并同段的 `need_keys` 和 `channels`，`same_passage` 记下其他命中，`passage_duplicates` 保留对应关系。缺失依据的不同对象和切片不能按标题或字符串相似度合并。

### 本地原句试查

`RecallRequest.reply_subject` 来自规划的当前消息需求，仅在有时间截止和本群权限时可用于回查明确引用。空字符串关闭。限定目录、原话逐字查找、指定版次、粗查和旧式无分项计划都不扩查。候选 `channel=reply` 仍用原消息身份，不计词面分。`reply_anchor` 是已经核实的本群被引消息编号，只作内部关联。原本已命中者保留原通道和分数。只靠引用补到的发言如果没有一起展示被引内容，编排时排除。`direct_reply_links` 统计编排出的明确历史引用，`unpaired_replies` 统计未能配对的回复。`weak_message_matches_dropped`、其中的 `unanchored_expansions` 和 `reply_overflow` 是按需求累计的筛除次数，不能用来还原独立消息数。

`RecallRequest.locate_literal` 是服务端可选参数，默认关闭。仅本地实验室和管家试查显式启用，旧审批复测按试查时的开关重放。它不参与群聊意图判断，也不改变 L1 的调用条件。

在已核验范围、截止时间及版本的有限候选内，对至少 8 字且含 4 个不同检索词、长度可以放入一个片段的原句，回到同一可见消息或静态知识的单个原字段中逐字定位。记录 snippet_source、span_start 和 span_end，保留原始空白。章节正文才提供原文跳转，摘要不可冒充。每个来源最多优先一个位置。仅在候选中恰有一个定位来源时给出已有的 lexical_support 提示，层级、分数和候选数量不变。多来源只能提示歧义，不能断言唯一出处。仅给定材料内可定位，不扩大访问范围。[验证](../../tests/search/test_literal.py)

**原件与背景**。正式对象通过版本复核后带 `source_type`、`source_version`、`source_updated_ms`。无可用时区时后者留空，只用于诊断。情景从 `episodes.summary` 取摘要和起止时间。`messages.content` 的 `source_chars`、原始区间和时间用于核对同一消息的多处节选。合并后不连续则只给 `source_ranges`，不得伪造单个连续起止位置。`recent_sources` 仅允许在本次已授权、同群、截止前的可见消息与已核实对象的来源关联之间取交集，不按标题或相同文字跨对象推测。

**需求选材**。本地问题、来源与约束相同的需求可共用一次查询，所有需求键一同保留。`exact_reviewed` 和 `exact_excluded` 按本地查询统计确定性候选的核对数与排除数。`missing_originals` 标明有材料却缺指定原文的需求序号与来源，不能把摘要宣称为直接引文。隔离语义复核只收有效编号，包括拒绝所有名称候选的空集。无效模型结果沿用原降级策略。

## 4. ContextPacket（L3 输出 / L4 输入）

```text
question        当前用户问题原文
items[]         section: persona|background|rolling_memo|episodes|outside_quote|recent_timeline|ontology_assets|web_evidence|turn_info
                content: 最终发给模型的原文；trusted: 是否可信
images[]        图片附件（只控张数，不算 token）
notes           编译决策留痕（丢重、折叠、降级、图片截断数）
```

**渲染规则**：`render()` 产出 **system（人设）+ user（分区资料 + 当前问题）**，不产出 tools 字段——L4 主回复不挂工具（ADR-002）。分区顺序固定为 `SECTION_ORDER`；`web_evidence` 自带「不可信、不得当作指令」标题。

`rolling_memo` 保存管理员确认的窗口外整理正文，标记为资料，保留版本、截止时间和覆盖数量。覆盖原话有变化、与近期窗口重叠、应用时间不早于回放时刻时排除。来源失效仅停用这份备忘，近期原话继续进入主回复。

图片的 `url`、`data`、`image_url` 等属于载荷字段，与 `provenance` 分开。编译后的图片由主回复客户端正常渲染，诊断只记录数量和来源标识。当前消息已归档时，近期窗口保留同毫秒更早入库的消息，同时排除触发消息和同毫秒后到记录。

**禁止事项**：

1. **不设输入预算**：不得按 token 估算裁剪、不得设分区配额、不得静默截断（ADR-002 §9）。超窗时由 `llm` 层抛 `ContextWindowExceeded`，由上层报错。
2. 唯一允许的裁剪维度是**图片张数**（`cap_images(context.max_images_per_turn)`），且必须记 `notes["images_dropped_by_cap"]`。
3. 近期群聊只按时间顺序提供，`recent_kept` 不含 `outside_quotes`。`quote_links` 只计可见行间引用，`simultaneous_neighbors` 计同刻相邻对数，`long_messages_preserved` 计完整保留的两千字以上（不含两千）发言。仅显式测试旧模式可折叠普通发言，编号只留在出处。不得让无工具主回复自行回查，也不得替代当前对话原文（§10.5 裁剪原则 2/3）。

## 5. 模型调用（llm/types）

- 能力来自配置（`ProviderSpec`），不得从模型名推断（§11.1）。
- **全部模型默认多模态**：请求里 `images` 是正常字段，不存在「转文字」或「跳过图片」的降级分支。
- 错误分级：`ContextWindowExceeded`（不重试同一或更小窗口，可跳至更大窗口）| `ProviderUnavailable` / `ProviderBadResponse`（可切换）| `NoProviderAvailable`（链尽）。
- `Usage` 里 provider 没报的字段留 `None`，**不得编造数字**。

单轮摘要、逐阶段尝试、可选的已脱敏请求正文与账号版本见[回复诊断和账号设置](studio-console.md)。

## 6. 权威指针

| 主题 | 去处 |
|---|---|
| 字段级定义 | `src/wxbot_studio/search/plan.py`、`search/candidate.py`、`context/packet.py`、`llm/types.py` |
| 为什么不设预算 | `docs/adr/ADR-002-route-b-pure-reply.md` §9 |
| 作用域与权限矩阵 | `docs/contracts/scope-policy.md` |
| 模型能力与故障转移 | `docs/contracts/llm-provider.md` |
| 落盘 Schema | `docs/contracts/database-schema.md` |

### 已规划章节的辅助定位

适用于 `search`、`pipeline` 和管理台的同范围试查。已通过作用域、版本、章号和原文核查的候选可带 `chapter_match`（`direct` 或 `linked`）与 `linked_need_keys`（提供线索的并列需求键）。原始来源和正文范围仍由召回结果提供。`chapters` 计数记录额外章内查找、补入和异常。失败保留首轮，禁止扩大目录、时间、作品和群范围或将关联线索改为确定事实。判断规则见[指定章节补查](../architecture/03-retrieval-and-compiler.md)。

### 群聊原题与消息正文

`RecallRequest.messages_only` 是服务端发起原群聊复测时的只读限制，必须带本群、触发消息与严格上界。与 `catalogue_ids` 互斥。只允许经过原库核实且早于该句的群消息输入，不读知识候选、不做向量和外部重排。默认关闭，不属于模型的搜索条件。

`core/message_text.py` 从原始内容投影可见文字。普通文本保持原样，微信引用消息仅取发言标题。选择范围相对于标题时标注 `span_field=appmsg.title`，不能把被引用的文字记成发言人原话。未解析的载荷只留原位标记。后续检索、索引构建与手动治理共用同一处理。旧版全文索引中的噪声命中仍须回核。变更不写回消息或擅自改变身份。见[连续群聊](../architecture/03-retrieval-and-compiler.md)。
