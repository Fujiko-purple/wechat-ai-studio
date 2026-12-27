"""curator.episodes · Episode 构建 worker。

状态：骨架（待实现）。

职责：
- 按时间窗把群聊封口成 Episode，写 transcript 与 object_sources
- 以 idempotency_key 保证重复执行幂等

不做：
- 不在实时回复链路里同步执行

契约：母文档 §5.2、§8.4
"""
