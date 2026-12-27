"""测试隔离辅助：进程级临时目录与历史真实数据冒烟的手工门禁。"""
from __future__ import annotations

import atexit
import functools
import gc
import os
import sys
import tempfile
import unittest
from pathlib import Path

#: 旧真实数据冒烟的唯一授权方式：单独执行该测试文件并显式传本参数。
#: 不读取任何环境变量；测试运行器、应用启动或整批回归都不会携带它。
MANUAL_REAL_DATA_SMOKE_FLAG = "--allow-real-data-smoke"

_workspace: tempfile.TemporaryDirectory | None = None


def _release(folder: tempfile.TemporaryDirectory) -> None:
    # Windows 不能移除仍被连接占用的文件。先回收仅剩循环引用的临时连接。
    gc.collect()
    folder.cleanup()


def scratch_dir(*, prefix: str = "case-") -> Path:
    """每个夹具独享一个子目录。只清理本进程创建的父目录，绝不扫描系统临时目录。"""
    global _workspace
    if not prefix or Path(prefix).name != prefix or prefix in {".", ".."}:
        raise ValueError("临时目录前缀只允许单个文件名")
    if _workspace is None:
        _workspace = tempfile.TemporaryDirectory(prefix="wxbot-cases-")
        atexit.register(_release, _workspace)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=_workspace.name))


def _manual_real_data_smoke_requested(fn) -> bool:
    """仅当单文件本身被直接执行且唯一额外参数是专用旗标时返回真。"""
    if not sys.argv or list(sys.argv[1:]) != [MANUAL_REAL_DATA_SMOKE_FLAG]:
        return False
    invoked = os.path.normcase(os.path.abspath(sys.argv[0]))
    source = os.path.normcase(os.path.abspath(fn.__code__.co_filename))
    return invoked == source


def manual_real_data_smoke(fn):
    """标记只能手工授权执行的历史真实数据冒烟。

    缺省在进入原函数体之前抛出 ``unittest.SkipTest``：不构造或探测 world/index/v3
    路径，不加载本地配置。手工授权只认单文件命令行上的专用旗标，完全不看环境变量；
    普通 unittest 发现、整批测试运行器和带其它参数的执行仍然明确跳过。
    """

    @functools.wraps(fn)
    def guarded(*args, **kwargs):
        if not _manual_real_data_smoke_requested(fn):
            raise unittest.SkipTest(
                "历史真实数据冒烟默认隔离跳过（未探测真实库/本地配置）。"
                "仅限确需手工验证时单独运行本文件并显式传 " + MANUAL_REAL_DATA_SMOKE_FLAG
            )
        return fn(*args, **kwargs)

    return guarded
