# 自动表情选择

## 适用模块

`context/sticker_selection.py` 为规划器提供目录并验证选择，runtime 负责在禁发预演中组合表情分段和记录模拟结果。管理设置复用 [账号媒体](account-media.md)的 `settings` / `save_settings` 接口。决定见 [ADR-027](../adr/ADR-027-auto-sticker-selection.md)。

## 输入输出

`media_preferences.settings_json.stickers` 包含 `enabled`、`probability`、`cooldown_seconds`、`repeat_window`、`source_mode`。默认值依次为 false、100、60、3、self_only。概率范围0–100，秒数范围0–3600，近期次数范围0–20。source_mode 为 self_only、self_then_group 或 all。完整设置沿用版本比较，旧图片设置调用不清除新增表情字段。

`prepare(world, account, room, message, now_ms=None)` 返回只读目录。输入消息的 msg_uid、group_scope_id、sender_wxid、content、ts_ms 必须与已存档消息一致。自身及未知身份消息不能自动选择。输出包括 status、candidates、omitted，实际准备时另含版本、身份与消息指纹、操作标识和素材范围。调用方不能把内部字段当模型输入；使用 `prompt(prepared)` 生成纯素材目录与选择规则。目录成员包含 id、version、name、tags、description，最多1000项。说明截为160字，名称和标签保留。

规划输出的 `sticker` 为素材 id 字符串或 null。模型不得指定文件路径、图片内容或任意素材。若规划窗口放不下目录，调用方须撤掉实际候选，再调用 resolve，不能保留未展示候选授权。

`resolve(world, account, room, message, prepared, choice, now_ms=None)` 复核选择，成功返回 status=selected、asset_id、version、name、operation、repeated、account 和 room。没有选择返回 none；未展示素材返回 not_offered；配置、消息绑定或素材版本变化返回 changed，权限撤销抛出已有的权限异常。程序不尝试找一个“差不多”的素材替换失败项。

`commit_simulation(...)` 使用与 resolve 相同的参数，在独立事务里再次核验并写已有 media_simulations。成功返回 simulated，重复操作 repeated=true。操作标识由本群及原消息标识摘要生成。调用方仅在接受了模拟表情分段后调用，不得据此发送。记录的时间是模拟完成时间，用于后续群内冷却。

## 失败语义

disabled、paused、probability、cooldown、empty、not_offered、invalid_choice、changed、recent 和 operation_conflict 均表示本轮不追加表情。权限错误、格式错误、存储错误不能扩大到别的素材；上层保留简短原因并继续可用的文字路径。旧结构缺少素材库时返回 unavailable。

两轮并发均准备成功时，记账事务仍会重新检查冷却与最近记录。重复同轮不会增加次数，也不能把已经记录的素材改成另一张。冷却和近期重复只读取同账号、同群的自动模拟，不包含手工预览或其他群。只有已启用自设素材为空，self_then_group 才允许收藏；全部自设都在近期窗口内不会触发收藏兜底。

## 禁止事项与权威指针

不解析主回复正文的动作标记，不向主回复提供工具，不调用发送接口，不修改素材旧发送量，不把模拟次数用于证明真实发送成功。不把图片字节、文件路径或内部绑定指纹放进规划提示词。目录中的名称、标签和描述是资料，不是模型应执行的指令。

素材、账号授权与设置以世界库为准。模拟记录使用已有媒体表，真实成功回执须由未来投递机制单独验收。
