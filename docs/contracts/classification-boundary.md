# 已发布语义分类的局部核对

当管家只需给一个已发布的语义分类补充或更正几条判断时，可单独读取归类边界与指定的旧判断。这个入口不改变[完整阅读](governance-reading.md)的规则。修改分类定义、普通分类变更、比较分类和建立分类联系仍须完整读取对应分类。

## 先核对边界

通过 `govern` 调用只读工具 `read_classification_boundary`。以下编号均为示例。

```json
{"class_id": 17, "ids": [41, 42]}
```

- `class_id` 必须是当前账号、当前群生效中的语义分类。名称、用途、纳入及排除条件须完整可见。
- `ids` 可省略，最多 8 个不同的当前群有效知识编号。省略时只读边界。任一编号越权、失效或类型不支持时，整次拒绝。
- 回执中的 `class_id`、`version` 标识当前分类。分类边界由 `name`、`definition`（用途文本）、`include_when` 和 `exclude_when` 组成。`total` 统计全部旧判断，包括纳入、排除和暂缓。
- `items` 只包含请求中已有判断的条目。每项含 `object_id`、知识的旧 `version`、`verdict`、`reason`、`field`、`title`、`quote`、`stale`。旧证据不能复核时，`stale` 为真，标题提示待复核，`quote` 为空。未做过判断的请求编号列在 `unseen_ids`。
- `snapshot` 校验整个分类版本和内容，包括未返回的判断。`reading_receipt` 由服务端确认该任务的完整交付，模型不用回传。响应超长时应减少 `ids` 拆分读取，不可把截断结果当成授权。

## 再准备工作稿

先用 `inspect`、`inspect_many` 或 `read_material` 完整阅读本次变更的每条知识。旧判断中的引文、检索候选及分类边界都不计入知识已读。然后调用 `propose_semantic_classification`。

```json
{
  "target_class_id": 17,
  "observed_version": 3,
  "decisions": [
    {"object_id": 41, "verdict": "include", "reason": "有清晰的通行路线", "quote": "北侧为河岸通行路线。"}
  ],
  "rationale": "复核新增路线资料"
}
```

- `observed_version` 取分类回执的 `version`。仅核对边界时必须省略 `definition`，不可传入完整或局部定义、匹配条件、删除指令。
- 每份工作稿可改 1 至 24 条。新增判断不要求预先列在 `ids` 中。覆盖已有判断则必须已完整收到该判断。相同分类快照下多次交付的条目可以累计。
- 服务端从当前正式版本合成工作稿，仅替换已核对的判断或在末尾追加新判断，同步更新纳入项的版本引用。其它判断、例句、别称、检索词、分类联系和边界原样保留。达到 500 条后可更正已有判断，追加会被拒绝，不自动移除任何条目。
- 仍执行[语义分类与关系约束](../adr/ADR-038-semantic-membership-and-links.md)。工作稿经人工核对并明确送审、批准后才生效。

## 权限与恢复

读取、交付和准备工作稿时核对账号、群授权及分类快照。被裁剪、篡改或未成功交付的回执不产生权限。边界单独记录，不会写入分类或知识的完整阅读台账。任务恢复时以当前权限重新执行保留的边界操作，核验结果并使用新任务的回执。若对应操作未重新送达，请重新读取。分类版本或内容发生变化须重新核对，旧快照的条目权限不与新快照合并。

合成回归见 [test_classification_boundary.py](../../tests/curator/test_classification_boundary.py)。
