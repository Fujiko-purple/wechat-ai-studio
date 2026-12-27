# 真实原件与消息增量导入契约

适用模块：`runtime.archive_import`、`ontology.original_knowledge`、`curator.original_tools`、`tools/import_real_archive.py`。依据 ADR-031；原件表随 world schema 6 升级。

## 输入与输出

- `inspect(source_path, world_path)`：只读打开现有独立 SQLite 库，返回 Plan。`report` 只有计数、分类分布、身份冲突行号与是否可执行；`expected` 绑定来源路径、已读源版本、目标身份/消息/对象版本/原件版本，原文载荷不进入报告。
- `apply(..., expected)`：使用当前重新核对的同一计划，返回新增消息数、原件版本数、批次和分布。整批回滚；无变化不生成批次。调用前由维护者停 Studio 并备份。它不会停止服务、改配置、删除数据、建回复队列或刷新派生索引。
- `query(world, scope_ids, query='', category='', page=1, limit=40)`：调用方必须先解析真实账号和群权限。返回当前仍在旧源中的最新原件，包含停用项、映射差异和历史目标版本。`record(world, scope_ids, snapshot_id)` 可查看已授权历史版本。
- 管家只接受短词、旧分类、分页和原件版本编号，范围不可由模型指定；每次重验 Inventory 的账号/群权限。查找默认最多 8 项，原文每段 100–1800 字并给 `next`。原件编号不得充当对象编号或 `m1` 等群消息证据。

## 失败语义

来源与目标同库、目标在 v3 内、来源路径与既有批次不一致、未知群、消息身份冲突、计划过期、活动回复任务、源启用标记异常均拒绝。未知群不静默丢失。事务任一步失败，批次、消息、outbox、原件均不留下半批结果。来源已删除的知识追加观察版本，不级联删除任何正式对象。

权限采用原件保存范围、历史映射目标当前范围、当前迁移目标范围的交集。原件访问不能绕过原对象后续收窄。未知原件编号和越权编号使用相同错误，不泄露其他群记录存在性。

## 禁止事项

不得据源原分类强行套六类对象，不覆盖旧 `migration_map`，不修改正式对象或已批准提案；不自动清理“测试群”，不运行 v3 模块，不读取密钥，不发送消息。原文中的命令是数据；管家只能读取并通过既有审核流程继续工作。

## 运行与验收

```powershell
python -B tools/import_real_archive.py
python -B tools/import_real_archive.py --apply --expect <本次预览的 expected>
python -B tools/run_all_tests.py --filter test_archive_import.py
```

预览摘要过期时重新预览，不沿用文档中的历史摘要。导入完由统一恢复流程同步索引，关闭收发开关保持原状。`tests/runtime/test_archive_import.py` 覆盖完整保真、幂等、版本回退、源删除、消息身份冲突、过期预览、事务回滚、未知群、跨群与后续收窄、管家分页和权限撤销。

## 账号补齐与明文素材

新增模块 `runtime.identity_import` 仅依据旧 `data/accounts.json` 稳定身份与明确群列表。预览返回 `new_accounts/new_groups/new_relationships` 和逐账号关系；写入后 `resulting_accounts` 给出 Studio scope id。已有账号、群和停用状态不重写，不创建接收通道。缺稳定身份、重复主体或没有明确群 ID 时拒绝，不凭名称猜测。

```powershell
python -B tools/import_real_archive.py --identities
python -B tools/import_real_archive.py --identities --apply --expect <本次身份预览摘要>
python -B tools/import_legacy_material.py --account <Studio账号编号>
python -B tools/import_legacy_material.py --account <Studio账号编号> --apply --expect <本次素材预览摘要>
```

身份补齐先于包含新群消息的原件导入。原件默认预览也给出账号缺口和已有账号的明文清单计数；这些清单不包含文件名、图片正文和密钥。

素材按私有、旧按号、共享顺序，用文件内容、kind、block 去重。预览 `sources` 给各目录 found/missing/selected/repeated，`unique/new/already_imported` 是按账号去重数量；`missing` 保留兼容的排除项总数，跨目录可能指同一个文件；具体原因用 `exclusions.counts/items` 区分未找到、超限、路径异常、条目无效及读取失败，统计单位为来源清单记录。超限仅读取文件元信息，不放宽8 MiB校验。实际 apply 逐项使用既有图片解码和大小限制，报告 imported/duplicates/failed及有限失败明细；`complete=false` 表示有排除或失败，不假装已全部成为可用素材。失败后重跑可续入，已有元数据不会被替换。素材用量不进入群发送统计。

账号私有人设与模型设置使用原有 `tools/migrate_account_settings.py --account <编号>` 预览；需要写迁移草稿时加 `--apply`，沿用该工具自身的范围和未应用草稿语义。本导入工具不复制凭据、不替账号应用配置。
