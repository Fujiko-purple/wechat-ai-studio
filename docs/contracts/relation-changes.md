# 有依据的知识关系变更

本契约落实 [ADR-038](../adr/ADR-038-semantic-membership-and-links.md)，与[提案和审批](governance.md)共用正式库。只处理 `links` 中有方向的直接关系。共同归类、名称相近、章节归属和作者信息都不能自动推导为一条新关系。

## 调用

调用方在服务端解析当前 `ScopeSet`。治理任务还须先确认两端当前知识已实际完整交付给本次模型，消息依据也须属于本次授权。模型不得指定账号、群、确认凭据、任务来源或审批动作。

1. `relation_changes.preview(conn, scope, request)` 在当前事务或只读快照内复核。返回 `fingerprint`、`mode`、`source`、`target`、`before`、`after`、`quotes`、`evidence_count` 和 `rationale`。端点有编号、类型、名称和版本。新增的原状态为空，撤下的新状态为空。
2. 人工核对后调用 `relation_changes.submit(conn, scope, request, fingerprint=..., run_id=...)`。服务端在写事务中重新预览并比对指纹。可选 `run_id` 必须来自本群手动治理任务。只写待审提案及脱敏消息引文，返回 `proposal_id` 和 `created`。不能直接创建、修改或删除链接。
3. 待审核页用 `relation_changes.review(conn, scope, proposal)` 只读核对 `proposals.get` 返回的申请。只在当前账号群仍有权限、申请待审且版本和依据仍一致时返回预览。
4. 管理员经 `approval.approve` 或 `approval.reject` 作出决定。审批成功后 `detail.link_id` 指向本次关系，`detail.endpoints` 包含两端新版本和审计编号。拒绝只改变提案状态。不能通过模型工具自动批准。

输入示例中的编号与文字均为虚构。

```json
{
  "mode": "add",
  "src_object_id": 11,
  "dst_object_id": 18,
  "src_version": 2,
  "dst_version": 4,
  "relation": "appears_in",
  "predicate": "初见于",
  "note": "作品开头首次描写这一约定",
  "rationale": "词条和作品内容都明确写到了同一约定",
  "quotes": [
    {"object_id": 11, "field": "meaning", "quote": "读书会集合信号"},
    {"object_id": 18, "field": "overview", "quote": "记录蓝灯的约定"}
  ]
}
```

## 输入与证据

- `add` 给出起点、终点和双方版本。基础关系只接受 `appears_in`、`related_to`、`origin_of`、`belongs_to`、`mentions`。可选 `predicate` 为 1 至 24 个汉字，`note` 最多 400 字。语义名称描述用途，不新增基础类型。两项都可以留空。理由 `rationale` 必填，最多 1000 字。
- `edit` 还要传入既有 `link_id`，完整给出期望的新关系与说明。修订保留原编号、方向、置信度和创建时间。不能借此改变两个端点。
- `remove` 也需要既有 `link_id` 和双方版本，省略 `relation`、`predicate` 和 `note`。批准时只撤下这条显式关系。
- 证据至少选择一种。`quotes` 必须从两端各引一段不超过 160 字的连续原文，逐项复核 `object_id`、`field` 和 `quote`。`evidence_msg_uids` 可引用最多 8 条不重复的本群有效非机器人原话。批准时重查消息全文与身份，不能以截短后的显示文字代替复核。
- 不支持成员、对话事件、归档对象、跨群对象和自关联。联系方式、地址与凭据不能进入新填写的说明和引文。既有消息依据只在提案证据表中保留脱敏节选。

| 对象 | 可引用字段 |
| --- | --- |
| 实体 | `canonical_name`、`summary`、`detail` |
| 群梗 | `term`、`meaning`、`usage_context`、`origin_summary` |
| 作品 | `title`、`overview`、`worldview_summary` |
| 章节 | `title`、`content`、`chapter_summary` |
| 记录 | `title`、`summary` |

## 批准前的影响提醒

预览和待审核详情会在同一个只读快照里返回 `impact`。它反映当前库里的情况。已有申请形成后，其他人仍可能发起新提案，审批前应刷新详情并决定哪一份先处理。

| 字段 | 含义 |
| --- | --- |
| `relation_count`、`relations` | 同账号群中与本项共用端点、双方当前版本仍匹配的其他待审关系。仅给出提案编号、操作和共用端点编号，不带另一端正文、理由和引文。审核页排除当前申请自身。 |
| `classification_count`、`decision_count`、`classifications` | 受影响的正式分类数和逐条判断数。按生效分类当前版本复核双方对象的证据。每个分类给出编号、名称和版本，列出涉及的对象编号及原有纳入、排除、待核对判断。已过期或停用项不重复计算。 |

两份列表各显示最多 20 项，数量按全部有效项计算。提醒不写入提案差异或确认指纹，新增提醒不会使既有确认失效。审批仍须重新核对所有权威版本，任何一端已变化都不能继续沿用旧提案。

## 兼容和冲突

新建和修订沿用 `add_link`，撤下沿用 `remove_link`。新提案通过专用幂等键、受保护的载荷字段和 `diff.relation_change` 识别。审批前依据当前权威数据重建整个提案，复核账号群身份、双方版本、原关系、任务范围、引文、证据顺序和实际变更。仅本机管理员可审核，显式管理范围须同时包含当前账号和群。已有普通提案仍走原审批路径。

`parse_note(text)` 仅解析程序生成的规范语义标记。旧说明仍作为普通 `note`，`predicate` 为空。无需变更数据库结构。

同方向、同基础类型的重复边或待审变更会被拒绝。批准时在同一事务内更新显式关系，双方分别写版本、审计和索引事件。任一写入出错全部回滚。任一端的版本变化都会使其他引用旧版本的提案失效。应重新核对两端再提交，不能自动沿用旧结论。预览和提交异常使用 `RelationError.code`、`status`，批准结果沿用 `ApprovalResult`。

专项验证见 [test_relation_changes.py](../../tests/ontology/test_relation_changes.py)。
