"""tools.check_layering · 单向依赖守卫（docs/architecture/01-overview.md 第 3 节）。

用法：
    python tools/check_layering.py [--json]

为什么需要它：分层规则写在文档里没人执行，几个波次并行之后就一定会烂。
这个脚本把规则变成可执行检查，进 CI 或每次收口跑一遍。

退出码：0 = 无违规；1 = 有违规。
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "src" / "wxbot_studio"

#: 层号越小越底层。上层的模块可以 import 下层的，反之不行。
LAYERS: dict[str, int] = {
    "core": 0,
    "storage": 1,
    "ontology": 2,
    "llm": 2,          # 只依赖 core/storage
    "access": 2,       # 只依赖 core/storage
    "search": 3,       # storage + ontology + llm 的类型
    "context": 4,      # + search
    "pipeline": 5,     # + context/search/llm/access
    "runtime": 6,
    "curator": 6,
    "admin": 6,
}

#: 数值上过得去、但架构上不允许的依赖（同层与跨层的特例）。
FORBIDDEN: tuple[tuple[str, str], ...] = (
    ("ontology", "llm"),
    ("ontology", "search"),
    ("ontology", "context"),
    ("ontology", "pipeline"),
    ("ontology", "curator"),
    ("ontology", "admin"),
    ("ontology", "access"),
    ("llm", "ontology"),
    ("llm", "search"),
    ("llm", "context"),
    ("llm", "pipeline"),
    ("llm", "access"),
    ("access", "ontology"),
    ("access", "search"),
    ("access", "context"),
    ("access", "pipeline"),
    ("access", "llm"),
    ("storage", "ontology"),
    ("storage", "search"),
    ("storage", "context"),
    ("storage", "pipeline"),
    ("storage", "llm"),
    ("storage", "access"),
    ("search", "context"),
    ("search", "pipeline"),
    ("search", "curator"),
    ("search", "admin"),
    ("context", "pipeline"),
    ("context", "curator"),
    ("context", "admin"),
    ("core", "storage"),
    ("core", "ontology"),
    ("core", "search"),
    ("core", "context"),
    ("core", "pipeline"),
    ("core", "llm"),
    ("core", "access"),
)

#: 同层互引允许的例外（例如 search 内部跨文件）。空表示同层互引一律允许。
_IMPORT_RE = re.compile(r"^\s*(?:from\s+(?:\.+)([A-Za-z_][A-Za-z0-9_]*)|from\s+wxbot_studio\.([A-Za-z_][A-Za-z0-9_]*)|import\s+wxbot_studio\.([A-Za-z_][A-Za-z0-9_]*))", re.M)


def module_layer(path: Path) -> str | None:
    try:
        relative = path.relative_to(PKG)
    except ValueError:
        return None
    parts = relative.parts
    if len(parts) < 2:
        return None
    return parts[0] if parts[0] in LAYERS else None


def imports_of(path: Path) -> set[str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    found: set[str] = set()
    for match in _IMPORT_RE.finditer(text):
        name = match.group(1) or match.group(2) or match.group(3)
        if name in LAYERS:
            found.add(name)
    # from .. import x 形式：把 x 也当作潜在模块名（避免漏检）
    for match in re.finditer(r"^\s*from\s+\.\.+\s+import\s+([A-Za-z_][A-Za-z0-9_, \t]*)", text, re.M):
        for piece in match.group(1).split(","):
            name = piece.strip().split(" ")[0]
            if name in LAYERS:
                found.add(name)
    return found


def check() -> dict:
    violations: list[dict[str, str]] = []
    for path in sorted(PKG.rglob("*.py")):
        layer = module_layer(path)
        if layer is None:
            continue
        for target in sorted(imports_of(path)):
            if target == layer:
                continue
            reason = ""
            if (layer, target) in FORBIDDEN:
                reason = "该依赖被架构显式禁止（01-overview §3）"
            elif LAYERS[target] > LAYERS[layer]:
                reason = f"下层 import 上层（{target}={LAYERS[target]} > {layer}={LAYERS[layer]}）"
            if reason:
                violations.append(
                    {
                        "file": str(path.relative_to(ROOT)).replace("\\", "/"),
                        "layer": layer,
                        "imports": target,
                        "reason": reason,
                    }
                )
    return {"violations": violations, "layers": LAYERS}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="单向依赖守卫")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    report = check()
    violations = report["violations"]
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if not violations:
            print("layering: OK（未发现反向依赖）")
        else:
            print(f"layering: {len(violations)} 处违规")
            for item in violations:
                print(f"  {item['file']}: import {item['imports']} — {item['reason']}")
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
