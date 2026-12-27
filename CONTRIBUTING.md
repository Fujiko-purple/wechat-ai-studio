# 参与开发

使用 Python 3.13 的独立虚拟环境，安装项目和管理台依赖。完整回归建议同时安装 Node.js 22 和 Playwright。

~~~sh
python -m pip install -e ".[admin]" playwright
python -m playwright install chromium
python -B tools/check_layering.py
python -B tools/check_docs_links.py
python -B tools/run_all_tests.py
~~~

使用 `python -B tools/run_all_tests.py --filter curator` 单独验证治理模块。提交前运行全量回归。复现问题时用虚构内容，提供环境版本和最小测试。请勿附上原始工作库或真实聊天截图。

公开贡献使用分支和 PR。描述行为变化以及验证过和没有验证的部分。架构改动请同步相应的契约和决策记录。

## 单仓库开发与推送前核对

从本公开仓库当前分支继续开发，进度以[状态](docs/STATUS.md)和[路线](docs/ROADMAP.md)为准。不要添加私有仓库远端或合入其历史；迁入遗漏代码须逐项核对公开版改动。生产资料、配置、人设和密钥放在仓库外，演练和测试只用合成材料。

暂存后、推送前分别执行：

~~~sh
git diff --cached --stat
git diff --cached
python -B tools/check_public_content.py --staged
git fetch origin
git log origin/main..HEAD
git diff origin/main..HEAD
python -B tools/check_public_content.py --range origin/main..HEAD
~~~

如已有功能分支远端，以已人工审核的对应远端提交作为基线。范围扫描会读取每个新增提交的完整树和提交元数据，因此能发现“中间加过、最后删了”的泄露；基线之前的历史不在该范围内。首次建立可信基线可用 `--all-history HEAD` 检查，既有合成安全夹具的命中仍须明确人工复核，不能改写公开历史来消除扫描提示。

`--policy <仓库外文件>` 可补充 `forbidden_literals` 字符串列表与逐文件SHA256绑定的 `reviewed_binary`；私有词表和扫描现场报告不提交。不接受工作树内的策略文件。输出只含规则、位置和提交，不输出命中原值。

模式扫描通过不能代替人工检查，不得整目录忽略tests、拆分/编码真实秘密或把私事标成synthetic。明确的合成安全哨兵应保留测试原有的脱敏/不泄露断言。CI另扫描最终提交，它不是本地推送前的完整范围审查；工具不会自动拦截所有 `git push`，执行者须遵守[AGENTS](AGENTS.md)的逐次核对要求。
