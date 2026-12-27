# WeChat AI Studio · 公开仓库

先读 README.md、SECURITY.md、docs/INDEX.md 和所改模块的契约。

- 只在这个公开仓库处理公开问题和贡献，不要添加私有远端、内部交接记录、个人配置或工作库。禁止将其他仓库历史合并到这里。
- 分支提交后通过 PR 说明范围、复现步骤与测试。保留社区贡献。同步遇到双方修改同一文件时，先审查差异，不强推。
- 测试仅用临时合成数据、模拟模型、空闲本机端口。禁止连接运行中的机器人或调用真实发送接口。
- world.db 为权威数据，index.db 可重建。主回复不挂工具。治理 Agent 只能提议，保留人工审批、版本和范围校验。
- 修改身份、作用域或存储边界先写 ADR。改跨模块接口同步 docs/contracts。
- 运行 python -B tools/check_layering.py、python -B tools/check_docs_links.py 和 python -B tools/run_all_tests.py。不要把离线测试表述为真实环境验收。
