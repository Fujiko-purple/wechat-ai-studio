"""One image turn (two calls) and one tarot expression, bounded to three model requests."""

from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sys
import tempfile

from media_turn import AT, BudgetedCall, MODEL, _cfg, fixture
from wxbot_studio.context import media_context
from wxbot_studio.llm.providers import OpenAICompatClient, build_payload
from wxbot_studio.ontology import media_assets
from wxbot_studio.pipeline import game_reply
from wxbot_studio.pipeline.turn import TurnDeps, TurnRequest, run_turn
from wxbot_studio.runtime.games import cards


class ProbeCall(BudgetedCall):
    def __call__(self, request):
        if len(self.calls) >= 3:
            raise RuntimeError("The three-request experiment budget is exhausted")
        body = build_payload(request)
        parts = [part for message in body.get("messages", []) if isinstance(message.get("content"), list)
                 for part in message["content"] if isinstance(part, dict)]
        images = [part for part in parts if part.get("type") == "image_url"]
        # Image answers must be based on pixels; textual metadata cannot disclose the target.
        if request.images:
            text = "\n".join(
                message["content"] if isinstance(message.get("content"), str) else
                "\n".join(str(p.get("text", "")) for p in message.get("content", []) if isinstance(p, dict))
                for message in body.get("messages", [])
            )
            if (any(word in text for word in ("红", "蓝", "圆形", "圆圈"))
                    or re.search(r"\b(?:red|blue|circle)\b", text, re.I)):
                raise ValueError("Image answer leaked into the textual request")
        before = len(self.calls)
        try:
            return super().__call__(request)
        finally:
            if len(self.calls) > before:
                self.calls[-1].update(attached_images=len(request.images), wire_images=len(images),
                    local_image_payload=all(p["image_url"]["url"].startswith("data:image/") for p in images))


@contextmanager
def sample(kind):
    from PIL import Image, ImageDraw

    with tempfile.TemporaryDirectory(prefix="studio-image-game-") as folder, \
            closing(fixture.connect(Path(folder) / "world.db")) as world, \
            closing(fixture.connect(Path(folder) / "index.db")) as index:
        fixture.seed(world, index, [])
        world.execute("""INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)
            VALUES(2,'image-game-test','robot','小助手',1,?,?)""", (fixture.STAMP, fixture.STAMP))
        world.execute("""INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)
            VALUES(2,10,'active',1,?)""", (fixture.STAMP,))
        question = ("@小助手 请描述这张图的背景、中央图形和颜色。" if kind == "image"
                    else "@小助手 抽张塔罗，聊聊我最近做项目的状态。")
        message = dict(msg_uid=kind + "-trigger", account_scope_id=2, group_scope_id=10,
                       sender_wxid="synthetic-person", sender_name="小禾", content=question,
                       ts_ms=AT, msg_type="text", is_own=0)
        world.execute("""INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,content,ts_ms,created_at)
            VALUES(?,10,?,?,?,?,?)""", (message["msg_uid"], message["sender_wxid"], message["sender_name"],
                                      question, AT, fixture.STAMP))
        if kind == "image":
            image = Image.new("RGB", (512, 512), (0, 70, 230))
            ImageDraw.Draw(image).ellipse((128, 128, 384, 384), fill=(230, 25, 30))
            data = BytesIO()
            image.save(data, format="PNG")
            asset = media_assets.add(world, 2, data.getvalue(), dict(name="图像样本", tags=[], description="",
                enabled=True, kind="image", block="self"))
            media_assets.bind_message(world, 2, 10, message["msg_uid"], asset["id"])
            revision, value = media_assets.preferences(world, 2)
            media_assets.save_preferences(world, 2, revision, dict(value, images_enabled=True))
        for conn in (world, index):
            conn.commit()
            conn.execute("PRAGMA query_only=ON")
        yield world, index, message


def evaluate(call=None):
    reports = []
    with sample("image") as (world, index, message):
        images, report = media_context.prepare(world, 2, 10, message, vision=True)
        if len(images) != 1 or report["status"] != "ready":
            raise ValueError("Image fixture is not attached")
        if call is None:
            reports.append(dict(case="image", fixture="ready", attached_images=1, requests=0))
        else:
            start = len(call.calls)
            result = run_turn(TurnRequest(message=message, now_ms=AT), deps=TurnDeps(
                world=world, index=index, cfg=_cfg(), account_scope_id=2, call=call,
                persona="你是群聊助手，只按实际看到的图片客观描述，看不清时明确说明。简短回答。"))
            answer = result.reply.text if result.reply else ""
            requests = call.calls[start:]
            checks = dict(background_blue="蓝" in answer, center_red="红" in answer,
                          center_circle=any(word in answer for word in ("圆形", "圆圈", "圆盘")))
            complete = (result.status == "replied" and [r["stage"] for r in requests] == ["router", "reply"]
                        and requests[-1]["wire_images"] == 1 and requests[-1]["attached_images"] == 1)
            reports.append(dict(case="image", status=result.status, reason=result.reason_code, requests=requests,
                matched=bool(complete and all(checks.values())), checks=checks, answer=answer[:240],
                trace_has_image_bytes="base64," in result.trace.to_json() if result.trace else False))
    with sample("tarot") as (world, index, message):
        card = cards.draw_tarot(17)
        fixed = "抽到 " + card["name"] + ("（逆位）" if card["reversed"] else "（正位）") + "。" + card["meaning"]
        outcome = dict(kind="tarot", text=fixed, scene=dict(kind="tarot", facts=card, allow_polish=True))
        if call is None:
            reports.append(dict(case="tarot", fixture="ready", requests=0))
        elif len(call.calls) < 3:
            start = len(call.calls)
            result = game_reply.render(message, outcome, TurnDeps(world=world, index=index, cfg=_cfg(),
                account_scope_id=2, call=call,
                persona="你是温和又有点俏皮的群友小助手。用自然口吻聊牌义，提醒这只是娱乐。"), AT)
            answer = result.reply.text if result.reply else ""
            requests = call.calls[start:]
            preserved = answer.startswith(fixed + "\n\n")
            added = answer[len(fixed):].strip() if preserved else ""
            reports.append(dict(case="tarot", status=result.status, polish=result.notes.get("polish"),
                fixed_result=fixed, preserved=preserved, expression=added[:300], requests=requests,
                matched=bool(result.status == "replied" and result.notes.get("polish") == "ready"
                             and preserved and added and len(requests) == 1 and requests[0]["stage"] == "reply")))
        else:
            reports.append(dict(case="tarot", status="budget_exhausted", matched=False))
    for report in reports:
        print(json.dumps(report, ensure_ascii=False), flush=True)
    return reports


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
        evaluate()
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
        call = ProbeCall(client)
        reports = evaluate(call)
        print(json.dumps(dict(model=MODEL, requests=len(call.calls),
                              passed=sum(bool(row.get("matched")) for row in reports)), ensure_ascii=False))
    return 0 if all(row.get("matched") for row in reports) else 1


if __name__ == "__main__":
    raise SystemExit(main())
