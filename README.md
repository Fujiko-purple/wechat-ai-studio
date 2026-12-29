# WeChat AI Studio

[English](README.en.md) · [工程地图](docs/INDEX.md) · [贡献指南](CONTRIBUTING.md) · [数据安全](SECURITY.md) · [MIT](LICENSE)

在本机把群聊整理成可追溯的知识。AI 从对话里找证据、起草修改建议，由人核对来源、范围和版本后决定是否批准。可以用虚构群试验回复，也可以在微信离线时整理已获授权的存档。

**当前版本不会向微信群发送消息。** 这是知识治理工作台和群助手的开发版。微信客户端、账号、群聊原件、生产数据库及模型凭据均不随项目发布。

本仓库是唯一主力开发仓库。治理任务现支持长文分段阅读、实际模型交付后的累计核对、关联来源分页和紧凑执行过程。完成范围、验证边界与下一步见[当前状态](docs/STATUS.md)和[开发路线](docs/ROADMAP.md)。

从「知识库 → 浏览知识 → 交给管家」可发起[语义归类或关系发现](docs/contracts/semantic-governance.md)。可以让管家自己挑选资料，也可以勾选几条作为起点。管理台保留每条判断的依据，工作稿经人工送审和批准后生效。

想用自己的存档验证改动时，请先看[如何配置独立数据副本](docs/runbooks/private-runtime.md)。同一份源码可以切换演练和本地评估环境，真实数据、提示词和凭据保存在仓库外。

## 使用自己的群存档

Windows 用户可在 PowerShell 中使用 Python 3.13 创建独立环境。

~~~powershell
git clone https://github.com/Fujiko-purple/wechat-ai-studio.git
cd wechat-ai-studio
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[admin]"
~~~

已有 Studio 存档时，先按[独立数据副本说明](docs/runbooks/private-runtime.md)准备世界库、治理工作库、全文索引和外部配置。使用下列命令时替换为自己的配置绝对路径。

~~~powershell
.\.venv\Scripts\python.exe -B tools/run_admin.py --offline-govern --config D:/studio-sandbox/instance.yaml --port 18894
~~~

打开[存档群列表](http://127.0.0.1:18894/rooms)选择账号和群，浏览消息与成员，再进入[知识管家](http://127.0.0.1:18894/govern)。微信可以保持离线。浏览不要求模型密钥，运行 AI 治理需配置模型并确认范围。人工审批会改动当前副本。

想补入历史和新消息，可以在外部实例[配置只读来源](docs/runbooks/private-runtime.md#同步群聊)，然后到「群聊管理 → 同步群聊」选择要同步的群。支持本机已授权的 Alpha 读取服务或带账号登记的旧明文存档。初次使用可以从空库开始。登录微信本身不会授予历史读取权限，群内 @ 也不会触发回复。

<details>
<summary>可选的合成示例（没有存档时查看界面）</summary>

运行 `python -B tools/eval/practice.py --new --port 18893` 后打开[示例工作台](http://127.0.0.1:18893/govern)。这是开发和演示工具，与存档共用同一套页面。使用自己的群存档时无需创建或维护它。

- 继续上次演练可将 `--new` 改为 `--latest`，或激活虚拟环境后双击 `start-practice.bat`。
- 只检查初始化并退出可加 `--prepare-only`。如有端口冲突，请指定其他空闲端口。
- 在启动终端按 Ctrl+C 停止。请保留原有实例的独立目录和配置。

</details>

## 从一句话到一条正式记录

假设群里先说「周五在东门集合」，又有人纠正为「改到西门」。核对时需要看到原话、说话顺序和适用群，避免一次活动的安排变成所有群的长期规则。

| 环节 | 工作台做什么 | 代码 |
| --- | --- | --- |
| 收录 | 保留来源与顺序，对重复消息去重 | [接入](src/wxbot_studio/access/) |
| 检索 | 根据问题找到相关资料，编排主回复的上下文 | [检索](src/wxbot_studio/search/) · [上下文](src/wxbot_studio/context/) |
| 治理 | 在同一任务内整理分类、模板、记录与调整建议 | [治理 Agent](src/wxbot_studio/curator/) |
| 审批 | 校验版本、范围和证据，确认后才更新正式记录 | [对象与审批](src/wxbot_studio/ontology/) |
| 回看 | 在管理台复核操作和模型调用 | [管理台](src/wxbot_studio/admin/) |

`world.db` 保存原始资料和正式记录，`index.db` 是可重建索引。主回复只使用已编排的上下文，不直接调用工具。治理建议不会自动覆盖正式知识。

## 开发与验证

~~~powershell
.\.venv\Scripts\python.exe -B tools/check_layering.py
.\.venv\Scripts\python.exe -B tools/check_docs_links.py
.\.venv\Scripts\python.exe -B tools/run_all_tests.py
~~~

完整前端验证还需要 Node.js 和 Playwright Chromium，见[贡献指南](CONTRIBUTING.md)。测试使用合成数据。真实资料的治理质量、规模与长期稳定性需在独立授权环境评估。模型演练与评估请先阅读[使用边界](SECURITY.md)。
