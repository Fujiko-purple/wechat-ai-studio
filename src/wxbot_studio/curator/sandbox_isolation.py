"""W4 临时分析脚本的隔离能力探测与保守拒绝入口。

普通 subprocess、工作目录、清空环境变量、超时或作业对象都不能单独证明文件系统、网络、
凭据与进程树隔离。本模块不提供宿主机脚本后端，也不把探测到的 CLI/容器/作业对象当作
已验证沙箱：只要没有可核实的具体后端，execute_temp_script 始终拒绝且不启动脚本。
"""
from __future__ import annotations

import ctypes
import os
import platform
import re
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .programs import canonical_json, sha256_text

SCRIPT_PROTOCOL_VERSION = "w4.temp_script.v1"
ISOLATION_BLOCKER_CODE = "isolation_unverified"
REQUIRED_ISOLATION = ("filesystem", "process_tree", "network", "credentials", "resource_limits")
_ARTIFACT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_DISALLOWED_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class ProbeCheck:
    name: str
    status: str
    sufficient: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "status": self.status, "sufficient": self.sufficient, "detail": self.detail}


@dataclass(frozen=True)
class IsolationProbeReport:
    platform: str
    checks: tuple[ProbeCheck, ...]
    requirements: tuple[str, ...]
    verified_backend: str | None
    can_run_temp_script: bool
    verdict: str
    blocker_code: str
    blocker_summary: str
    probed_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "w4.isolation_probe.v1", "protocol_version": SCRIPT_PROTOCOL_VERSION,
            "platform": self.platform, "checks": [check.to_dict() for check in self.checks],
            "requirements": list(self.requirements), "verified_backend": self.verified_backend,
            "can_run_temp_script": self.can_run_temp_script, "verdict": self.verdict,
            "blocker_code": self.blocker_code, "blocker_summary": self.blocker_summary,
            "probed_at": self.probed_at,
        }


def probe_isolation(
    *,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
    executable: Callable[[str], bool] | None = None,
    path_exists: Callable[[str | os.PathLike[str]], bool] | None = None,
) -> IsolationProbeReport:
    """只读探测可见能力；任何单项都不够，当前没有经过验证的完整隔离后端。"""
    system = platform_name if platform_name is not None else platform.system()
    environment = env if env is not None else os.environ
    which_path = environment.get("PATH", "") if isinstance(environment, Mapping) else ""
    has_executable = executable or (lambda name: shutil.which(name, path=which_path) is not None)
    exists = path_exists or os.path.exists
    checks: list[ProbeCheck] = []

    if system == "Windows":
        has_job_api = hasattr(ctypes, "windll") and hasattr(getattr(ctypes.windll, "kernel32", None), "CreateJobObjectW")
        checks.append(ProbeCheck(
            "windows_job_object",
            "observed_insufficient" if has_job_api else "unavailable",
            False,
            "受限作业对象可约束进程/CPU/内存，但不能证明宿主文件系统、默认网络与父进程凭据不可达；不构成完整沙箱。",
        ))
        for name in ("docker", "podman"):
            present = bool(has_executable(name))
            checks.append(ProbeCheck(
                f"container_cli:{name}", "unverified" if present else "unavailable", False,
                "发现命令行入口不等于守护进程可用，也不证明挂载、网络、凭据和进程树隔离已生效。"
                if present else "未发现该容器命令行入口。",
            ))
        checks.append(ProbeCheck(
            "container_runtime", "unverified", False,
            "即使检测到容器环境标记也不能确认本进程属于为临时脚本单独创建、限额并断网的受控容器。",
        ))
    else:
        if exists("/proc/self/status"):
            checks.append(ProbeCheck(
                "linux_seccomp_or_proc", "observed_insufficient", False,
                "进程自述的 seccomp 状态只是观察到的事实，不能证明临时脚本没有宿主挂载、网络或凭据访问。",
            ))
        else:
            checks.append(ProbeCheck(
                "linux_seccomp_or_proc", "unavailable", False, "没有可读取的 /proc 自述状态。",
            ))
        container_marker = bool(exists("/.dockerenv") or exists("/run/.containerenv"))
        checks.append(ProbeCheck(
            "container_marker", "observed_insufficient" if container_marker else "unavailable", False,
            "检测到容器标记也不能证明该容器专为临时脚本创建，且具备只读挂载、无网络、无凭据与资源限制。"
            if container_marker else "未检测到容器标记；宿主直接执行更不具备隔离。",
        ))
        for name in ("bwrap", "unshare", "nsjail", "docker", "podman"):
            if name in {c.name.split(":")[-1] for c in checks}:
                continue
            present = bool(has_executable(name))
            checks.append(ProbeCheck(
                f"sandbox_cli:{name}", "unverified" if present else "unavailable", False,
                "命令行存在不等于本次调用已用经验证的只读挂载、断网、无凭据及进程树约束运行。" if present
                else "未发现该命令行入口。",
            ))
    # 这里没有 verified_backend 的实现。未来若接入真实后端，必须返回可复核的后端证明与清理结果。
    checks.append(ProbeCheck(
        "verified_isolation_backend", "unavailable", False,
        "本仓库未实现并验证满足全部隔离要求的临时脚本后端；按 ADR-033 §4 保守拒绝。",
    ))
    summary = (
        "未发现可验证的进程/OS隔离后端，拒绝执行任意临时脚本。普通 subprocess、临时工作目录、"
        "清空环境变量、超时或受限作业对象均不等于安全沙箱；注册分析程序仍可独立使用。"
    )
    return IsolationProbeReport(
        platform=system, checks=tuple(checks), requirements=REQUIRED_ISOLATION,
        verified_backend=None, can_run_temp_script=False, verdict="blocked",
        blocker_code=ISOLATION_BLOCKER_CODE, blocker_summary=summary, probed_at=_now_iso(),
    )


@dataclass(frozen=True)
class TempScriptRequest:
    """临时分析脚本请求。仅描述期望，不代表本环境允许执行。"""

    language: str
    script: str
    purpose: str
    input_refs: tuple[str, ...] = ()
    timeout_seconds: float = 5.0
    max_output_bytes: int = 32 * 1024
    max_memory_bytes: int = 64 * 1024 * 1024
    artifact_names: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.language != "python":
            raise ValueError("临时分析脚本首版仅声明 python 请求")
        if not isinstance(self.script, str) or not 1 <= len(self.script) <= 128 * 1024 or "\x00" in self.script:
            raise ValueError("script 须为 1 至 131072 字符且不含 NUL 的文本")
        if (
            not isinstance(self.purpose, str) or not 1 <= len(self.purpose.strip()) <= 240
            or _DISALLOWED_CONTROL.search(self.purpose)
        ):
            raise ValueError("purpose 须为 1 至 240 字公开说明")
        refs = tuple(self.input_refs)
        if len(refs) > 50 or any(not isinstance(ref, str) or not 1 <= len(ref) <= 200 or _DISALLOWED_CONTROL.search(ref) for ref in refs):
            raise ValueError("input_refs 须为至多 50 个非空短引用")
        object.__setattr__(self, "input_refs", refs)
        if isinstance(self.timeout_seconds, bool) or not isinstance(self.timeout_seconds, (int, float)) or not 0 < float(self.timeout_seconds) <= 30:
            raise ValueError("timeout_seconds 须在 (0, 30]")
        if type(self.max_output_bytes) is not int or not 1 <= self.max_output_bytes <= 1024 * 1024:
            raise ValueError("max_output_bytes 须在 1 至 1048576")
        if type(self.max_memory_bytes) is not int or not 1024 * 1024 <= self.max_memory_bytes <= 512 * 1024 * 1024:
            raise ValueError("max_memory_bytes 须在 1 MiB 至 512 MiB")
        names = tuple(self.artifact_names)
        if len(names) > 10 or any(not isinstance(name, str) or not _ARTIFACT_NAME_RE.fullmatch(name) for name in names) or len(set(names)) != len(names):
            raise ValueError("artifact_names 须为至多 10 个不重复安全文件名")
        object.__setattr__(self, "artifact_names", names)

    def script_digest(self) -> str:
        return sha256_text(self.script)

    def request_digest(self) -> str:
        # 请求签名覆盖脚本及约束，用于审计同一意图；持久化记录只保存签名和脚本哈希，不保存脚本文本。
        return sha256_text(canonical_json({
            "language": self.language, "script_sha256": self.script_digest(),
            "purpose": self.purpose, "input_refs": list(self.input_refs),
            "timeout_seconds": self.timeout_seconds, "max_output_bytes": self.max_output_bytes,
            "max_memory_bytes": self.max_memory_bytes, "artifact_names": list(self.artifact_names),
        }))


@dataclass(frozen=True)
class TempScriptDecision:
    allowed: bool
    status: str
    code: str
    message: str
    script_sha256: str | None
    script_chars: int
    request_digest: str | None
    report: IsolationProbeReport | None
    audit: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed, "status": self.status, "code": self.code,
            "message": self.message, "script_sha256": self.script_sha256,
            "script_chars": self.script_chars, "request_digest": self.request_digest,
            "probe": None if self.report is None else self.report.to_dict(),
            "audit": dict(self.audit),
        }


def execute_temp_script(
    request: TempScriptRequest | Mapping[str, Any],
    *,
    ledger: Any | None = None,
    probe: Callable[..., IsolationProbeReport] | None = None,
) -> TempScriptDecision:
    """临时脚本唯一入口：当前始终保守拒绝，不创建子进程、不写文件、不读取凭据。"""
    checked_at = _now_iso()
    report: IsolationProbeReport | None = None
    script_sha: str | None = None
    script_chars = 0
    request_digest: str | None = None
    try:
        if isinstance(request, Mapping):
            allowed_fields = {
                "language", "script", "purpose", "input_refs", "timeout_seconds",
                "max_output_bytes", "max_memory_bytes", "artifact_names",
            }
            if set(request) - allowed_fields:
                raise ValueError("请求含未声明字段")
            request = TempScriptRequest(**request)
        if not isinstance(request, TempScriptRequest):
            raise ValueError("请求必须为 TempScriptRequest 或声明字段的对象")
        script_sha = request.script_digest()
        script_chars = len(request.script)
        request_digest = request.request_digest()
    except (TypeError, ValueError) as exc:
        code = "invalid_request"
        message = f"临时脚本请求无效，未执行：{exc}"
        audit = {
            "schema": "w4.temp_script_decision.v1", "protocol_version": SCRIPT_PROTOCOL_VERSION,
            "kind": "temp_script", "status": "invalid_request", "allowed": False,
            "code": code, "message": message, "at": checked_at,
            "script_chars": script_chars, "script_sha256": script_sha,
        }
        if ledger is not None:
            ledger.append(audit)
        return TempScriptDecision(False, "invalid_request", code, message, script_sha, script_chars,
                                  request_digest, None, audit)

    report = (probe or probe_isolation)()
    # 仅 future 的已验证后端才可改变该分支；当前 probe_isolation 永远 can_run_temp_script=False。
    allowed = bool(report.can_run_temp_script and report.verified_backend)
    if not allowed:
        status, code = "blocked", ISOLATION_BLOCKER_CODE
        message = (
            "已拒绝临时脚本请求，未启动任何进程：" + report.blocker_summary
            + " 本次请求未运行；请改用注册分析程序，或等待具备可验证隔离后端的运行环境。"
        )
    else:  # pragma: no cover - 当前无已验证后端，刻意不提供宿主执行回退
        status, code = "blocked", ISOLATION_BLOCKER_CODE
        message = "探测报告声称可用，但本模块没有经过审查的隔离执行实现，仍拒绝执行。"
    audit = {
        "schema": "w4.temp_script_decision.v1", "protocol_version": SCRIPT_PROTOCOL_VERSION,
        "kind": "temp_script", "status": status, "allowed": False, "code": code,
        "message": message, "at": checked_at, "purpose": request.purpose,
        "input_refs": list(request.input_refs), "script_chars": script_chars,
        "script_sha256": script_sha, "request_digest": request_digest,
        "limits": {
            "timeout_seconds": request.timeout_seconds, "max_output_bytes": request.max_output_bytes,
            "max_memory_bytes": request.max_memory_bytes, "artifact_names": list(request.artifact_names),
        },
        "probe": {
            "platform": report.platform, "verdict": report.verdict,
            "verified_backend": report.verified_backend,
            "blocker_code": report.blocker_code, "blocker_summary": report.blocker_summary,
            "checks": [check.to_dict() for check in report.checks],
        },
        "executed": False, "child_process_started": False,
    }
    if ledger is not None:
        ledger.append(audit)
    return TempScriptDecision(False, "blocked", code, message, script_sha, script_chars,
                              request_digest, report, audit)
