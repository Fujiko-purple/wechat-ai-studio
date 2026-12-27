"""R5 · curator.agent.run 的人工触发只读程序接口（run_program）。

只接 agent.run -> _execute -> _dispatch_tool 的 run_program 分支；复用 program_inputs、
program_dispatch.run_registered、ProgramReceiptStore 工作库分区。仅人工触发、账号与
当前群授权可核、world 连接为真实磁盘临时库时可用；不扩展其他工具。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
from pathlib import Path
import re

from ..ontology.draft_policy import digest
from . import activity, manifest, reorg_tools, tools_read
from .program_dispatch import ProgramDispatchError, run_registered
from .program_inputs import ALLOWED_PROGRAMS, ProgramInputError, REQUEST_FIELDS, prepare_program_call
from .program_ledger import ProgramReceiptStore, ReceiptError
from .programs import sha256_text
from .workspace import binding

TOOL_NAME = "run_program"
MAX_AGENT_LABELS = 50
READ_TOO_LARGE_NOTICE = (
    "read_messages 返回值超过本次结果展示上限，未登记任何程序引用标签；"
    "请缩小请求（减少 msg_uids 或降低 max_chars）后重新读取。"
)
DISABLED_MESSAGE = "run_program 仅在人工触发且账号与当前群授权可核实时可用。"
AUTH_ABORT_CODE = "authorization_revoked"
AUTH_ABORT_MESSAGE = "authorization_revoked：授权、绑定或原材料版本重验未通过，本次运行已安全中止。"
REORG_NOT_AVAILABLE_CODE = "reorg_not_available"
REORG_DISABLED_MESSAGE = "propose_reorganization 仅在人工触发、账号与当前群授权可核且服务端提供只读索引时可用。"
REORG_AUTH_MESSAGE = "authorization_revoked：授权、绑定、任务状态或已读对象版本重验未通过，本次运行已安全中止。"
_LABEL_RE = re.compile(r"m[1-9][0-9]{0,2}")
_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")
_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,79}")
_OP_KEY_RE = re.compile(
    r"[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*@\d+\.\d+\.\d+:sha256:[0-9a-f]{64}"
)
_STATES = frozenset({"completed", "failed", "cancelled", "revoked", "running"})

TOOL_SPECS = (
    {
        "name": TOOL_NAME,
        "description": (
            "仅人工触发可用：对同一次运行成功 read_messages 返回、带 program_ref 标签且本群/本题时间窗内的可见文本"
            "执行只读内置程序；refs 只填 mN 标签，不可传 uid/正文/路径/任务身份。"
        ),
        "parameters": {
            "program": {"type": "string", "required": True},
            "version": {"type": "string", "required": True},
            "purpose": {"type": "string", "required": True},
            "refs": {"type": "array", "required": True},
            "params": {"type": "object", "required": False},
        },
    },
)


def _safe_code(code, default="program_error"):
    return code if isinstance(code, str) and _CODE_RE.fullmatch(code) else default


def _safe_program(value):
    return value if isinstance(value, str) and value in ALLOWED_PROGRAMS else "invalid"


def _safe_version(value):
    return value if isinstance(value, str) and _VERSION_RE.fullmatch(value) else "invalid"


def _safe_refs(value):
    if not isinstance(value, (list, tuple)):
        return []
    refs = []
    for item in value:
        if isinstance(item, str) and _LABEL_RE.fullmatch(item) and item not in refs:
            refs.append(item)
        if len(refs) >= MAX_AGENT_LABELS:
            break
    return refs


def summarize_arguments(arguments) -> str:
    """固定安全日志投影：不回显任意键名、program/purpose/params 原值。"""
    if not isinstance(arguments, Mapping):
        return "run_program arguments=invalid"
    purpose = arguments.get("purpose")
    params = arguments.get("params")
    extra = sum(1 for key in arguments if key not in REQUEST_FIELDS)
    summary = {
        "tool": TOOL_NAME,
        "program": _safe_program(arguments.get("program")),
        "version": _safe_version(arguments.get("version")),
        "refs": _safe_refs(arguments.get("refs")),
        "purpose_chars": len(purpose) if isinstance(purpose, str) else 0,
        "params_count": len(params) if isinstance(params, Mapping) else 0,
        "extra_fields": extra,
    }
    return json.dumps(summary, ensure_ascii=False, sort_keys=True)


def summarize_result(result) -> str:
    """固定安全结果摘要：不转储 output、purpose、params、uid、路径或消息正文。"""
    if not isinstance(result, Mapping):
        return "run_program ok=False code=invalid_result"
    if result.get("ok") is not True:
        return "run_program ok=False code=" + _safe_code(result.get("code"))
    data = result.get("data") if isinstance(result.get("data"), Mapping) else {}
    raw_status = data.get("status")
    status = raw_status if isinstance(raw_status, str) and raw_status in _STATES else "unknown"
    artifacts = data.get("artifacts")
    op_key = data.get("op_key")
    summary = {
        "tool": TOOL_NAME,
        "ok": True,
        "status": status,
        "program": _safe_program(data.get("program")),
        "version": _safe_version(data.get("version")),
        "attempt": data.get("attempt") if type(data.get("attempt")) is int else None,
        "op_key": op_key if isinstance(op_key, str) and _OP_KEY_RE.fullmatch(op_key) else None,
        "reused": data.get("reused") is True,
        "artifacts": len(artifacts) if isinstance(artifacts, list) else 0,
        "output_present": data.get("output") is not None,
    }
    return json.dumps(summary, ensure_ascii=False, sort_keys=True)


def world_path_from_conn(conn):
    """仅接受真实磁盘 main DB；内存或未知连接返回 None。"""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except Exception:
        return None
    for row in rows:
        try:
            if row["name"] != "main":
                continue
            file = row["file"]
        except Exception:
            continue
        if not isinstance(file, str) or not file or file == ":memory:":
            return None
        path = Path(file)
        return path if path.is_file() else None
    return None


def job_id_for_run(run_id) -> str:
    raw = str(run_id)
    candidate = "agent:" + raw
    if (
        1 <= len(candidate) <= 80 and candidate.strip() == candidate
        and all(ord(ch) >= 32 and ord(ch) != 127 for ch in candidate)
    ):
        return candidate
    return "agent:" + digest(raw)[:64]


@dataclass(frozen=True)
class _Record:
    ref: str
    uid: str
    text: str
    content_sha256: str
    stamp: str
    truncated_chars: bool
    char_count: int
    max_chars: int
    version: str
    material: dict

def _count(value):
    return len(value) if isinstance(value, (list, tuple)) else 0


def _safe_int_counts(raw):
    if not isinstance(raw, Mapping):
        return None
    out = {}
    for key, value in sorted(raw.items(), key=lambda item: str(item[0])):
        if isinstance(key, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", key) and type(value) is int and value >= 0:
            out[key] = int(value)
    return out


def summarize_reorg_arguments(arguments):
    if not isinstance(arguments, Mapping):
        return "arguments=invalid"
    dest = arguments.get("destinations") if isinstance(arguments.get("destinations"), Mapping) else {}
    merge = arguments.get("merge") if isinstance(arguments.get("merge"), Mapping) else {}
    fields = dest.get("fields") if isinstance(dest.get("fields"), Mapping) else {}
    title = arguments.get("title")
    rationale = arguments.get("rationale")
    allowed = {"title", "rationale", "merge", "destinations", "questions"}
    out = {
        "keys": sorted(str(k) for k in arguments if isinstance(k, str) and k in allowed),
        "extra_keys": sum(1 for k in arguments if k not in allowed),
        "title_chars": len(title) if isinstance(title, str) else None,
        "rationale_chars": len(rationale) if isinstance(rationale, str) else None,
        "merge_keys": sorted(str(k) for k in merge if k in {"retain", "absorb"}),
        "fields": len(fields),
        "sources": _count(dest.get("sources")),
        "aliases": _count(dest.get("aliases")),
        "links": _count(dest.get("links")),
        "questions": _count(arguments.get("questions")),
    }
    return json.dumps(out, ensure_ascii=False, sort_keys=True)


def summarize_reorg_result(result):
    if not isinstance(result, Mapping):
        return "result=invalid"
    if result.get("ok") is not True:
        return json.dumps({"ok": False, "code": _safe_code(result.get("code"), "tool_error")}, ensure_ascii=False)
    data = result.get("data") if isinstance(result.get("data"), Mapping) else {}
    trial = data.get("trial") if isinstance(data.get("trial"), Mapping) else {}
    status = _safe_code(trial.get("status"), "unknown")
    passed_raw = trial.get("passed")
    reason_raw = trial.get("reason_code")
    count_raw = trial.get("question_count")
    out = {
        "ok": True,
        "created": data.get("created") is True,
        "draft_status": "draft" if data.get("status") == "draft" else "invalid",
        "summary": _safe_int_counts(data.get("summary")),
        "trial": {
            "status": status,
            "executed": trial.get("executed") is True,
            "passed": passed_raw if type(passed_raw) is bool else None,
            "reason_code": _safe_code(reason_raw, "unknown") if reason_raw is not None else None,
            "summary": _safe_int_counts(trial.get("summary")),
            "question_count": int(count_raw) if type(count_raw) is int and count_raw >= 0 else 0,
        },
    }
    return json.dumps(out, ensure_ascii=False, sort_keys=True)


def summarize_object_detail_arguments(arguments):
    if not isinstance(arguments, Mapping):
        return "arguments=invalid"
    oid = arguments.get("object_id")
    out = {"object_id": oid if type(oid) is int and oid > 0 else "invalid",
           "argument_count": len(arguments)}
    return json.dumps(out, ensure_ascii=False, sort_keys=True)


def summarize_object_detail_result(result):
    if not isinstance(result, Mapping):
        return "result=invalid"
    if result.get("ok") is not True:
        return json.dumps({"ok": False, "code": _safe_code(result.get("code"), "tool_error")}, ensure_ascii=False)
    data = result.get("data") if isinstance(result.get("data"), Mapping) else {}
    obj = data.get("object") if isinstance(data.get("object"), Mapping) else {}
    fields = data.get("fields") if isinstance(data.get("fields"), Mapping) else {}
    oid = obj.get("id")
    version = obj.get("version")
    status = obj.get("status")
    kind = obj.get("object_type")
    out = {
        "ok": True,
        "object_id": oid if type(oid) is int and oid > 0 else None,
        "object_type": kind if isinstance(kind, str) and re.fullmatch(r"[a-z_]{1,32}", kind) else "unknown",
        "status": status if status in ("active", "archived") else "unknown",
        "version": version if type(version) is int and version > 0 else None,
        "truncated": result.get("truncated") is True,
        "truncated_chars": data.get("truncated_chars") is True,
        "fields_count": len(fields),
    }
    return json.dumps(out, ensure_ascii=False, sort_keys=True)


class ProgramSession:
    """Run-scoped server binding / read_messages-derived materials / recheck closure."""

    def __init__(self, conn, *, available: bool, scope_set=None, bucket="", job_id="",
                 run_id="", group_scope_id=0, start_ms=None, end_ms=None,
                 world_path=None, store=None, index=None):
        self.conn = conn
        self.available = bool(available)
        self.scope_set = scope_set
        self.bucket = bucket
        self.job_id = job_id
        self.run_id = run_id
        self.group_scope_id = int(group_scope_id or 0)
        self.start_ms = start_ms
        self.end_ms = end_ms
        self.world_path = world_path
        self.store = store
        self.index = index
        self.object_versions = {}
        self.materials = {}
        self._records = {}
        self._by_uid = {}

    @property
    def reorg_available(self) -> bool:
        return bool(self.available and self.index is not None
                    and callable(getattr(self.index, "backup", None)))

    @classmethod
    def for_run(cls, conn, *, scope_set, trigger, group_scope_id, time_range, run_id, index=None):
        def disabled():
            return cls(conn, available=False)

        if trigger != "manual":
            return disabled()
        account = getattr(scope_set, "account_scope_id", None)
        group = getattr(scope_set, "group_scope_id", None)
        global_id = getattr(scope_set, "global_scope_id", None)
        if (
            type(account) is not int or type(group) is not int or type(global_id) is not int
            or type(group_scope_id) is not int or group_scope_id != group
            or not 1 <= account < 2**63 or not 1 <= group < 2**63
        ):
            return disabled()
        if not isinstance(time_range, (tuple, list)) or len(time_range) != 2:
            return disabled()
        start_ms, end_ms = time_range
        if start_ms is not None and type(start_ms) is not int:
            return disabled()
        if end_ms is not None and type(end_ms) is not int:
            return disabled()
        if start_ms is not None and end_ms is not None and start_ms > end_ms:
            return disabled()
        world_path = world_path_from_conn(conn)
        if world_path is None:
            return disabled()
        try:
            resolved = manifest.authorize(conn, account, group)
            if resolved != scope_set:
                return disabled()
            bucket = binding(conn, resolved)
            store = ProgramReceiptStore(world_path)
        except Exception:
            return disabled()
        return cls(
            conn, available=True, scope_set=resolved, bucket=bucket,
            job_id=job_id_for_run(run_id), run_id=str(run_id),
            group_scope_id=group, start_ms=start_ms, end_ms=end_ms,
            world_path=world_path, store=store, index=index,
        )

    def _in_window(self, ts_ms) -> bool:
        if type(ts_ms) is not int:
            return False
        if self.start_ms is not None and ts_ms < self.start_ms:
            return False
        if self.end_ms is not None and ts_ms > self.end_ms:
            return False
        return True

    def _metadata(self, ref, uid, stamp, max_chars, content_sha256, truncated_chars, char_count):
        return {
            "scope": self.bucket,
            "group": self.group_scope_id,
            "ref": ref,
            "uid": uid,
            "stamp": stamp,
            "max_chars": max_chars,
            "content_sha256": content_sha256,
            "truncated_chars": bool(truncated_chars),
            "char_count": char_count,
        }

    def _record_unchanged(self, record: _Record) -> bool:
        if not self.available:
            return False
        try:
            row = manifest.source(self.conn, self.group_scope_id, record.uid)
            if row is None:
                return False
            ts_ms = int(row["ts_ms"])
            if not self._in_window(ts_ms):
                return False
            expected_text, cut = tools_read._truncate(row["content"], record.max_chars)
            raw_content = str(row["content"] or "")
            stamp = manifest.source_stamp(row)
        except Exception:
            return False
        if (
            expected_text != record.text
            or bool(cut) != record.truncated_chars
            or len(raw_content) != record.char_count
            or stamp != record.stamp
        ):
            return False
        metadata = self._metadata(
            record.ref, record.uid, stamp, record.max_chars,
            record.content_sha256, record.truncated_chars, record.char_count,
        )
        return digest(metadata)[:40] == record.version

    def _current_bound(self) -> bool:
        """当前手工运行与账号/群绑定仍完整有效；未授权/未绑定一律 False，不猜测可用。"""
        if not self.available:
            return False
        try:
            run_row = self.conn.execute(
                "SELECT trigger, status, scope_id FROM curator_runs WHERE run_id=?",
                (self.run_id,),
            ).fetchone()
            if (
                run_row is None or run_row["trigger"] != "manual"
                or run_row["status"] != "running"
                or int(run_row["scope_id"]) != self.group_scope_id
            ):
                return False
            current = manifest.authorize(
                self.conn, self.scope_set.account_scope_id, self.scope_set.group_scope_id
            )
            if current != self.scope_set:
                return False
            return binding(self.conn, current) == self.bucket
        except Exception:
            return False

    def ready_before_model(self) -> bool:
        """每次模型调用前核对当前授权/绑定及本会话已绑定的全部原材料版本。"""
        if not self.available or not self._current_bound():
            return False
        return all(self._record_unchanged(record) for record in self._records.values())

    def _match_message(self, msg, max_chars, pending):
        uid = msg.get("msg_uid")
        group = msg.get("group_scope_id")
        ts_ms = msg.get("ts_ms")
        content = msg.get("content")
        if not (
            isinstance(uid, str) and 1 <= len(uid) <= 200
            and type(group) is int and group == self.group_scope_id
            and self._in_window(ts_ms) and isinstance(content, str)
        ):
            return None
        if uid in self._by_uid:
            record = self._by_uid[uid]
            if (
                content == record.text
                and bool(msg.get("truncated_chars")) == record.truncated_chars
                and msg.get("char_count") == record.char_count
                and self._record_unchanged(record)
            ):
                return record
            return None
        if uid in pending["by_uid"]:
            record = pending["by_uid"][uid]
            if (
                content == record.text
                and bool(msg.get("truncated_chars")) == record.truncated_chars
                and msg.get("char_count") == record.char_count
            ):
                return record
            return None
        if len(self._records) + len(pending["records"]) >= MAX_AGENT_LABELS:
            return None
        if "\x00" in content:
            return None
        try:
            row = manifest.source(self.conn, self.group_scope_id, uid)
        except Exception:
            return None
        if row is None:
            return None
        try:
            if int(row["group_scope_id"]) != self.group_scope_id or int(row["ts_ms"]) != ts_ms:
                return None
            expected_text, cut = tools_read._truncate(row["content"], max_chars)
            raw_content = str(row["content"] or "")
            stamp = manifest.source_stamp(row)
        except Exception:
            return None
        if (
            expected_text != content
            or bool(msg.get("truncated_chars")) != bool(cut)
            or msg.get("char_count") != len(raw_content)
        ):
            return None
        content_sha = sha256_text(content)
        ref = "m" + str(len(self._records) + len(pending["records"]) + 1)
        metadata = self._metadata(
            ref, uid, stamp, max_chars, content_sha, bool(cut), len(raw_content),
        )
        version = digest(metadata)[:40]
        material = {
            "type": "message_piece", "version": version,
            "content_sha256": content_sha, "text": content,
        }
        return _Record(
            ref=ref, uid=uid, text=content, content_sha256=content_sha, stamp=stamp,
            truncated_chars=bool(cut), char_count=len(raw_content), max_chars=max_chars,
            version=version, material=material,
        )


    def _notice_result(self, result):
        noticed = dict(result)
        noticed["agent_program_notice"] = READ_TOO_LARGE_NOTICE
        return noticed

    def observe_read_messages(self, result, *, fits):
        """登记标签前先验证最终模型 payload 完整容纳，且文本按同一规则来自当前原消息。

        只有 fits(带标签候选 response) 为真才提交新标签/材料；否则整次保守不登记，
        仅给固定中文提示。绝不通过前置 refs 分析模型实际未完整看到的内容。
        """
        if not self.available or not isinstance(result, Mapping) or result.get("ok") is not True:
            return result
        data = result.get("data")
        if not isinstance(data, Mapping):
            return result
        messages = data.get("messages")
        max_chars = data.get("max_chars")
        if (
            not isinstance(messages, list)
            or type(max_chars) is not int
            or not 1 <= max_chars <= tools_read.MAX_MAX_CHARS
        ):
            return result
        pending = {"records": [], "by_uid": {}}
        new_messages = []
        entries = []
        for raw_message in messages:
            if not isinstance(raw_message, Mapping):
                new_messages.append(raw_message)
                continue
            record = self._match_message(raw_message, max_chars, pending)
            if record is None:
                new_messages.append(raw_message)
                continue
            copied = dict(raw_message)
            copied["program_ref"] = record.ref
            new_messages.append(copied)
            entries.append({
                "ref": record.ref, "msg_uid": record.uid,
                "truncated_chars": record.truncated_chars,
            })
            if record.uid not in self._by_uid and record.uid not in pending["by_uid"]:
                pending["records"].append(record)
                pending["by_uid"][record.uid] = record
        if not entries:
            if not fits(result):
                return self._notice_result(result)
            return result
        candidate = dict(result)
        new_data = dict(data)
        new_data["messages"] = new_messages
        candidate["data"] = new_data
        candidate["agent_program_refs"] = entries
        if not fits(candidate):
            return self._notice_result(result)
        for record in pending["records"]:
            self._records[record.ref] = record
            self._by_uid[record.uid] = record
            self.materials[record.ref] = record.material
        return candidate

    def observe_get_object_detail(self, result, *, fits):
        """登记同 run 成功且完整展示的 get_object_detail 对象版本；只记 id/version。"""
        if not self.available or not isinstance(result, Mapping):
            return result
        try:
            if not self._current_bound():
                return self._error(AUTH_ABORT_CODE, REORG_AUTH_MESSAGE)
            if result.get("ok") is not True:
                return result
            if fits(result) is not True:
                return result
            data = result.get("data")
            if not isinstance(data, Mapping):
                return result
            if result.get("truncated") is not False or data.get("truncated_chars") is not False:
                return result
            for name in ("aliases", "sources", "links"):
                section = data.get(name)
                if not isinstance(section, Mapping) or section.get("truncated") is not False:
                    return result
            related = data.get("related")
            if isinstance(related, Mapping):
                for section in related.values():
                    if isinstance(section, Mapping) and section.get("truncated") is True:
                        return result
            obj = data.get("object")
            if not isinstance(obj, Mapping):
                return result
            oid, scope, version = obj.get("id"), obj.get("scope_id"), obj.get("version")
            if (type(oid) is not int or oid < 1 or type(scope) is not int
                    or scope != self.group_scope_id or type(version) is not int or version < 1
                    or obj.get("status") != "active"):
                return result
            row = self.conn.execute(
                "SELECT object_type,scope_id,status,version FROM objects WHERE id=?", (oid,)
            ).fetchone()
            if row is None:
                return result
            if (str(row["object_type"]) != str(obj.get("object_type"))
                    or int(row["scope_id"]) != scope or row["status"] != "active"
                    or int(row["version"]) != version):
                return result
            if not self._current_bound():
                return self._error(AUTH_ABORT_CODE, REORG_AUTH_MESSAGE)
            self.object_versions[int(oid)] = int(version)
            return result
        except Exception:
            return self._error(AUTH_ABORT_CODE, REORG_AUTH_MESSAGE)

    @staticmethod
    def _error(code, message):
        return {"ok": False, "code": code, "message": message}

    def run_reorg(self, arguments):
        if not self.reorg_available:
            return self._error(REORG_NOT_AVAILABLE_CODE, REORG_DISABLED_MESSAGE)
        if not self._current_bound():
            return self._error(AUTH_ABORT_CODE, REORG_AUTH_MESSAGE)

        def recheck():
            try:
                return self._current_bound()
            except Exception:
                return False

        try:
            result = reorg_tools.call_tool(
                self.conn, arguments, scope_set=self.scope_set, run_id=self.run_id,
                object_versions=dict(self.object_versions), index=self.index, recheck=recheck,
            )
        except Exception:
            return self._error("reorg_error", "重组工作稿请求暂不可处理。")
        if not isinstance(result, Mapping):
            return self._error("reorg_error", "重组工作稿请求暂不可处理。")
        if result.get("ok") is True:
            if not self._current_bound():
                return self._error(AUTH_ABORT_CODE, REORG_AUTH_MESSAGE)
            return result
        code = _safe_code(result.get("code"), "reorg_error")
        if code == "recheck_denied" or not self._current_bound():
            return self._error(AUTH_ABORT_CODE, REORG_AUTH_MESSAGE)
        message = result.get("message")
        if not isinstance(message, str) or len(message) > 300:
            message = "重组工作稿请求未通过核对。"
        return self._error(code, message)

    def run_program(self, arguments):
        if not self.available:
            return self._error("program_not_available", DISABLED_MESSAGE)
        if not isinstance(arguments, Mapping):
            return self._error("invalid_arguments", "程序请求必须是对象。")
        request = dict(arguments)
        if isinstance(request.get("purpose"), str):
            request["purpose"] = activity.safe_text(request["purpose"])
        try:
            prepared = prepare_program_call(self.materials, request)
        except ProgramInputError as exc:
            return self._error(
                _safe_code(exc.code, "invalid_arguments"), "程序请求未通过校验。"
            )
        except (TypeError, ValueError):
            return self._error("invalid_arguments", "程序请求未通过校验。")
        except Exception:
            return self._error("program_error", "程序请求暂不可处理。")
        try:
            selected = [self._records[ref] for ref in prepared.call.input_refs]
        except KeyError:
            return self._error("ref_not_visible", "引用不在本次运行可见标签内。")

        def recheck(context):
            try:
                if not isinstance(context, Mapping):
                    return False
                if context.get("bucket") != self.bucket or context.get("job") != self.job_id:
                    return False
                if (
                    context.get("op_key") != prepared.op_key
                    or context.get("input_sha256") != prepared.binding["input_sha256"]
                ):
                    return False
                if not self._current_bound():
                    return False
                return all(self._record_unchanged(record) for record in selected)
            except Exception:
                return False

        redacts = []
        for record in selected:
            if record.text and record.text not in redacts:
                redacts.append(record.text)
        try:
            outcome = run_registered(
                self.store, self.bucket, self.job_id, self.materials, request,
                recheck=recheck, redact_values=tuple(redacts),
            )
        except ProgramInputError as exc:
            return self._error(
                _safe_code(exc.code, "invalid_arguments"), "程序请求未通过校验。"
            )
        except ProgramDispatchError as exc:
            return self._error(_safe_code(exc.code, "program_error"), "程序请求暂不可执行。")
        except ReceiptError as exc:
            return self._error(_safe_code(exc.code, "receipt_error"), "程序回执存储暂不可用。")
        except Exception:
            return self._error("program_error", "程序执行失败。")
        if not isinstance(outcome, Mapping):
            return self._error("program_error", "程序执行失败。")
        if outcome.get("status") == "completed" and outcome.get("ok") is True:
            return {"ok": True, "data": dict(outcome), "truncated": False}
        status = outcome.get("status")
        if status == "revoked":
            return self._error("authorization_revoked", "授权、绑定或原材料版本重验未通过。")
        if status == "cancelled":
            code = _safe_code(outcome.get("error_code"), "cancelled")
            return self._error(code, "操作已取消。")
        if status == "running":
            return self._error("program_running", "操作正在执行中。")
        code = _safe_code(outcome.get("error_code"), "program_error")
        return self._error(code, "程序执行失败。")
