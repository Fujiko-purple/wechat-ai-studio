# 公开代码与自己的数据一起使用

开发只使用公开仓库的本地检出。GitHub保存可公开的代码和文档，机器上另设不属于任何源码仓库的运行目录，保存真实数据、配置、人设、密钥以及治理产生的日志/结果。

## 三个独立用途

| 用途 | 代码 | 资料与输出 |
|---|---|---|
| 开发与CI | 当前公开分支 | 临时合成库、协议模型，退出后清理 |
| 本机真实效果评估 | 同一份代码 | 仓库外、已获授权的独立数据副本与私人配置；禁发 |
| 现有生产机器人 | 原运行实例 | 原有运行资料保持原样；开发不会自动替换它 |

不需要公开数据，也不需要维护两份源码。真实资料让你发现检索、分类或交互问题；修复进入公开代码，可复现的回归改写成虚构案例。公开记录只写经过审查的行为与结论，原题、回答、治理稿、截图和原始日志仍是私人资料。

## 配置与使用边界

用 `--offline-govern` 启动时，管理台只加载公开基线与 `--config` 显式指定的外部文件，跳过源码目录里的本地覆盖和 `WXBOT_STUDIO_HOME`。相对路径默认按源码根解析，即使 YAML 在其他目录也一样。下面是 Windows 配置示例，实际使用时将它保存在仓库外，绝对路径指向已核对的独立副本。

~~~yaml
paths:
  world_db: D:/studio-sandbox/data/world.db
  index_db: D:/studio-sandbox/data/index.db
  backup_dir: D:/studio-sandbox/backups
  model_dir: D:/studio-sandbox/models
bot:
  shadow_mode: true
  send_enabled: false
  persona: |
    你是本群的记录助手。
media:
  intake_roots:
    example-account: D:/studio-sandbox/incoming-media/example-account
~~~

| 资料 | 外部保存位置与核对要点 |
|---|---|
| 治理任务、账号提示词、服务设置和已保存凭据 | 跟随世界库，文件名为 `<世界库文件名>.govern.db`。Windows 页面保存的密钥由当前用户 DPAPI 保护，换机器或用户时可能需要重新配置。也可用 `api_key_env` 指定环境变量名 |
| 独立收件箱 | 默认在世界库同目录的 `incoming.db`。即使指定 `paths.incoming_db`，仍须是该位置 |
| 私人人设 | 可在仓库外 YAML 使用 `bot.persona` 或通过账号设置保存到工作库。主回复也能读取绝对路径 `bot.persona_path`，但管理页不会回显源码根外的文件内容 |
| 图片和表情 | 已导入字节在世界库。为每个需取图的账号指定 `media.intake_roots`，否则会使用源码根下的默认目录。旧版导入入口按相邻目录找来源，不要用目录链接接到生产实例 |
| 日志和导出 | 实时日志使用内存缓冲，审计记录和用量在数据库中。终端输出、截图、导出和评估结果另存到仓库外 |

用 [studio_snapshot.py](../../tools/studio_snapshot.py) 的 `--check`、`--save`、`--verify` 和 `--restore-copy` 分别核对、备份、验证和恢复到新目录。检查备份是否包含世界库、治理工作库和已有收件箱。单独备份世界库会漏掉治理任务。索引需另行核对或重建，配置、人设、明文素材目录和模型资源单独管理。

旧存档需要升级时，先确认成套备份可恢复。仅对已经独立恢复的目录操作。已有旧版 `world.db` 时可在副本使用 `python -B tools/init_db.py --data-dir D:/studio-sandbox/data` 执行结构迁移。该工具还会初始化根目录的索引文件。需要重建全文索引时，运行 `python -B tools/build_text_index.py --data-dir D:/studio-sandbox/data`，把核验通过的输出路径填入 `paths.index_db`。勿使用空索引代替配套索引。原目录和运行中的数据库不参与这些步骤。

先用空闲端口检查离线模式、文件和路由。启动批处理没有透传这些参数，应直接用 Python 入口。

~~~powershell
python -X utf8 -B tools/run_admin.py --offline-govern --config D:/studio-sandbox/instance.yaml --host 127.0.0.1 --port 18894 --check-only
~~~

检查通过后去掉 `--check-only` 启动。进入 `/rooms` 选择账号与群，在 `/govern` 检查知识库、来源和历史任务。没有数据时先核对所选副本、群授权及存档日期。登录微信不会自动补齐此副本。没有存档的人可选择查看合成示例，已有资料的使用者无需维护示例库。

离线治理只允许回环监听，禁止启动机器人接入、群消息投递和自动任务。浏览可以不配置模型。可通过当前进程的 `STUDIO_EVAL_KEY` 配置本机治理网关，或使用已启用的账号治理通道。手动确认模型任务会把选定范围内的资料发送到所选服务，手动批准会修改副本。普通管理台未启用这个选项时仍可能启动已有后台计划，单独设置禁发开关不会禁止后台模型调用。

源码迁移不自动搬迁数据或启动服务。本次开发环境已可继续合成测试；真实数据副本的准备、升级和实际治理按[路线](../ROADMAP.md)推进。生产v3保持独立，真实发送不会因为配置了模型而获得授权。

## 同步群聊

没有 Studio 存档时，可在全新外部目录运行 `python -B tools/init_db.py --data-dir D:/studio-sandbox/data`，按上文指定新建的世界库和索引。已有存档时先备份成套资料。以下配置二选一，放在外部 YAML 顶层，重启本地离线实例生效。省略 `archive_sync` 时仍只浏览和治理已有资料。

### 本机已授权的 Alpha 读取服务

~~~yaml
archive_sync:
  enabled: true
  kind: alpha
  base_url: http://127.0.0.1:5031
  token_env: STUDIO_ARCHIVE_TOKEN
  inspect_login: true
~~~

只在已获授权的读取服务上使用，按实际端口修改。设置相应环境变量，不将令牌写入仓库。服务本身不要求凭据时可省略 `token_env`。服务需主动提供已选账号、群会话及分页消息。程序只允许回环 IP，使用只读 GET，不跟随重定向，不借用系统代理，不接管推送通道。协议要求见[消息接入契约](../contracts/access-event.md#离线治理的只读同步)。

### 已登记的旧明文存档

~~~yaml
archive_sync:
  enabled: true
  kind: archive
  archive_root: D:/authorized-archive
  inspect_login: true
~~~

目录须含 `data/accounts.json` 与同源的 `data/bot.db`。只列出已启用账号明确登记的群。旧表中的消息按群共享，不能据此猜测未登记群属于哪个账号。来源只做文件读取，SQLite 仅打开世界库目录下的临时副本。增量检查会核实来源文件和日志，变化时重新复制，需预留一个源库和写入日志的空间。临时副本包含敏感资料，请限制运行目录权限。正常退出或空闲约两分钟后释放。异常退出后先确认实例已停止，再检查遗留的 `archive-read-*` 目录。

### 选择群和检查新增

1. 进入「群聊管理 → 同步群聊」。打开页面只发现群。开启 `inspect_login` 时在 Windows 核对微信进程名与最近登录目录标记时间，不读取标记文件内容。未登录、账号线索不符和来源离线不妨碍浏览原存档。数据来自授权来源，程序不会直接打开微信聊天数据库。
2. 按账号与群选择「同步历史」。每页写入前校验身份、绑定和消息范围。共享群可有多条绑定，消息按稳定标识去重。点击停止会在当前页处理后停下，重新打开可继续。无需启动机器人，历史 @ 不触发模型、回复、审批或投递。
3. 已同步群可「检查新增」或开启「每分钟同步」。一次只跟踪选中的群，离开页面即停。来源变动、撤权或断线会暂停，请重新发现并核对。浏览器休眠可能延后检查。索引待更新时可再次检查，若有积压的知识事件，先处理已有变更或按上文重建配套索引。
4. 页面日期反映本地已存消息。来源可读范围、删改和缺口取决于授权服务或存档。禁止将已有旧存档的群直接切到另一套消息标识进行叠加。读取历史不授予发言权限。

## 查看已导入的表情

离线治理默认不显示图库。要在本机查看已经导入该账号的图片与表情，将下列字段并入外部实例已有的配置段，保留原有端口和访问设置。修改后重启这个独立实例。

~~~yaml
admin:
  browse_media: true
~~~

「图片与表情」可查看自设、群友收藏、启用状态与标签。离线模式不开放上传、编辑、停用、取图、预演或发送。开启此入口不会从其他程序拷贝素材。

已经绑定的消息图片可直接预览。有些旧消息只保存了机器人使用的表情名。若拥有上文的旧明文存档，且相同素材已导入同账号，可在现有 `archive_sync` 中设置 `sticker_previews: true`，保留 `enabled: true`、`kind: archive` 与授权目录。用外部配置的绝对路径生成[显示索引](../adr/ADR-035-display-only-sticker-previews.md)。

~~~powershell
python -X utf8 -B tools/build_sticker_previews.py --config D:/studio-sandbox/instance.yaml
~~~

该工具只读授权清单和外部世界库，写入世界库同目录的 `sticker-previews.json`。`verified` 和 `omitted` 按素材名与账号组合计数，不能当成消息数。文件含私人摘要，不应推送。素材更新后可重新生成。关闭预览开关并重启离线管理台即可停用。核对不上的标记保留原文，不能据此认定聊天图片已经迁入。

## 提交之前

检查Git暂存内容和每个待推提交，使用[隐私检查工具](../../tools/check_public_content.py)及[贡献指南](../../CONTRIBUTING.md)中的命令。`.gitignore`只防误纳入，不能代替外部目录隔离。不要将私有报告改扩展名或编码后提交；复现所需的数据应重建为明确虚构夹具。
