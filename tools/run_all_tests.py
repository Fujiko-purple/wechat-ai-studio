"""tools.run_all_tests · 一条命令跑完所有测试并给汇总表。

用法：
    python tools/run_all_tests.py                 # 全跑
    python tools/run_all_tests.py --filter search # 只跑路径含 search 的
    python tools/run_all_tests.py --fail-fast

退出码：0 = 全绿；1 = 有失败。
为什么需要：每个测试文件都能单独 python 跑，但「到底绿了多少条」要一眼看到。
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
_COUNT = re.compile(r"(\d+)\s+passed,\s+(\d+)\s+failed")


def counts(output: str, returncode: int) -> tuple[int,int]:
    """Count either project summaries or standard unittest summaries, never both."""
    custom=list(_COUNT.finditer(output))
    if custom:
        passed,failed=map(int,custom[-1].groups())
    else:
        run=re.findall(r"(?m)^Ran (\d+) tests? in [^\n]+$",output)
        end=re.findall(r"(?m)^(OK|FAILED)(?: \(([^\n]*)\))?\s*$",output)
        if not run or not end:
            return 0,1
        total=int(run[-1])
        state,notes=end[-1]
        values={k:int(n) for k,n in re.findall(r"(failures|errors|skipped|expected failures|unexpected successes)=(\d+)",notes)}
        failed=sum(values.get(k,0) for k in ("failures","errors","unexpected successes"))
        if state=="FAILED":
            failed=max(1,failed)
        passed=max(0,total-failed-values.get("skipped",0)-values.get("expected failures",0))
    return passed,failed or int(returncode!=0)


def discover(pattern: str) -> list[Path]:
    files = sorted(TESTS.rglob("test_*.py"))
    if pattern:
        files = [p for p in files if pattern in str(p.relative_to(TESTS))]
    return files


def run_one(path: Path, timeout: int = 600) -> tuple[int, int, int, str]:
    started = time.time()
    # 由父进程持有目录。子进程超时终止时，SQLite 句柄释放后仍能清理副本。
    try:
        with tempfile.TemporaryDirectory(prefix="wxbot-suite-") as folder:
            env = os.environ.copy()
            env.update(TMPDIR=folder, TEMP=folder, TMP=folder,
                       PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
            proc = subprocess.run(
                [sys.executable, str(path)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
            )
    except subprocess.TimeoutExpired:
        return 0, 1, int((time.time() - started) * 1000), "超时"
    except OSError as exc:
        return 0, 1, int((time.time() - started) * 1000), f"运行测试或清理临时目录失败，{exc}"
    output = (proc.stdout or "") + (proc.stderr or "")
    passed,failed=counts(output,proc.returncode)
    return passed, failed, int((time.time() - started) * 1000), output.strip().splitlines()[-1] if output.strip() else ""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="跑完所有测试并汇总")
    ap.add_argument("--filter", default="", help="只跑路径里含该子串的文件")
    ap.add_argument("--fail-fast", action="store_true")
    ap.add_argument("--timeout", type=int, default=600)
    args = ap.parse_args(argv)

    files = discover(args.filter)
    if not files:
        print(f"没找到测试文件（filter={args.filter!r}）", file=sys.stderr)
        return 1

    total_passed = total_failed = 0
    rows: list[tuple[str, int, int, int, str]] = []
    started = time.time()
    for path in files:
        rel = str(path.relative_to(ROOT)).replace("\\", "/")
        passed, failed, ms, tail = run_one(path, timeout=args.timeout)
        total_passed += passed
        total_failed += failed
        rows.append((rel, passed, failed, ms, tail))
        mark = "FAIL" if failed else "ok  "
        print(f"  {mark} {rel:<44} {passed:>3} passed  {failed:>2} failed  {ms:>6}ms")
        if failed and args.fail_fast:
            print(f"      ↳ {tail}")
            break

    elapsed = int((time.time() - started) * 1000)
    print()
    print(f"合计：{len(rows)} 个文件，{total_passed} passed，{total_failed} failed，{elapsed}ms")
    broken = [row for row in rows if row[2]]
    if broken:
        print("失败清单：")
        for rel, _passed, failed, _ms, tail in broken:
            print(f"  - {rel}（{failed} 条）：{tail}")
    return 1 if total_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
