"""Single-use receipts for model attempts in reviewed Studio tests. Do not persist request text."""

import time
import uuid

from .trace import usage_summary
from ..core import events
from ..storage import worklog


def measured_trial(
    client, world_path, owner, audience, *, claim=None, label=None, purpose="lab"
):
    def measured(request):
        nonlocal claim
        uid = claim or uuid.uuid4().hex
        claim = None
        meta = dict(
            purpose=purpose,
            audience=audience,
            provider=request.spec.name,
            model=request.spec.model_id,
        )
        if label:
            meta["reason"] = label(request.purpose)
        worklog.trial(world_path, owner, uid, "running", meta)
        start, status = time.monotonic(), "failed"
        stage = "主回复" if request.purpose == "reply" else "规划"
        events.emit(
            stage,
            meta.get("reason", "试查问题已准备，等待模型返回"),
            metrics={
                "模型": request.spec.model_id,
                "输入字数": sum(len(m["content"]) for m in request.messages),
            },
        )
        try:
            result = client.complete(request)
            usage = usage_summary(result.usage)
            meta["usage"] = {
                k: usage[k]
                for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                if type(usage.get(k)) is int and usage[k] >= 0
            }
            status = "completed"
            return result
        finally:
            meta["elapsed_ms"] = max(0, round((time.monotonic() - start) * 1000))
            events.emit(
                stage,
                meta.get("reason", "试查规划")
                + ("返回" if status == "completed" else "请求失败"),
                level="INFO" if status == "completed" else "ERROR",
                metrics={
                    "耗时": events.elapsed(start),
                    **(events.model_metrics(result) if status == "completed" else {}),
                },
            )
            worklog.trial(world_path, owner, uid, status, meta)

    return measured
