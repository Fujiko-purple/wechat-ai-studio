"""curator.scheduler · 巡检调度。

状态：骨架（待实现）。

职责：
- 每日定时巡检、管理台指令、手选范围三种触发
- 投递 background_jobs（带业务化 idempotency_key）

不做：
- 不在请求线程内直接跑长任务

契约：母文档 §13.1、§8
"""
