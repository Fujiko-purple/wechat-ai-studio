# contracts · 模型提供方契约

> 状态：**已落地**（能力声明、failover、预算口径已定；账号选择与展示见[回复诊断和账号设置](studio-console.md)）
> 权威：provider 能力声明、failover 规则、用量记账。
> 来源：架构母文档 §11

## 账号选择扩展

- 适用模块为 `llm`、`pipeline`、`curator` 和 `admin`。账号设置为每项实际工作分别保存选择。空列表表示沿用该阶段默认行为，服务登记本身不产生授权。
- 输入为原有服务名列表，或逐项指定 `provider, model, timeout, window, output, effort` 的有序列表。声明的窗口和输出是配置值，清单不能证明模型的实际能力。明示重复项保留顺序和不同身份。返回每次尝试的实际模型与结果。
- `links` 只为主回复以外的阶段声明跟随模式。`primary` 只取主回复首选，`follow` 取完整顺序，`append` 保留本阶段顺序并在末尾追加主回复。省略时各自独立。禁止循环引用、空的主链、无首选直接追加。主链变化后，预览要列出实际顺序发生变化的依赖阶段。
- 没有发起请求、响应无效和服务失败要分开记录。不能跨阶段临时征用其他服务。修改地址需另建服务，不能将旧凭据移给新地址。组件不得把凭据、完整清单或服务响应原文写入普通诊断。
- 权威见 [ADR-021](../adr/ADR-021-model-routing.md)、`llm/routing.py` 和 `llm/catalog.py`。主回复不挂工具，试验与正式配置保持隔离。

### 逐位置的流式与时限覆盖

六字段行可另传 `use_streaming`（布尔值）和 `connect_timeout_s`、`first_response_timeout_s`、`stall_timeout_s`（有限正秒数，最多 1800）。缺省或空值继承服务设置，不把默认值写回旧行；显式 `false` 表示关闭。`timeout` 仍是该候选单次调用的总时限，分项不能延长总限。每次备用尝试独立解析，不能按服务名合并多行。

治理任务的预览绑定包含各位置的有效流式与时限参数。启动、恢复或切备用时发现绑定已变，需要重新预览；旧绑定缺这些信息时不得猜测沿用。验证见[阶段参数](../../tests/llm/test_stage_params.py)和[治理路由](../../tests/curator/test_model_routes.py)。

### 人工能力探测

`/api/services/capabilities` 只读已登记服务声明及当前账号的匹配观测，无记录不建库、不出网。`/api/services/probe` 仅在操作者确认后对所选行发起固定的流式、流式用量或工具协议探测。请求只提供账号、已登记名称、版本、确认、模型行和白名单项目，不接受前端地址、凭据、请求头或工具实现。工具协议测试不执行模型工具。

一次联合探测至多两次请求，网络期间不持有工作库事务。每次发送前与保存前核对账号、服务版本、目标和配置；中途变化即停止且不记入当前配置。声明、未测、实测支持、实测不支持和探测失败分别展示。结果保存在[账号隔离观测表](../../src/wxbot_studio/llm/capabilities.py)，不写正式知识，不把密钥、地址或响应原文返回页面。见[授权回归](../../tests/admin/test_capability_authorization.py)。

## 0. 前提假设（2026-12-10，owner 确认）

**本项目所有模型均为多模态。**

- 不设「非多模态模型」分支：不做视觉能力探测、启动校验或视觉降级。上述手动探测仅针对流式、用量和工具协议。
- 不做「图片转文字说明后塞进 prompt」，也不跳过图片。
- 母文档 §11.2 中「不支持时使用已授权的图片说明或跳过图片」在本项目**不适用**；
  §16.2 的 `unsupported_vision_fallback` 不会产生。
- 图片按第 3 节的张数上限处理。实际用量沿用服务返回值。

## 1. 适用模块

`llm`（providers / capabilities / failover / breaker / usage）、`context.compiler`（预算）、`pipeline.turn`（调用编排）。

## 2. ModelCapabilities 必填字段

| 字段 | 说明 | 缺失时 |
|---|---|---|
| `provider` | 提供方标识 | 拒绝启动 |
| `model_id` | 模型标识 | 拒绝启动 |
| `max_output_tokens` | 最大输出（请求体必填） | 拒绝启动 |
| `supports_streaming` | 是否支持流式 | 按非流式处理 |
| `context_window` | 上下文窗口 | 用于规划输入与超窗切换判断，主回复不因此静默裁剪 |

**不得从模型名称猜测能力**（§11.1）。

母文档 §11.1 里的 `provider_overhead` / `safety_reserve` / `tokenizer_id` / `supports_vision` 在本项目**不再要求声明**：它们只服务于预算计算与识图分支，而这两者都已取消。

## 3. 上下文：不设预算（2026-12-10 决策）

主回复不设输入预算。可用上下文 = 目标模型自己声明的 `context_window`。

- 不设目标区间、不做分区配额、不做静默裁剪；
- 图片**不做 token 预算**，只控制张数：`context.max_images_per_turn`；
- 超窗（理论上不该发生）时由 provider 返回错误，pipeline 记 `reason_code` 并告知用户，**不静默截断**。

按 [ADR-009](../adr/ADR-009-planner-context.md)，L1 缺省用规划模型的 context_window 减去本次最大输出。原来的两个 token 限制只在显式配置时生效，均不控制 L4。估算超出可用窗口且无法继续缩减时记录降级，当前问题保持原文。

## 4. Failover

- 触发条件：TTFB 超时、持续 Stall、明确的 provider 服务错误。
- 每次尝试记录提供方、模型、是否实际请求、耗时、失败原因和可用用量。未实际发送的跳过项保留原因，不累计为调用或消费。
- HTTP 成功但正文为空、全空白或只有思考字段时，按无效回复继续下一候选。供应商已经报告的 token 仍计入该次失败尝试，单模型失败也保留这份用量。
- 阶段显式思考设置覆盖兼容输入中的嵌套 extra，避免同时发送旧 thinking 与新的 reasoning_effort。各候选仍分别使用自己的设置。
- **切换后必须重新编译**：按备用模型的能力重跑 Context Compiler，不得原样转发上下文（§10.5、§11.2）。
- 已超窗后跳过所有同等或更小的窗口，按配置继续查找更大窗口。熔断中的服务也跳过。找不到适用候选则保留失败原因。
- [账号配置](studio-console.md) 分别调整规划和主回复的已登记服务顺序。规划切换时按目标窗口重建语境，主回复切换时复用已授权材料重新编排。切换不重复检索或调用搜索工具。

## 5. 用量记账

按阶段记录：`router / reply / curator / summary / embedding / reranker / web_search`。
本地 Embedding 推理只记耗时，**不虚构 Token 计费**（§11.3）。

## 6. 失败语义

| 情况 | 行为 |
|---|---|
| 能力字段缺失 | 启动期拒绝启动，不进入运行期 |
| 主模型超时 | 记一次尝试 → 切备用 → 重新编译 → 记用量 |
| 全链失败 | 返回结构化错误码，由 pipeline 决定是否降级为纯人设回复 |

## 7. 禁止事项

1. 不得凭模型名称推断 `context_window` / `max_output_tokens` / `supports_streaming`。
2. 不得在 failover 时复用旧预算。
3. 不得把 API Key 写进 Trace / 日志 / 前端。

## 8. 权威指针

| 内容 | 位置 |
|---|---|
| 能力字段与 failover 规则 | 本文 |
| 预算公式与分区 | `docs/contracts/pipeline-contracts.md`、母文档 §10.5 |
| 用量表结构 | `docs/contracts/database-schema.md` §2.7（`usage_logs`） |
| 实现 | `src/wxbot_studio/llm/` |
