# 滚动备忘接口

## 适用模块

`ontology/conversation_memo.py` 读取与应用正式版本，`runtime/memo.py` 准备原序材料和调用模型，`curator/memo.py` 提供固定规则，管理端为 `/rooms/memo`。权威边界见 [ADR-023](../adr/ADR-023-rolling-memo.md)。

## 输入与输出

全部 POST 使用 `/api/memo/`，沿用管理台鉴权、Origin 与 CSRF。`open` 返回可用群。其余操作都需 account、room，并重新核对账号群授权。

- `status` 返回已应用文本、版本、覆盖时间、启用状态、最近20个历史版本、当前待整理条数及10个草稿。草稿应用回执与正式版本在同一世界库事务保存，列表据此显示已应用版本。没有应用回执的旧草稿若基准已变化，显示需要重新核对。
- `prepare` 另传 size、start_ms，只读取得窗口外下一段，生成本机草稿。首次可指定起始日期，之后沿用已应用起点。保留近期N条，来源与指纹在同一读取事务准备。`draft` 按 id 重新打开本群草稿。
- `generate` 另传 id、mode、confirm=true。mode 为 account 或 local，分别走已应用的 memo 独立模型链或显式本机 DeepSeek 通道。模型设置、旧备忘、原话和提示词在每个供应商请求前复核。结果留在草稿，记录实际用量。
- `apply` 另传 id、text、confirm=true。使用该草稿的原话范围重新核对后，在世界库事务应用新版本。同一草稿与相同正文重复提交返回当前正式版本，避免中断后的重试覆盖后来手改。草稿已应用后修改正文应通过当前备忘编辑入口。应用过程不需要向工作库再写辅助标记。`edit` 另传 basis、text、enabled、confirm=true，支持纯人工编辑与停用。
- `restore` 另传 basis、revision、confirm=true，重新核对历史范围并保存为新版本。历史版本最多保留20项。`rebuild` 另传 size、start_ms、confirm=true，从原范围开头准备重新核对草稿，适用于原话更正和补入更早消息。
- `options` 另传 trigger、batch，保存窗口外积累提示水位和本次条数。批量为1至200条。`automatic` 另传 enabled、mode、confirm=true。显式开启后服务每45秒检查，达到水位时创建一份自动草稿。已有当前版本草稿时等待管理员处理，避免覆盖手工编辑。确定性ID和同事务查重防多个服务重复生成，失败或中断的批次需人工重试。

`read_for_turn(world,account,room,before_ms=...,recent=...)` 返回 text、revision、from_ms、through_ms、covered、updated_ms、source，或 None。仅管理员应用且已启用的版本可返回。更新时间需早于当前轮，覆盖末端需早于近期窗口。来源指纹失效抛 Conflict，由主回复编排记录缺口。

## 失败语义

并发应用、原话变更、账号群授权变化、模型链或提示词改变，都拒绝沿用旧草稿。模型失败或截断不推进覆盖位置。重复生成运行中的草稿返回409。输入水位及字段无效返回400。原话变化后可以从页面重新核对，已有正式记录留在版本历史中。失败与成功都记模型用量，草稿可重开。

## 禁止事项

AI输出仅写私有工作库。操作不能删除近期消息、改写原消息、打乱发言顺序、向群发送、自动批准知识或替换既有世界库。备忘作为背景，仍按原话、更正和当前语境解释。自动状态以本群显式启用项为准。后台只生成草稿，知识治理仍独立触发。

## 权威指针

[连续群聊](../adr/ADR-015-continuous-group-timeline.md)、[群级控制](access-event.md)、本阶段报告。
