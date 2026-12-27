"""admin · 管理台（FastAPI + Jinja2 服务端渲染，零构建链）。

状态：W6 实现中——骨架与安全闸已落地（app.py / security.py / data.py + 模板 + 静态资源）。

模块：FastAPI routers（`routers/`）+ 服务端模板（`templates/`）+ 原生 JS/CSS（`static/`）。
安全红线见 docs/adr/ADR-006-admin-zero-build.md §6 与母文档 §14.2/§14.3。

入口：
    python tools/run_admin.py            # 127.0.0.1:8889
"""
