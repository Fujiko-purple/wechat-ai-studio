"""从已授权知识整理出讨论线索。名称和片段只用来发现原话，不赋予作者身份或批准来源。"""

from __future__ import annotations

from ..core.message_text import visible as message_view

from collections import Counter, defaultdict
from hashlib import sha256
import unicodedata

from ..ontology import repo
from ..search.trie import Trie
from .evidence_tools import _FIELDS
from .manifest import Problem


def _compact(text):
    return unicodedata.normalize("NFKC", "".join(text.split()))


def _excerpts(text):
    """长文各处取样，逐段匹配，不拼接不同字段或不同消息。"""
    width = 32
    text = _compact(text)
    if len(text) < width:
        return
    count = min(16, len(text) // width)
    for i in range(count):
        offset = i * (len(text) - width) // max(1, count - 1)
        part = text[offset : offset + width]
        if len(set(part)) >= 9:
            yield part


class LocalReview:
    """在一个 SQLite 只读快照中生成可复算的核对清单，永不覆盖用户数据。"""

    def __init__(self, inv, *, target=None):
        self.inv = inv
        self.room = inv.scope.group_scope_id
        self.target = target
        self.objects = {
            oid: r
            for oid, r in inv.rows.items()
            if r["scope_id"] == self.room
            and (target is None or oid == target or r["parent"] == target)
        }
        if target is not None and (
            type(target) is not int or target not in self.objects
        ):
            raise Problem("当前群里没有这条可核对的知识。", 404)
        self.names = defaultdict(set)
        self.excerpts = defaultdict(set)
        self.copies = defaultdict(set)
        self.attached = defaultdict(set)
        self.lengths = {}
        for oid, item in self.objects.items():
            if item["kind"] == "member":
                continue  # 单群成员动态的权限另由工作稿管理。
            for name in [item["name"], *inv.aliases.get(oid, [])]:
                name = name.strip("《》 \r\n\t").casefold()
                if 2 <= len(name) <= 120 and not name.isdecimal():
                    self.names[name].add(oid)
            source = repo.get_object(inv.world, oid, scope_set=inv.scope)
            fields = [str(source.get(k) or "") for k in _FIELDS[item["kind"]]]
            self.lengths[oid] = sum(map(len, fields))
            for raw in fields:
                for span in _excerpts(raw):
                    self.excerpts[span].add(oid)
                compact = _compact(raw)
                if len(compact) >= 32:
                    self.copies[sha256(compact.encode()).digest()].add(oid)
        for oid, uid in inv.world.execute(
            """SELECT os.object_id,os.msg_uid FROM object_sources os JOIN messages m ON m.msg_uid=os.msg_uid
              JOIN objects o ON o.id=os.object_id WHERE m.group_scope_id=? AND o.scope_id=? AND o.status='active'""",
            (self.room, self.room),
        ):
            if oid in self.objects:
                self.attached[uid].add(oid)

        # 名称仅作浏览索引。正文忽略全半角等兼容形式与排版空白，不作为逐字引文。
        self.name_index = Trie(lower=False).build(
            (name, "name", i) for i, name in enumerate(self.names, 1)
        )
        self.text_index = Trie(lower=False).build(
            (text, "body", i) for i, text in enumerate(self.excerpts, 1)
        )

    def overview(self):
        children = Counter(r["parent"] for r in self.objects.values() if r["parent"])
        return dict(
            total=len(self.objects),
            directly_linked=len(set(self.objects).intersection(self.inv.direct)),
            aliases=sum(len(self.inv.aliases.get(i, [])) for i in self.objects),
            ambiguous_names=sum(len(ids) > 1 for ids in self.names.values()),
            same_fields=len(
                {tuple(sorted(ids)) for ids in self.copies.values() if len(ids) > 1}
            ),
            bodies=sum(1 for _ in self.excerpts),
            containers=len(children),
            children=sum(children.values()),
            by_kind=dict(Counter(v["kind"] for v in self.objects.values())),
            original_chars=sum(self.lengths.values()),
        )

    def match(self, uid, content):
        """Return object IDs and match reasons, not inferred provenance. Keep independent identical matches."""
        matches = {}
        view = message_view(content)
        content = view.text if view.spoken else ""
        if content and self.names:
            for hit in self.name_index.scan(content.casefold(), longest_only=False):
                for oid in self.names[hit.term]:
                    matches[oid] = "name"
        if len(content) >= 32 and self.excerpts:
            for hit in self.text_index.scan(_compact(content), longest_only=False):
                for oid in self.excerpts[hit.term]:
                    matches[oid] = "overlap"
        for oid in self.attached.get(uid, ()):
            matches[oid] = "linked"
        return matches

    def followups(self, subject, *, count=100):
        """在原顺序里找没有显式命中、但前面有线索的群友发言。线索只用于抽样，不用于标答案。"""
        if (
            self.target is None
            or type(count) is not int
            or count not in (24, 100, 150, 200)
        ):
            raise Problem("请指定本群知识和可用的群聊窗口。")
        from itertools import groupby

        stream = self.inv.world.execute(
            "SELECT ts_ms,msg_uid,sender_wxid,msg_type,content FROM messages "
            "WHERE group_scope_id=? ORDER BY ts_ms,rowid",
            (self.room,),
        )
        position = 0
        previous = None
        for at, rows in groupby(stream, key=lambda r: r[0]):
            latest = None
            # 当前整组毫秒都不能作为其中任何一条的前文。
            prior = previous if previous and position - previous[0] < count else None
            distance = position - prior[0] + 1 if prior else 0
            for stamp, uid, actor, kind, text in rows:
                position += 1
                mine = bool(subject and actor == subject)
                result = self.match(uid, text)
                if result:
                    latest = (position, stamp, mine)
                elif (
                    prior and not mine and kind == "text" and message_view(text).spoken
                ):
                    yield (
                        uid,
                        dict(distance=distance, elapsed=stamp - prior[1], bot=prior[2]),
                    )
            if latest:
                previous = latest
