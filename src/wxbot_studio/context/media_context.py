"""Prepare only explicitly linked account images from the current room."""

import base64

from ..ontology import media_assets
from ..storage import worklog
from ..access import image_payload


def prepare(world, account, room, message, *, vision=False, quoted_uids=()):
    if not worklog.exists(world, "media_assets"):
        return [], {"status": "unavailable", "selected": 0}
    worklog.identity(world, account, room)
    _, settings = media_assets.preferences(world, account)
    if not settings["images_enabled"]:
        return [], {"status": "disabled", "selected": 0}
    at = message.get("ts_ms", 0)
    sender = message.get("sender_wxid", "")
    current = message.get("msg_uid", "")
    refs = set(quoted_uids or ()) | {current}
    if not all(isinstance(s, str) for s in refs) or len(refs) > 12:
        raise media_assets.MediaError("图片引用范围无效。")
    anchor = world.execute("SELECT rowid FROM messages WHERE group_scope_id=? AND msg_uid=?", (room, current)).fetchone()
    params = [account, room, at, at, anchor[0] if anchor else -1, *refs, sender, at - settings["window_seconds"] * 1000]
    marks = ",".join("?" for _ in refs)
    rows = world.execute(f"""SELECT a.*,m.msg_uid,m.sender_name,m.ts_ms FROM media_message_refs r
        JOIN messages m ON m.msg_uid=r.msg_uid AND m.group_scope_id=r.group_scope_id
        JOIN media_assets a ON a.id=r.asset_id AND a.account_scope_id=r.account_scope_id
        WHERE r.account_scope_id=? AND r.group_scope_id=? AND (m.ts_ms<? OR (m.ts_ms=? AND m.rowid<=?))
          AND a.enabled=1 AND a.kind='image'
          AND (m.msg_uid IN ({marks}) OR (m.sender_wxid=? AND m.ts_ms>?))
        ORDER BY m.ts_ms DESC,m.rowid DESC,a.id LIMIT 100""", params).fetchall()
    rows = sorted(rows, key=lambda r: (0 if r["msg_uid"] == current else 1 if r["msg_uid"] in refs else 2,
                                      -r["ts_ms"], r["id"]))
    selected, seen = [], set()
    for row in rows:
        if row["digest"] not in seen:
            selected.append(row)
            seen.add(row["digest"])
        if len(selected) == settings["max_count"]:
            break
    if vision is not True:
        return [], {"status": "text_only", "selected": len(selected),
                    "note": "本轮模型未声明图片能力，当前只按文字回答。" if selected else ""}
    images, skipped = [], 0
    for row in selected:
        try:
            payload = image_payload.prepare(row["data"])
        except ValueError:
            skipped += 1
            continue
        images.append(dict(ref=row["id"], asset_id=row["id"], msg_uid=row["msg_uid"],
            width=payload["width"], height=payload["height"], first_frame=payload["first_frame"],
            url=f"data:{payload['mime']};base64," + base64.b64encode(payload["data"]).decode("ascii")))
    return images, dict(status="ready" if images else "empty", selected=len(images),
        skipped=skipped, first_frames=sum(bool(i["first_frame"]) for i in images),
        note="已附图片按本条、明确引用、提问者近期图片的顺序排列。" if images else "")
