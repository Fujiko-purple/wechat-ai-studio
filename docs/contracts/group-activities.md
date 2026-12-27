# 塔罗牌接口

## 适用模块

`runtime/games/service.py`、`runtime/games/policy.py`、`daily_rules.py`、`cards.py`、`admin/data_games.py`、`admin/routers/games.py`。URL 保留 `/rooms/games` 和 `/api/games/`，方便既有导航继续使用。范围以 [ADR-028](../adr/ADR-028-tarot-scope.md)为准。

## 输入与输出

`for_message(cfg, world, message, now_ms=...)` 回查本群 msg_uid、原始内容及可靠发言者。仅塔罗命令返回 handled=true，其余继续普通群聊流程。`is_enabled_command(world,message)` 只读核对本群有效设置、暂停、身份及明确塔罗语法。原玩法命令不会触发这个活动入口。

抽牌结果含 kind=tarot、text、card，以及适用时的 repeated、duplicate。scene 含 kind、facts 与 allow_polish。facts 包含 name、position、keywords、meaning、repeated、text，均来自程序已经确定的牌面。media_asset 为 `{id,version,kind}` 或空。人设解读与模拟素材由主任务接线，任何模型输出都不能改变抽牌。

`play` 的 mode 为 practice 或 runtime。管理台 play 仅允许三个虚拟角色，使用独立试玩记录。正常运行以可靠成员身份计每日次数。相同事件编号绑定发言者和命令，不重复抽牌或记数。每个日期的历史都可用于跨日迟到请求复用。

## 管理台操作

所有 POST 使用现有管理员鉴权、Origin 与 CSRF。open 返回账号群、22 张牌名和试玩角色。status 输入 account、room、mode，返回有效 config、保存的 stored、来源 origin、账号默认规则及版本、最近 100 条抽牌历史与今天和近 7 天次数。feed 提供最近 20 条塔罗记录。

save 输入本群 revision、config、confirm=true。config 包含 enabled、features.tarot、inherit、expressive、tarot_assets。inherit 表示沿用账号默认。旧配置中其他玩法字段可以读取，但不参与执行。save_defaults 使用账号默认版本、value、confirm=true。默认规则包含 mode、allow、deny、new_default、features、expressive、tarot_assets，按 scope id 核对名单。

assets 输入账号群与 query，只返回当前账号已启用素材的摘要与预览地址。tarot_assets 的键为大阿卡纳编号加 `-up` 或 `-rev`，例如 `0-up`，值为当前账号素材 id。保存和执行分别检查，停用素材不会作为执行结果返回。

## 失败语义

授权失效、消息身份不一致、重复事件内容变化、并发版本过期拒绝操作或返回 409。未知命令返回 handled=false，包含已经移除的旧玩法命令。数据库事务失败同时回滚抽牌与回执。图片失效时保留确定性文字。人设解读关闭时重复事件也会按当前偏好重新判断 allow_polish。

## 权威指针

[ADR-028](../adr/ADR-028-tarot-scope.md)记录用户收窄范围。[ADR-025](../adr/ADR-025-group-activities.md)保留早期工作库隔离依据。世界库保留原始消息与素材，账号策略、试玩和抽牌运行记录保存在本机工作库。
