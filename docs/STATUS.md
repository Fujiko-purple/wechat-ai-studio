# 当前开发状态

本仓库是唯一主力源码仓库。先读[开发规范](../AGENTS.md)、[工程地图](INDEX.md)和[后续路线](ROADMAP.md)。旧项目作为只读备份，不参与日常双向维护；生产运行资料与公开源码分开。

## 当前阶段

`feat/semantic-governance` 接续[知识库工作区](https://github.com/Fujiko-purple/wechat-ai-studio/pull/10)。管家可自主寻找关系、核对边界、建立语义分类和提出分类联系。知识库增加按判断筛选、圈选交接、证据及影响预览。模型只能生成工作稿，生效仍需人工送审和批准。[使用方法](contracts/semantic-governance.md) · [合成回归与限制](reports/semantic-governance.md)

已支持同轮独立只读查询、长条目部分交付后继续阅读、按实际工作稿核对交付目标。固定通道的模型列表只在主动读取时更新，预览与执行会复核具体请求档位。网关可用性与模型真实推理强度需另行判断。

## 知识库工作区

治理任务输入框可按提供商搜索模型、选择单次推理档位或沿用账号分阶段链。模型设置支持多模型资料、手动添加档位和获取清单。管家对话与轨迹的工具行可原位展开，按需展示模型明确返回的临时说明。见[模型设置](design/assistant-settings-usability.md)、[授权边界](adr/ADR-037-governance-model-selection.md)和[离线配置](runbooks/private-runtime.md)。

`feat/knowledge-workspace` 接续[管家多轮稳定性](https://github.com/Fujiko-purple/wechat-ai-studio/pull/9)。管理台左侧保留八个日常入口。知识库整合浏览、管家整理、待审核和管理工具。正式分类与视图允许交叉，条目详情另外显示直接关联与本群原话。管家可核对两类的交集和差异。见[使用方法](design/compact-console.md)和[验证记录](reports/knowledge-workspace.md)。

## 管家多轮稳定性

`feat/curator-reliability` 基于[管家执行流](https://github.com/Fujiko-purple/wechat-ai-studio/pull/8)。本机通道的调查规划支持函数调用、配对回执和有限纠偏。预览区分单次模型能力与多轮累计用量。任务详情可定位异常与调整。见[回归范围及限制](reports/curator-reliability.md)。

## 前一阶段

开发分支 `feat/govern-task-flow` 基于[管理台改版](https://github.com/Fujiko-purple/wechat-ai-studio/pull/7)。知识管家采用全宽执行流、按需展开的工具回执和紧凑的跟进输入框。可查看上轮结论、分类样本与待核对分歧，保留人工确认。模型协议补充批量查询、错误定位与简短结论提示。最终复查 260 份文件，2,946 项通过。见[执行流验收](reports/govern-task-flow.md)。

## 上一阶段

本轮管理台收尾验证覆盖 259 份测试文件，2,936 项通过。独立六场景两种视口共 1,234 个检查点通过。合成数据与人工核对边界见[验证报告](reports/agent-console.md#验证结果)。

开发分支 `feat/agent-console` 基于[治理与地图联动](https://github.com/Fujiko-purple/wechat-ai-studio/pull/6)。[知识管家](design/governance-reading-timeline.md)支持按任务切换对话、执行轨迹和成果，展开上轮摘要并继续核对。[账号设置](design/assistant-settings-usability.md)支持按段编辑和按阶段调整备用顺序。[审核与来源](design/review-lineage-usability.md)支持筛选批选、长文对比和按名追溯通用记录。[排查调用](design/operations-usability.md)可以定位失败和备用恢复，并查看对应上下文。详见[管理台实操回归](reports/agent-console.md)。账号设置仍须使用普通管理台。

开发分支 `feat/governance-trace-map` 基于[管理台调整](https://github.com/Fujiko-purple/wechat-ai-studio/pull/5)。知识管家支持按公开目标、工具名和步骤定位执行记录，试分后可直接核对部分保留或暂未归类的条目。地图按全范围计算交叉归属和原话覆盖，连线保留原有方向，聚焦时优先列出筛选内邻居。详见[交互说明](design/governance-reading-timeline.md)与[验证记录](reports/governance-trace-map.md)。审批、群聊回复及投递路径保持原有边界。

当前入口是[离线治理](runbooks/private-runtime.md)。已有存档可直接选账号、看群和成员、进入本群治理，不需要单独维护示例库。该模式只处理外部副本，启动不拉取新消息、不发送也不恢复自动任务。显式确认的模型任务及人工审批仍可用。

开发分支 `feat/compact-console` 基于[只读同步分支](https://github.com/Fujiko-purple/wechat-ai-studio/pull/4)。[管理台](design/compact-console.md)按操作分组，消息、成员、管家、知识视图、记录、重组与原件之间传递账号群范围。先显示原序消息再补成员统计。支持[离线查看表情和核对旧消息预览](runbooks/private-runtime.md#查看已导入的表情)。[回归记录](reports/compact-console.md)包含加载、返回、断网与撤权场景，最终在临时库启用浏览器用例后，255 份测试文件共 2,913 项通过，0 失败。

分支 `feat/archive-discovery` 基于[离线治理分支](https://github.com/Fujiko-purple/wechat-ai-studio/pull/3)，新增[只读同步](runbooks/private-runtime.md#同步群聊)。外部实例可选本机 Alpha 读取服务或已登记的旧明文存档，按账号和群发现、去重、分批导入，离开页面停止定时检查。微信进程与最近登录只能提供线索。未验证真实 Alpha 服务、在线身份或客户端全量读取。当时全量回归使用 248 份测试文件，2,886 项通过，0 失败。另启用无网络浏览器测试，核对桌面与 375 像素宽的同步、停止和续传。

功能分支 `feat/offline-governance` 在[性能改动](https://github.com/Fujiko-purple/wechat-ai-studio/pull/2)上继续，后者基于[公开开发迁移](https://github.com/Fujiko-purple/wechat-ai-studio/pull/1)。这些分支按依赖顺序审查，不能假设主分支已经包含它们。接手先检查当前分支与远端。离线版本全量回归分六路运行 244 份测试文件，共 2,851 项通过，0 失败。另在临时合成资料上验证桌面和窄屏浏览与跳转流程。

公开仓库的[迁移 PR](https://github.com/Fujiko-purple/wechat-ai-studio/pull/1) 对应 `bc91d0d`。后续性能分支基于此提交，继续开发前先确认当前分支包含所需改动。已完成[治理重组试查测量与优化](reports/reorg-trial-cost.md)。9 万条合成短消息下，首次保存的写锁时间从约 1.45 秒降至 0.40 秒。实际资料仍需独立副本复核。

在公开基线 `a587f44` 上迁入已审查的治理长文阅读、累计核对、来源分页与执行过程界面。按文件引入增量，没有导入其他仓库历史；保留公开版启动脚本、示例人设、脱敏夹具、许可证、CI与贡献规范。迁移审查与最终验证见[迁移报告](reports/public-development-migration.md)。

迁移阶段全量回归 2,831 项通过。优化后的本地回归覆盖 242 个文件，2,836 项通过，另有 166 项浏览器检查通过。两轮分别记录。新目录用于离线开发和合成演练。使用自己的数据前，先按[独立数据副本说明](runbooks/private-runtime.md)核对配置和版本。生产实例保持独立。

## 已有能力与边界

| 范围 | 已有能力 | 仍需验证或补齐 |
|---|---|---|
| 检索与主回复 | 原序连续群聊、分层召回与上下文编排、动态正式分类辅助检索；主回复无工具 | 真实长文和跨资料问答质量、大库成本与长期增长 |
| 知识治理 | 持久任务、多轮工具、正式分类/模板/record/受支持重组工作稿、逐项人工审核和接续 | 普通record拆分、完整历史版本阅读；不能自动批准或重写成员身份 |
| 阅读与来源 | 长文/结构化字段分段、实际模型交付后累计覆盖、固定授权来源续页、版本/范围失效、中断恢复 | 真实资料治理质量和规模评测；“读完”不等于判断正确 |
| 治理程序 | 七个注册分析程序、受限输入句柄、用量和执行回执 | 任意临时脚本的可信隔离未实现，保持拒绝 |
| 模型、提示词与搜索 | 分阶段模型/备用链、参数、提示词设置、授权搜索供应商与模型兜底 | 搜索用量统一汇总、各服务的真实配置验证 |
| 日常群功能 | 备忘、每日动态、记忆工作稿、图片表情、塔罗及管理入口 | 真实渠道的明文媒体与运输适配、独立媒体界面候选复核 |
| 运行与管理 | 回复上下文、调用追踪、实时日志、用量、禁发接入/模拟回执与异常恢复 | 真实独立采集、长期禁发、生产发送及切回验收 |
| 治理界面 | 工具回执、模型公开目标、异常定位、阅读与来源统计、分歧清单、任务与地图双向跳转 | 评估不同规模下的操作成本及有歧义条目的人工核对体验 |

## 新对话从哪里开始

1. 核对当前分支、远端和工作树，再读本页与迁移报告中的实际验证结果。
2. 长读和来源功能已经迁入，不从旧的“短观察不能读长文”清单重新开发。
3. 按[路线](ROADMAP.md)继续独立来源的禁发验证、可信登录及历史缺口分析。普通记录拆分、历史版本完整阅读、搜索用量汇总和相应界面可独立推进。历史阅读复用准确版本与覆盖核对。
4. 每阶段更新本页与相关契约，执行验证、隐私检查，提交功能分支并通过PR审查。

代码状态、演练状态和生产状态分开报告。不能把合成测试数、模型自检或读取覆盖率称为真实治理准确率，也不以阶段完成宣称整个项目已可替换线上程序。
