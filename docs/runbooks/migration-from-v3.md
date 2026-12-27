# runbook · 从 v3 迁到 wxbot-studio（影子期）

> 状态：**可用**（本文只写「怎么做、怎么验、怎么退」，不写设计）
> 权威：迁移原则见母文档 §17.2；影子运行见 §17.3；水位切换见 §17.4

## 0. 铁律（先看这条）

- **v3 只读**：任何命令都不许写 `../wechat-ai-bot-v3/`。迁移工具用 `mode=ro` + `PRAGMA query_only=1` 双保险。
- **不发群**：`shadow_mode: true`、`send_enabled: false`；本仓库没有发送实现。
- v3 是**活库**（实测一晚涨了几条），所以水位按 `(ts, uid)` 续读，不按「跑一次就冻结」。

## 1. 迁移前

```bash
cd wxbot-studio
python tools/doctor.py            # 应 0 FAIL；会打印 v3 行数，记下这个数字
cp data/world.db data/world.db.bak-$(date +%Y%m%d-%H%M%S)   # 有数据时才需要
```

## 2. 迁移（幂等，可重复跑）

```bash
# 先干跑看口径（不写库）
python tools/migrate_from_v3.py --dry-run

# 正式迁：消息 + 知识 + 账号/群/成员
python tools/migrate_from_v3.py --report-dir data
```

看 `data/migration-report-<时间戳>.json` 的这几项：

| 字段 | 期望 |
|---|---|
| `messages.inserted` | 首次 ≈ v3 的 messages 行数；**第二次跑应为 0** |
| `knowledge.mapped` + `archived` + `needs_review` | 合计 = 1,358 |
| `needs_review` | 允许 > 0（§17.2-3：模糊条目不许硬塞进本体） |
| `failed` | 应为 0；非 0 要先解释 |
| `accounts` / `account_groups` / `members_created` | 各 ≥ 1 / ≥ 群数 / 首次 > 0 |

## 3. 重建派生索引

```bash
# 换模型/换分词器必须 --fresh；平时增量对齐可省略
python tools/rebuild_index.py --fresh

# 只想先看全文能不能搜（不跑向量，快很多）
python tools/rebuild_index.py --fresh --no-embeddings
```

结束会自动跑 `check_index_integrity`；不通过看它的 `errors`（常见：换模型导致维度不一致 → 用 `--fresh`）。

## 4. 影子跑

```bash
python tools/build_eval_set.py --limit 50        # 从 v3 真实历史抽 50 题（一次性）
python tools/smoke_shadow.py --limit 5 --fake    # 先验链路（不花额度）
python tools/smoke_shadow.py --limit 20          # 真模型跑
python tools/eval_report.py --md data/eval-summary.md
```

看三件事：`status_counts.error` 必须为 0；`reason_counts` 里 `skip_no_mention` 多不多（准入是否过严）；`latency_ms.p90`。

## 5. 回退

```bash
# 派生索引坏了：删掉重建即可，它本来就是可丢弃的
python tools/rebuild_index.py --fresh

# 权威库要回退：用迁移前备份覆盖，然后重跑迁移（幂等）
# cp data/world.db.bak-XXX data/world.db
```

v3 从不参与回退——它一直是只读的，随时可以对照。

## 6. 切水位线（M4 才做，现在别做）

按 §17.4 的八步走；关键前提是「同一群同时只能有一个实例拥有发送权」。
**本仓库当前没有任何发送能力，所以谈不上切换，只有影子对照。**
## 7. 276 条 `needs_review` 的处置口径（**建议，待 owner 确认**）

迁移时按 §17.2-3 没有把这些硬塞进本体。以下是逐类口径与依据；确认后据此补映射规则并重跑迁移（幂等，只改 `migration_map.status`）。

| 类别 | 条数 | v3 启用数 | 建议去向 | 依据 |
|---|---|---|---|---|
| 话题 | 75 | **0** | `skipped` | 结构是「话题摘要 + 出处 + 相关人」，不是一段对话的封口；`episodes.group_scope_id` 必填，而这类 `group_id` 为空，硬迁会造出假群情景；真 episode 应由 `episode_build`（§654）从**消息窗口**封口生成 |
| 大事记 | 99 | **0** | `entity`（`entity_type='event'`）或 `skipped` | 基线六类里没有「事件」；`entities.entity_type` 是自由文本无 CHECK（§5.2），零 schema 改动、可逆。选择 entity 的唯一收益是「群里发生过什么」可检索 |
| 群成员动态 | 84 | 71 | 作为 `member.profile_summary` 的**更新提案**进收件箱 | 正文是「某人某月的动态摘要」，不是新对象；正好用上 M3 的提案 + 审批流程 |
| 群友补充 | 18 | 11 | **按行切分**后分别提案（member 补充 / event / meme） | 一条正文里混装 `[人物事实]`/`[群事件]`/`[群梗]`，整条无法映射到单一类型 |

### 若将来确实要「话题」

不要迁摘要。按 `出处` 里的时间回查 `messages` 窗口 → 交给 `episode_build` 生成真 episode（有 `start_ts_ms/end_ts_ms/topic_title/summary/transcript`）。
否则 `fts_episodes` 与情景向量里会塞满「一行引用冒充一段对话」的条目，反而污染召回。
