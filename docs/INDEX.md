# 工程地图

日常使用先看[管理台入口](design/compact-console.md)、[分类与视图](contracts/manual-governance.md)和[知识库工作区验证](reports/knowledge-workspace.md)。

从[自己的群存档](../README.md)进入，已有资料可直接使用[离线治理](runbooks/private-runtime.md)。开发接续先读[当前状态](STATUS.md)、[后续路线](ROADMAP.md)与[公开开发迁移报告](reports/public-development-migration.md)。本仓库是唯一主力源码仓库。早期设计中的端口、运行规模与计划不代表当前部署。

- [架构总览](architecture/01-overview.md) · [知识对象](architecture/02-ontology-model.md) · [检索与上下文](architecture/03-retrieval-and-compiler.md)
- [治理 Agent](architecture/04-curator-agent.md) · [人工治理](contracts/manual-governance.md) · [治理契约](contracts/governance.md)
- [逐条语义归类和关系发现](contracts/semantic-governance.md) · [设计约束](adr/ADR-038-semantic-membership-and-links.md) · [验证记录](reports/semantic-governance.md)
- [大分类局部修订](contracts/classification-boundary.md) · [关系变更](contracts/relation-changes.md) · [手动编辑接口](contracts/relation-editor.md)
- [同轮只读查询](contracts/governance-read-groups.md) · [固定网关能力与档位](contracts/govern-gateway-capabilities.md)
- [管家选模型与临时说明](adr/ADR-037-governance-model-selection.md) · [配置模型和档位](design/assistant-settings-usability.md)
- [完整阅读与来源分页](contracts/governance-reading.md) · [执行过程界面](design/governance-reading-timeline.md)
- [管家多轮调用决策](adr/ADR-036-governance-tool-protocol.md) · [纠错与模型用量回归](reports/curator-reliability.md)
- [重组试查规模与写锁实测](reports/reorg-trial-cost.md)
- [接入事件](contracts/access-event.md) · [数据库](contracts/database-schema.md) · [管理台](contracts/studio.md)
- [发现账号和群、同步存档](runbooks/private-runtime.md#同步群聊) · [只读来源边界](adr/ADR-034-archive-sync.md)
- [管理台交互与回归指南](design/compact-console.md) · [离线图库与旧表情预览](runbooks/private-runtime.md#查看已导入的表情) · [预览索引边界](adr/ADR-035-display-only-sticker-previews.md)
- [知识管家执行过程](design/governance-reading-timeline.md) · [地图筛选与来源契约](contracts/manual-governance.md#知识地图更新和样本复查) · [治理与地图回归](reports/governance-trace-map.md)
- [人设与模型调用链](design/assistant-settings-usability.md) · [待审核与来源](design/review-lineage-usability.md) · [从失败调用查到上下文](design/operations-usability.md) · [管理台实操回归](reports/agent-console.md)
- [管家执行流与连续跟进验收](reports/govern-task-flow.md) · [工具、阅读与结果显示](design/governance-reading-timeline.md)
- [评估工具](../tools/eval/README.md) · [安全边界](../SECURITY.md) · [开发验证](../CONTRIBUTING.md)
- [用同一份代码评估仓库外的数据副本](runbooks/private-runtime.md)

## 发布范围

包含知识工作台、分层存储、检索、审核、模拟群聊、工具与离线评估。长文完整交付、累计恢复和来源续页已迁入。重组试查有三档合成规模对照，真实库成本和实际治理质量仍需另行验证。仅提供禁发接入流程，没有上线环境、个人资料、内部交接记录、生产回放报告或完整运行数据。
