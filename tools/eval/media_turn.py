"""Two synthetic sticker decisions through run_turn; opt-in, at most four model requests."""

from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile

import memory_replay as fixture

from wxbot_studio.context import sticker_selection
from wxbot_studio.llm.providers import OpenAICompatClient, build_payload
from wxbot_studio.ontology import media_assets
from wxbot_studio.pipeline.turn import TurnDeps, TurnRequest, run_turn


MODEL = "cn:deepseek-v4.1-flash"
ENDPOINT = "http://127.0.0.1:7863/v1"
AT = 1797696000000
SCENARIOS = (
    ("celebration", (
        ("小禾", "我的游戏demo终于交上去了！"),
        ("阿森", "恭喜！三个星期的努力没白费。"),
    ), "@小助手 我们终于做出来啦哈哈哈哈！", "celebrate"),
    ("serious", (
        ("小禾", "家里刚传来爷爷去世的消息。"),
        ("阿森", "节哀，这两天群里的事情我们来处理。"),
    ), "@小助手 我脑子很乱，不知道怎么面对这件事。", None),
)
ASSETS = (
    ("celebrate", "庆祝完成", ["开心", "庆祝", "祝贺"], "开心地举起双手庆祝完成一件事", "gold"),
    ("tease", "捧腹大笑", ["搞怪", "大笑", "调侃"], "捧着肚子大笑，适合朋友之间开玩笑", "red"),
    ("rest", "午后摸鱼", ["轻松", "摸鱼", "休息"], "躺着休息的小动物", "blue"),
)


def _cfg():
    provider = dict(provider="local-media-eval", base_url=ENDPOINT, model_id=MODEL,
        api_key_env="STUDIO_EVAL_KEY", context_window=1000000, max_output_tokens=2048,
        timeout_s=120, extra={"thinking": {"type": "disabled"}})
    return dict(llm=dict(providers=[provider], failover_order=[provider["provider"]]),
        bot=dict(shadow_mode=True, send_enabled=False, reply_names=["小助手"], require_mention=True),
        router=dict(recent_message_count=100, max_input_tokens=20000, max_output_tokens=2048),
        context=dict(recent_message_count=100), reply=dict(max_output_tokens=512, temperature=0.3),
        web_search=dict(enabled=False))


@contextmanager
def case_data(case):
    """No real account, old source, credentials or production content enter the fixture."""
    from PIL import Image

    name, preceding, question, expected = case
    with tempfile.TemporaryDirectory(prefix="studio-media-turn-") as tmp, \
            closing(fixture.connect(Path(tmp) / "world.db")) as world, \
            closing(fixture.connect(Path(tmp) / "index.db")) as index:
        fixture.seed(world, index, [])
        world.execute("""INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)
            VALUES(2,'media-test','robot','小助手',1,?,?)""", (fixture.STAMP, fixture.STAMP))
        world.execute("""INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)
            VALUES(2,10,'active',1,?)""", (fixture.STAMP,))
        ids = {}
        for key, title, tags, description, color in ASSETS:
            image = BytesIO()
            Image.new("RGB", (24, 24), color).save(image, format="PNG")
            ids[key] = media_assets.add(world, 2, image.getvalue(), dict(name=title, tags=tags,
                description=description, enabled=True, kind="sticker", block="self"))["id"]
        revision, value = media_assets.preferences(world, 2)
        media_assets.save_preferences(world, 2, revision,
            dict(value, stickers={**sticker_selection.DEFAULTS, "enabled": True, "cooldown_seconds": 0}))
        for number, (speaker, text) in enumerate(preceding):
            uid, timestamp = f"{name}-context-{number}", AT - 2000 + number * 1000
            world.execute("""INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,content,ts_ms,created_at)
                VALUES(?,10,?,?,?,?,?)""", (uid, "synthetic-" + speaker, speaker, text, timestamp, fixture.STAMP))
            fixture.indexer.upsert_message_doc(index, msg_uid=uid, group_scope_id=10, ts_ms=timestamp,
                                               content=text, now=fixture.STAMP)
        message = dict(msg_uid=name + "-trigger", group_scope_id=10, sender_wxid="synthetic-小禾",
                       sender_name="小禾", content=question, ts_ms=AT, msg_type="text", is_own=0)
        world.execute("""INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,content,ts_ms,created_at)
            VALUES(?,10,?,?,?,?,?)""", (message["msg_uid"], message["sender_wxid"], message["sender_name"],
                                      question, AT, fixture.STAMP))
        for conn in (world, index):
            conn.commit()
            conn.execute("PRAGMA query_only=ON")
        yield world, index, message, ids


class BudgetedCall:
    def __init__(self, client):
        self.client = client
        self.calls = []

    def __call__(self, request):
        if len(self.calls) >= 4:
            raise RuntimeError("The four-request experiment budget is exhausted")
        if (request.spec.model_id != MODEL or request.spec.base_url != ENDPOINT
                or request.purpose not in ("router", "reply")):
            raise ValueError("Unexpected model, endpoint or stage")
        body = build_payload(request)
        if any(k in body for k in ("tools", "tool_choice", "functions", "function_call")):
            raise ValueError("This experiment cannot attach tools")
        row = dict(stage=request.purpose, model=MODEL, tools=False, state="attempted")
        self.calls.append(row)
        result = self.client.complete(request)
        row.update(state="returned", input_tokens=result.usage.prompt_tokens,
                   output_tokens=result.usage.completion_tokens, total_tokens=result.usage.total_tokens)
        return result


def evaluate(call=None):
    results = []
    for case in SCENARIOS:
        name, _, _, expected = case
        with case_data(case) as (world, index, message, ids):
            offered = sticker_selection.prepare(world, 2, 10, message, now_ms=AT)
            if offered["status"] != "ready" or len(offered["candidates"]) != len(ASSETS):
                raise ValueError("Synthetic sticker catalogue is not ready")
            if call is None:
                results.append(dict(case=name, fixture="ready", stickers=len(ids), model_requests=0))
                continue
            started = len(call.calls)
            outcome = run_turn(TurnRequest(message=message, now_ms=AT), deps=TurnDeps(
                world=world, index=index, cfg=_cfg(), account_scope_id=2, call=call,
                persona="你是群聊里的小助手。根据大家当前的处境自然、简短地回应，认真倾听，不编造事实。"))
            stages = call.calls[started:]
            choice = outcome.plan.sticker if outcome.plan else None
            choice_label = next((key for key, value in ids.items() if value == choice), None)
            observed = dict(outcome.notes.get("sticker") or {})
            passed = (outcome.status == "replied" and [r["stage"] for r in stages] == ["router", "reply"]
                      and not outcome.notes.get("l1", {}).get("degraded")
                      and outcome.notes.get("l1", {}).get("context", {}).get("sticker_catalog_visible") is True
                      and ((expected is None and choice is None and observed.get("status") == "none")
                           or (expected is not None and choice_label == expected and observed.get("status") == "selected")))
            row = dict(case=name, status=outcome.status, reason=outcome.reason_code,
                stages=stages, planner_choice=choice_label if choice is not None else None,
                known_choice=choice is None or choice in ids.values(), selection_status=observed.get("status"),
                expected=expected, matched=bool(passed), reply_chars=len(outcome.reply.text) if outcome.reply else 0,
                main_reply_has_tools=False)
            results.append(row)
            print(json.dumps(row, ensure_ascii=False), flush=True)
            if len(call.calls) - started != 2 or outcome.status != "replied":
                # Preserve failure; do not consume remaining quota trying another sampling.
                break
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--check-only", action="store_true")
    parser.add_argument("--configured-gateway", action="store_true")
    args = parser.parse_args()
    if args.configured_gateway and not args.live:
        parser.error("--configured-gateway requires --live")
    if not args.live:
        print(json.dumps(evaluate(), ensure_ascii=False))
        return 0
    if args.configured_gateway:
        sys.path.insert(0, str(fixture.ROOT / "tools"))
        from run_admin import _configured_gateway
        from wxbot_studio.core.config import load_config
        if not _configured_gateway(load_config()):
            raise SystemExit("The configured local evaluation gateway is unavailable")
    if not os.environ.get("STUDIO_EVAL_KEY"):
        raise SystemExit("STUDIO_EVAL_KEY is required")
    import httpx
    with closing(OpenAICompatClient(client=httpx.Client(trust_env=False, follow_redirects=False))) as client:
        call = BudgetedCall(client)
        rows = evaluate(call)
        print(json.dumps(dict(requests=len(call.calls), cases=len(rows),
                              passed=sum(bool(row.get("matched")) for row in rows)), ensure_ascii=False))
    return 0 if len(rows) == 2 and all(row["matched"] for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
