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
