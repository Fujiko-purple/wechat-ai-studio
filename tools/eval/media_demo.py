"""Temporary synthetic UI fixture for media intake, stickers and tarot. No model calls."""

from contextlib import closing
from dataclasses import replace
from io import BytesIO
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools"), str(ROOT / "tests" / "runtime")]

from PIL import Image
from runtime_fixture import Fixture
from build_text_index import build
from wxbot_studio.admin.app import create_app, serve
from wxbot_studio.core.config import deep_merge
from wxbot_studio.ontology import media_assets
from wxbot_studio.runtime.games import service
from wxbot_studio.storage import db, schema_world


def picture(color):
    output = BytesIO()
    with Image.new("RGB", (480, 320), color) as image:
        image.save(output, format="PNG")
    return output.getvalue()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8897)
    args = parser.parse_args()
    os.environ.pop("STUDIO_EVAL_KEY", None)
    case = unittest.TestCase()
    try:
        fixture = Fixture(case)
        world = fixture.world
        account, room = fixture.target.account, fixture.target.room
        world.execute("UPDATE accounts SET display_name='媒体验收 · 虚构账号' WHERE scope_id=?", (account,))
        world.execute("UPDATE groups SET name='蓝灯演练群' WHERE scope_id=?", (room,))
        fixture.target = type(fixture.target).select(world, account, room)
        fixture.clock = int(time.time() * 1000)
        fixture.begin()
        fixture.add("plain-photo-demo", "[图片] 这张蓝色卡片仅供本地验收。", when=fixture.clock - 3000)
        fixture.add("plain-photo-later", "[图片] 文件稍后到达的演练记录。", when=fixture.clock - 2000)
        fixture.add("local-question-demo", "@示例助手 看看刚刚那张图片。", when=fixture.clock - 1000)
        fixture.poll()
        source = fixture.path.parent / "incoming-images"
        source.mkdir()
        blue, green, red = [picture(c) for c in ("#5351cd", "#2e8a70", "#d96f76")]
        (source / "photo.png").write_bytes(blue)
        messages = world.execute("SELECT msg_uid,sender_wxid,ts_ms FROM messages WHERE msg_type='image' ORDER BY ts_ms").fetchall()
        account_id, subject = world.execute("SELECT account_id,subject_wxid FROM accounts WHERE scope_id=?", (account,)).fetchone()
        manifest = dict(version=1, account_id=account_id, subject_wxid=subject, items=[
            dict(msg_uid=m[0], sender_wxid=m[1], ts_ms=m[2], group_id=fixture.target.group_key,
                 file="photo.png" if n == 0 else "later.png", sha256=hashlib.sha256(blue).hexdigest())
            for n, m in enumerate(messages)])
        (source / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        created = []
        for data, name, kind, block, tags in (
            (blue, "演练牌面 · 蓝色", "image", "self", ["演练"]),
            (green, "收到 · 绿色表情", "sticker", "self", ["收到", "开心"]),
            (red, "惊讶 · 群友收藏", "sticker", "group", ["惊讶"]),
        ):
            created.append(media_assets.add(world, account, data,
                dict(name=name, kind=kind, block=block, tags=tags, description="合成素材，仅用于本机界面验收。", enabled=True))["id"])
        settings = media_assets.preferences(world, account)[1]
        settings["images_enabled"] = True
        media_assets.save_preferences(world, account, 0, settings)
        fixture.world.close()
        index = Path(build(fixture.path.parent)["candidate"])
        cfg = replace(fixture.cfg, raw=deep_merge(fixture.cfg.raw, dict(
            paths=dict(index_db=str(index)), admin=dict(host="127.0.0.1", port=args.port),
            app=dict(name="Studio 本地界面演练", environment="test", timezone="Asia/Shanghai"),
            llm=dict(providers=[]), v3=dict(db_path=str(fixture.source_path)),
            media=dict(intake_roots={account_id: str(source)}, scan_interval_seconds=15))))
        for mode in ("practice", "runtime"):
            service.update(cfg, account, room, mode=mode, revision=0, now_ms=fixture.clock,
                config=dict(enabled=mode == "practice", features={"tarot": True}, inherit=False, expressive=False,
                    tarot_assets={str(n) + suffix: created[0] for n in range(22) for suffix in ("-up", "-rev")}))
        with closing(db.connect(fixture.path, readonly=True)) as checked:
            version = schema_world.applied_version(checked)
        print(json.dumps(dict(url=f"http://127.0.0.1:{args.port}/media?account={account}", account=account, room=room,
                              directory=str(fixture.path.parent), root=str(fixture.path.parent.parent),
                              source=str(source), model_calls=False, schema=version), ensure_ascii=False), flush=True)
        serve(create_app(cfg), host="127.0.0.1", port=args.port)
    finally:
        case.doCleanups()


if __name__ == "__main__":
    main()
