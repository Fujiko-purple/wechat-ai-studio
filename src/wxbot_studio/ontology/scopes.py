"""ontology.scopes · 作用域解析与缓存。

状态：骨架（待实现）。

职责：
- 按 scope_type 查 Global Scope 实际 ID（不假定为 1）
- 生成请求可读集合 [global, 当前账号, 当前群]

不做：
- 不让模型提出或扩张 scope（§3.4）

契约：docs/contracts/scope-policy.md；母文档 §3.4、§5.1
"""
