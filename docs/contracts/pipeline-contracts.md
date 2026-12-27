# 契约 · 单轮管线（pipeline）

> 状态：**已落地**（代码：`pipeline/gate.py`、`pipeline/turn.py`、`pipeline/postprocess.py`、`pipeline/trace.py`）
> 权威：一轮对话的准入、编排顺序、失败语义、Trace 内容与脱敏。
> 来源：母文档 §10（在线管线）、§16.1–§16.3（TurnTrace）、§18.1（分项计时）；ADR-002 §9（不设输入预算）。

## 1. 适用模块

| 模块 | 职责 |
|---|---|
| `pipeline/gate.py` | 入站准入：这条消息轮到我们说话吗（纯函数） |
| `pipeline/turn.py` | 单轮编排：gate → L0 → L1 → L2 → L3 → L4 → 清洗 → Trace |
| `pipeline/postprocess.py` | 回复清洗、分段、@ 前缀、协议泄漏拦截（纯函数） |
| `pipeline/trace.py` | TurnTrace 构造、脱敏、按节截断、落库 |

### 历史窗口试算

`preview_timeline` 接收已获准的本群原话、提问时间、去掉账号称呼的正文、所选回复窗口和当前规划配置。与实际群聊共用权限复核、近期消息、目录、粗查、首选容量和最终规划输入组装。内部返回主回复原话顺序、进入规划的原话标识集合及计数，管理台仅输出位置和[指定摘要](studio.md)。不调用模型，不读取后续发言，不保存追踪。试算不推断是否应答或编造实际请求。权限失效时拒绝。超出容量、未登记模型和粗查受限时不将模拟数值解释为有效调用。

## 2. 编排顺序（不可调换）

```text
gate ─▶ L0 grounding ─▶ L1 路由 ─▶ L2 召回 ─▶ L3 编译 ─▶ L4 一次纯净回复 ─▶ 清洗 ─▶ Trace
```

顺序的理由：先判「该不该说」再花任何模型调用；先定作用域再检索（越权行不得进排序）；
先编译再发（L4 只看见 ContextPacket）；最后清洗（模型输出不可信）。

### 公开搜索前的输入核验

`pipeline/recording` 在规划请求发起时收集本轮实际可见文本，包含首轮和续规划；即使续规划失败，也不能遗漏已经发出的输入。该检查与是否留存详细追踪无关。`pipeline/turn` 合并这些文本和本轮其他私有材料后，再交给[公开搜索策略](../../src/wxbot_studio/search/public_policy.py)判断。

没有取得完整规划输入时不得声称材料完整，也不得仅根据早期上下文放行。拒绝或待确认的查询不调用搜索供应商；主回复模型不接收工具。验证见[规划输入回归](../../tests/pipeline/test_planner_privacy.py)和[续规划回归](../../tests/pipeline/test_classification_turn.py)。

### 公开搜索的模型兜底

日常 `run_turn` 可向 `for_policy_group` 显式传入 `allow_model_network=True`，连接既有模型联网客户端；这个运行时许可不代替账号群策略、外发材料检查或模型链启用。独立工厂/客户端默认没有该许可时，仍须显式注入测试transport，否则返回未接通，不静默联网。

只使用已登记服务的地址、模型与明确联网协议，复用模型服务的地址校验，不能由规划器指定目标URL。每次请求和结果返回前重验策略、模型链、服务启用/地址/凭据绑定与账号群权限。结果没有有效来源时不得作为搜索成功；主回复只接收整理后的证据，不执行此调用。

地址校验、等待与请求受当前剩余预算限制，模型链总时限与整个搜索剩余预算取较小者。超时、取消或配置变化后不再开始备用请求，迟到解析不能触发HTTP。尝试保留是否已发送、状态、耗时和供应商实际报告的数值用量；未知用量不补零，失败与取消也防止重复请求。验证入口为[日常工厂的回环集成测试](../../tests/integration/test_public_policy_bridge.py)，不能以独立客户端替身通过代替真实工厂接线。

模型服务目录的 `resolve_destination` 返回核验后的IP集合，原 `verify_destination` 接口保持兼容。网络请求固定连接首个已核验IP，保留原域名/端口的Host、TLS SNI和默认证书验证，不跟重定向、不跨IP自动重试，也不再让HTTP客户端重复DNS。操作系统DNS不能强制终止：本模块最多保留两个无排队的守护校验任务，超时/取消仅丢弃结果，真实校验结束才归还容量。它们仅持登记地址和解析结果，不持查询词或密钥、不发送HTTP；容量满返回 `resolver_busy`，不能标成已发送。

## 3. 失败语义

| 情况 | status | reason_code | 备注 |
|---|---|---|---|
| 准入不通过 | `skipped` | `skip_*`（见 gate） | **不得调用任何模型**（有测试断言 call 次数为 0） |
| 群/账号解析不出或被拒 | `skipped` | `group_not_found` / `account_not_found` / ScopeDenied 的 code | 拒绝不是故障 |
| L1 输出坏 JSON / 路由抛 LLMError | `replied` | `router_parse_failed` 等降级码 | 用 `fallback_plan()` 继续，整轮不中断 |
| L2 某通道异常 | `replied` | 正常 | `notes["channel_error"]` 记账，其余通道结果照用 |
| L4 抛 `ContextWindowExceeded` | `error` | `context_window_exceeded` | **绝不裁剪后重试**（ADR-002 §9） |
| 回复命中协议泄漏 | `error` | `reply_protocol_leak` | 宁可不说，也不把内部协议发给用户 |
| 其它 LLMError | `error` | 该错误的 code | 异常不抛给调用方 |

`error` 与 `skipped` 的区别：`skipped` = 本来就不该我们说话；`error` = 该说话但没说成。

## 4. 禁止事项

1. **L4 请求不得带 tools / tool_choice / function_call**（ADR-002）。测试逐字断言请求体里没有这些键。
2. **不得发送**：本仓库没有任何发送实现；`shadow_mode`/`send_enabled` 只影响记录，不改变「不发」的事实。`TurnResult` 只暴露 `would_send_segments`。
3. **不得按 token 预算裁剪**：上下文由 L3 决定，超窗由 L4 报错。
4. **Trace 不得包含密钥与上下文正文全文**：只记长度、条数、identity（缺口 G4 的预防）。
5. 编排层**不得直接写业务表**：唯一写入口是 `ontology.repository`，消息入库是 `access.ingest`，Trace 落库是 `pipeline.trace.persist`。

## 5. Trace 内容

| 字段 | 内容 | 脱敏 |
|---|---|---|
| `plan_summary` | intent / target_types / need_web / reason_code（**不含** standalone_query 原文） | — |
| `recall_summary` | 各通道条数、去重后条数、scope 拒绝数、timings | — |
| `packet_summary` | 各分区字数、条目数、图片数、编译决策计数（**不含正文**） | — |
| `usage` | prompt/completion/total（缺失留 null，不补 0） | 密钥类键整条丢弃 |
| `attempts` | 每次 provider 尝试与原因码 | — |
| `config_snapshot` | `Config.snapshot()`（配置可回放） | 同上 |

超 64KB 时**按节降级**（`attempts → notes → recall/reply/plan → config_snapshot`，每节替换为 `{dropped, chars}`），
顶层置 `truncated: true`，保证落库的 JSON 永远合法——切字符串会让运维页第一条就崩。

## 6. 权威指针

| 主题 | 去处 |
|---|---|
| 共享类型（SearchPlan / RecallCandidate / ContextPacket / llm 类型） | `docs/contracts/runtime-dto.md` |
| 仓库结构与列名 | `docs/contracts/database-schema.md` §2.7（turn_traces） |
| 模型调用与 failover | `docs/contracts/llm-provider.md` |
| 作用域判定 | `docs/contracts/scope-policy.md` |
| 实现 | `src/wxbot_studio/pipeline/*.py`；测试 `tests/pipeline/` |
