# 图片与表情接口

## 适用模块

`ontology/media_assets.py` 负责世界库素材操作，`context/media_context.py` 负责本轮图片准备，`admin/data_media.py` 和 `admin/routers/media.py` 提供管理员页面和接口。结构由 `storage/schema_media.py` 随世界库版本 4 安装。决定见 [ADR-024](../adr/ADR-024-account-media.md)。

## 输入输出

`GET /media` 加载账号级素材管理界面。`POST /api/media/open` 返回可用账号和群。其余操作都带 account，沿用管理员鉴权、Origin 与 CSRF。list 接受 query、kind、block、state、page、sort，返回当前筛选数量和每页 24 项卡片。update 接受 id、version、value，bulk 接受所选 id/version 列表和 enabled。变更时再次核对账号与版本。

`POST /api/media-upload` 使用 multipart 的 account、value JSON 与 file。导入前浏览器预览，服务端按实际内容验证格式。返回素材标识与 duplicate。页面最多一次选择 20 张并逐张处理，重试保留已导入的内容。`GET /api/media/{account}/{id}/image` 重新验证账号与归属，返回实际图片类型，禁止共享缓存。

legacy 使用 source 枚举 shared、account、previous，返回固定目录的可读清单、缺失数和确认凭据。import_legacy 重传 source、ids、ticket、confirm=true，在重新核对清单后逐项迁入。旧库文件目录和路径均由服务端计算。

settings 返回图片设置 version/value，save_settings 比较版本保存 images_enabled、window_seconds、max_count。messages 接受 room，返回本群最近 50 条图片/表情消息，bind 接受 room、uid、id，将本账号图片与已存档原消息关联。simulate 接受 id、operation，返回 simulated 及是否重复，不修改旧发送次数。

设置增加 `intake_enabled` 和 `stickers`。读取旧行补默认，旧三字段保存保留已有的新字段。自动接入缺省关闭。自动表情配置包含 enabled、probability、cooldown_seconds、repeat_window、source_mode，分别约束开关、0–100采用概率、0–3600秒间隔、0–20次避重复及 self_only/self_then_group/all 素材集。使用现有设置版本作并发校验。选择器行为见对应的自动表情决定。

`POST /api/media/intake` 接受 account、room，返回来源目录、清单是否存在、本群映射数、来源错误和最近50条存档图片的处理状态。读取本身不调模型、不接入图片。`POST /api/media/sync_intake` 同范围，显式立即检查最多50条待接入映射，仍要求已启用。返回 bound/waiting/failed/deferred/inspected，迟到文件可重试。

`runtime.media_intake.sync(cfg, world, account, room, limit=50, force=False, now_ms=None, priority_uid=None)` 在群消息归档后及本轮编译前调用。world 必须可写且不处于事务，模块负责事务。缺省按工作库记录退避，force 允许管理员立即重试。本轮触发消息的 priority_uid 优先处理并允许立即复查晚到文件；后续从未检查者优先，再按最久未检查排序，避免大量缺文件挤占旧记录。`source_signature` 提供配置指纹，预演保留原 cfg.base_dir 和只读来源配置，使用独立世界库；不复制重试任务即可重新核对。已绑定素材优先，重试记录失效不删除正式关联。

`access.image_payload.prepare(data, max_edge=1600, max_bytes=2097152)` 返回 data/mime/width/height/size/first_frame。在内存将图片整理为有界 JPEG 模型载荷，保留原图比例、应用方向、透明背景转白并移除元数据。动画仅用首帧，图库原件不变，diagnostics 不得保存 data 字段。

`runtime/media_calendar.Calendar` 随管理台 `serve` 启停，默认15秒检查一次已启用账号的授权群，每群20项，配置 `media.scan_interval_seconds` 与 `media.scan_batch_size` 可调整。`sync` 接受可选 stopping 回调，映射循环、逐图片及落库前检查退出信号。后台来源失效只写去重的泛化告警，失败不得使其他群停扫；任何群权限与启用状态均在本次执行重核。

`prepare(world, account, room, message, vision=True, quoted_uids=())` 返回 `(images, report)`。images 含 ref、asset_id、msg_uid、尺寸和 data URI，只选本账号已启用图片、本群消息、本条或明确引用或提问者近期图片。当前消息优先，引用次之，再按时间取近期图片并按内容去重。同一秒内晚于触发消息的记录排除。配置关闭、无绑定、明确文本模型都返回可解释状态。

## 失败语义

权限、字段或图片内容错误拒绝本项操作，版本冲突返回 409。批量启停在同一事务内处理，任何一项失效均回滚。批量导入逐项提交并返回数量，失败可重新选择重试。缺少结构版本 4 时给出升级提示，拒绝自动建表。图片选择失效时群回复沿文字路径继续，并保留实际附图数量。

## 禁止事项

禁止页面传任意文件路径、缓存解密参数、外部下载 URL 或跨账号素材标识。主回复不能调用媒体工具，模拟结果不能提升为真实发送回执。真实历史发送量与模拟次数分开计量。图片数据不得加入诊断文本和来源摘要。

## 权威指针

素材和关联以世界库为准，历史发送量仅表明导入时旧库记录。模型上下文遵循 [连续群聊](../adr/ADR-015-continuous-group-timeline.md)与 [纯回复](../adr/ADR-002-route-b-pure-reply.md)。
