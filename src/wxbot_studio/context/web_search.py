"""L2 只读搜索边界。外部适配器只接收获准的公开查询词和超时。"""
from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from ..core import events
from ..search.candidate import RecallCandidate
from ..search.plan import SearchPlan
from ..search.public_providers import Chain


def search_public(plan: SearchPlan, *, group: int, config: Any, search: Any, guard=None, material=None):
    report = {"requested": plan.need_web, "calls": 0, "hits": 0, "results": {}}
    items = []
    if not plan.need_web:
        return items, report
    if not isinstance(config, Mapping) or config.get("enabled") is not True or not callable(search):
        report["status"] = "disabled"
        return items, report
    approved = config.get("approved_queries")
    allowed = approved.get(str(group), []) if isinstance(approved, Mapping) else []
    policy_mode = isinstance(config, Mapping) and config.get("mode") == "public_policy"
    limit = config.get("max_calls", 2)
    timeout = config.get("timeout_ms", 4000)
    chain=isinstance(search,Chain)
    if chain:
        report.update(provider_calls=0,cache_hits=0)
    ceiling=search.timeout_ms if chain else 30000
    if (not isinstance(allowed, (list, tuple)) or type(limit) is not int or not 1 <= limit <= 6
            or type(timeout) is not int or not 1 <= timeout <= ceiling):
        report["status"] = "invalid_config"
        return items, report
    if policy_mode and not callable(getattr(search, "authorize", None)):
        report["status"] = "invalid_config"
        return items, report

    outcomes = report["results"]
    cache = {}
    for need in plan.needs or ():
        if "web" not in need.sources:
            continue
        if guard:
            guard()
        query = need.public_query
        if policy_mode:
            if not query:
                outcomes[need.key] = "no_public_query"
                continue
            decision = search.authorize(query, material=material)
            if not decision.allowed:
                outcomes[need.key] = decision.status
                continue
            query = decision.query or query
        elif not query or query not in allowed:
            outcomes[need.key] = "not_approved"
            continue
        if query in cache:
            outcomes[need.key] = cache[query]
            continue
        if report["calls"] >= limit:
            outcomes[need.key] = "limit"
            continue
        report["calls"] += 1
        events.emit("公开搜索", "开始查询获准的公开资料", metrics={"第几次":report["calls"], "时限":f"{timeout} ms"})
        started = time.monotonic()
        batch = []
        # Chain handles provider/configuration failures itself. Task guards propagate unchanged.
        if chain:
            if policy_mode:
                rows = search(query, timeout_ms=timeout, guard=guard, material=material)
            else:
                rows = search(query, timeout_ms=timeout, guard=guard)
        try:
            # 传输层须实现硬超时，超时返回的内容也不采信。
            if not chain:
                rows = search(query, timeout_ms=timeout)
            if (time.monotonic() - started) * 1000 > timeout:
                raise TimeoutError()
            for row in rows[:3]:
                url = str(row.get("url") or "").strip()
                text = str(row.get("snippet") or "").strip()
                if not url.startswith(("https://", "http://")) or not text:
                    continue
                date = str(row.get("published") or "")[:32]
                title = str(row.get("title") or "")[:120]
                batch.append(RecallCandidate(
                    channel="web", scope_id=group, identity="web:" + url,
                    title=title, snippet=f"{date} {url} {text[:500]}",
                    provenance={"need_key": need.key, "url": url, "published": date,
                                "retrieved_ms": int(time.time() * 1000)}))
            items.extend(batch)
            status = "ok" if batch else "empty"
        except TimeoutError:
            status = "timeout"
        except Exception:
            status = "error"
        if guard:
            guard()
        report.setdefault("attempts", []).append({
            "status": status,
            "elapsed_ms": max(0, round((time.monotonic() - started) * 1000)),
            "hits": len(batch) if status == "ok" else 0,
        })
        if chain:
            attempt=report["attempts"][-1]
            latest=search.last
            vendors=latest.get("vendors",[])
            report["provider_calls"]+=len(vendors)
            attempt["vendors"]=vendors
            if status in ("empty","ok"):
                status=latest.get("status") or status
                attempt["status"]=status
                if status=="cache":
                    report["cache_hits"]+=1
            if policy_mode and hasattr(search, "diagnostic"):
                report["policy"] = search.diagnostic()
        events.emit("公开搜索", {"ok":"已取得网页资料","empty":"没有找到网页资料",
                    "error":"搜索请求失败","timeout":"搜索请求超时","cache":"复用本群的公开查询缓存",
                    "daily_limit":"本群今日查询额度已用完","changed":"授权或设置发生变化，停止搜索"}.get(status,"本轮未执行"),
                    level="ERROR" if status in ("timeout","error") else "INFO",
                    metrics={"命中":report["attempts"][-1]["hits"], "耗时":events.elapsed(started)})
        outcomes[need.key] = cache[query] = status
    report["hits"] = len(items)
    report["status"] = ("no_public_query" if not outcomes else
                        "ok" if all(v in ("ok","cache") for v in outcomes.values()) else "incomplete")
    return items, report
