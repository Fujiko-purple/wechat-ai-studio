"""Read-only, group-bound catalogue and source inventory for the manual workbench."""

from __future__ import annotations

from collections import Counter, defaultdict
import unicodedata

from ..ontology.draft_policy import digest
from .manifest import Problem, authorize
from .workspace import binding


def _key(value):
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


class Inventory:
    """A name is a lead, never sufficient evidence to merge two identities."""

    def __init__(self, world, scope):
        self.world = world
        self.scope = scope
        self.binding = binding(world, scope)
        ids = tuple(scope.readable_ids())
        room = scope.group_scope_id
        self.rows = {}
        for row in world.execute(
            """
            SELECT o.id,o.version,o.scope_id,o.object_type AS kind,
              COALESCE(e.canonical_name,k.term,w.title,ch.title,m.display_name,ep.topic_title,rec.title,'') AS name,
              ch.work_object_id AS parent, ch.order_no, COALESCE(e.domain,k.domain,'') AS domain,
              COALESCE(w.author_object_id, pw.author_object_id) AS author,
              COALESCE(e.entity_type,w.work_type,pw.work_type,'') AS category
            FROM objects o
            LEFT JOIN entities e ON o.id=e.object_id LEFT JOIN memes k ON o.id=k.object_id
            LEFT JOIN works w ON o.id=w.object_id LEFT JOIN members m ON o.id=m.object_id
            LEFT JOIN episodes ep ON o.id=ep.object_id LEFT JOIN chapters ch ON o.id=ch.object_id
            LEFT JOIN records rec ON o.id=rec.object_id AND rec.scope_id=o.scope_id
            LEFT JOIN works pw ON ch.work_object_id=pw.object_id
            LEFT JOIN objects parent ON parent.id=ch.work_object_id
            WHERE o.scope_id IN (?,?,?) AND o.status='active'
              AND (o.object_type!='chapter' OR (pw.object_id IS NOT NULL AND pw.scope_id=o.scope_id
                   AND parent.scope_id=o.scope_id AND parent.status='active'))
              AND (o.object_type!='episode' OR (ep.group_scope_id=? AND ep.group_scope_id=o.scope_id))
            ORDER BY o.id""",
            (*ids, room),
        ):
            self.rows[row["id"]] = dict(row)
        self.aliases = defaultdict(list)
        for oid, name in world.execute(
            "SELECT target_object_id,alias FROM aliases a JOIN objects o ON o.id=a.target_object_id "
            "WHERE a.scope_id IN (?,?,?) AND (a.scope_id=o.scope_id OR o.scope_id=?) ORDER BY a.id",
            (*ids, scope.global_scope_id),
        ):
            if oid in self.rows:
                self.aliases[oid].append(name)
        self.direct = {
            row[0]
            for row in world.execute(
                """
            SELECT DISTINCT os.object_id FROM object_sources os CROSS JOIN messages m ON os.msg_uid=m.msg_uid
            JOIN objects o ON o.id=os.object_id
            WHERE m.group_scope_id=? AND (o.scope_id!=? OR os.sharing_approved=1)""",
                (room, scope.global_scope_id),
            )
            if row[0] in self.rows
        }
        self.related = defaultdict(set)
        for oid, row in self.rows.items():
            if row["parent"] in self.rows:
                self.related[oid].add(row["parent"])
                self.related[row["parent"]].add(oid)
        for left, right in world.execute("SELECT src_object_id,dst_object_id FROM links"):
            if left in self.rows and right in self.rows:
                scopes = {self.rows[left]["scope_id"], self.rows[right]["scope_id"]}
                if len(scopes) == 1 or scope.global_scope_id in scopes:
                    self.related[left].add(right)
                    self.related[right].add(left)
        self.indirect = {
            oid
            for oid, neighbors in self.related.items()
            if oid not in self.direct and not neighbors.isdisjoint(self.direct)
        }

    def verified(self):
        """Recheck the bound identity and admitted catalogue before serving a bulk read."""
        scope = authorize(self.world, self.scope.account_scope_id, self.scope.group_scope_id)
        current = Inventory(self.world, scope)
        if scope != self.scope or current.binding != self.binding:
            raise Problem("账号或群的身份已变化，请重新核对。", 403)
        if self.signature() != current.signature():
            raise Problem("知识目录发生变化，请重新预览。", 409)
        return current

    def signature(self):
        return digest([list(self.rows.values()), dict(self.aliases)])

    def outline(self):
        kinds = Counter(r["kind"] for r in self.rows.values())
        domains = Counter(r["domain"] for r in self.rows.values() if r["domain"])
        categories = Counter(r["category"] for r in self.rows.values() if r["category"])
        return dict(total=len(self.rows), kinds=dict(kinds), domains=domains.most_common(24),
                    categories=categories.most_common(24))

    def item(self, oid):
        if type(oid) is not int or oid not in self.rows:
            raise Problem("所选知识已归档或不属于当前群的可见范围。", 404)
        r = self.rows[oid]
        book = self.rows.get(r["parent"], {}).get("name", "")
        author = self.rows.get(r["author"], {}).get("name", "")
        return dict(
            id=oid,
            kind=r["kind"],
            name=r["name"][:150],
            domain=r["domain"][:80],
            version=r["version"],
            book=book[:100],
            author=author[:80],
            order=r["order_no"],
            aliases=[s[:60] for s in self.aliases.get(oid, [])[:8]],
            local=r["scope_id"] == self.scope.group_scope_id,
            source="本群原话" if oid in self.direct else "关联线索" if oid in self.indirect else "待核对",
        )

    def inspect(self, oid):
        row = self.item(oid)
        room = self.scope.group_scope_id
        # Only short extracts of authorised knowledge. Shared member profiles never grant
        # access to another group's activity, chat history or private identity.
        queries = {
            "entity": "SELECT entity_type,summary,detail FROM entities WHERE object_id=?",
            "meme": "SELECT meaning,usage_context,origin_summary FROM memes WHERE object_id=?",
            "work": "SELECT overview,worldview_summary,work_type FROM works WHERE object_id=?",
            "chapter": "SELECT chapter_summary,content FROM chapters WHERE object_id=?",
            "episode": "SELECT summary FROM episodes WHERE object_id=? AND group_scope_id=?",
            "member": """SELECT group_profile_summary,recent_status,group_nickname FROM group_members
                          WHERE member_object_id=? AND group_scope_id=? AND active=1""",
            "record": "SELECT summary,values_json FROM records WHERE object_id=?",
        }
        kind = row["kind"]
        args = (oid, room) if kind in ("episode", "member") else (oid,)
        values = self.world.execute(queries[kind], args).fetchone()
        row["fields"] = {k: str(v or "")[:1000] for k, v in dict(values or {}).items()}
        row["truncated"] = any(len(str(v or "")) > 1000 for v in dict(values or {}).values())
        row["related"] = [self.item(key)["name"] for key in sorted(self.related[oid])[:8]]
        return row

    def search(self, query):
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 100:
            raise Problem("查找知识需要 1 到 100 字的名称")
        key = _key(query)
        scored = []
        for oid, r in self.rows.items():
            names = [_key(s) for s in [r["name"], *self.aliases.get(oid, [])] if s]
            if any(key in name for name in names):
                scored.append((key not in names, r["scope_id"] != self.scope.group_scope_id, oid))
        return [self.item(oid) for _, _, oid in sorted(scored)[:10]]

    def reconcile(self, obj=None):
        rows = [self.item(obj)] if obj else []
        records = [r for r in self.rows.values() if r["scope_id"] == self.scope.group_scope_id]
        direct = sum(r["id"] in self.direct for r in records)
        indirect = sum(r["id"] in self.indirect for r in records)
        groups = defaultdict(list)
        for r in records:
            if r["name"].strip():
                groups[(r["kind"], r["parent"], _key(r["name"]))].append(r)
        duplicates = [r for r in groups.values() if len(r) > 1]
        findings = [
            dict(
                title="本群有效知识的来源",
                detail=(
                    f"共 {len(records)} 条，其中 {direct} 条直接关联本群原消息，{indirect} 条仅有相邻知识的来源线索，"
                    f"{len(records) - direct - indirect} 条在本群未找到以上关联。未关联不等于内容错误。"
                ),
            ),
            dict(
                title="同名内容待区分",
                detail=(
                    f"有 {len(duplicates)} 组同类同名条目。需核对作者、领域、版本与出处，不能直接合并。"
                    + "　".join(f"{g[0]['name'][:36]}（{len(g)} 条）" for g in duplicates[:4])
                ),
            ),
        ]
        linked = self.direct | self.indirect
        unresolved = [r for r in records if r["id"] not in linked]
        if unresolved:
            sample = sorted(unresolved, key=lambda r: (-len(self.related[r["id"]]), r["id"]))[:5]
            findings.append(
                dict(
                    title="可优先核对的条目",
                    detail="按关联数量从多到少列出未查到直接或相邻依据的条目。",
                    objects=[
                        {"id": r["id"], "title": r["name"][:100], "links": len(self.related[r["id"]])}
                        for r in sample
                    ],
                )
            )
        for item in rows:
            related = self.inspect(item["id"])
            findings.insert(
                0,
                dict(
                    title=f"核对《{item['name']}》 · v{item['version']}",
                    detail=f"来源情况为「{item['source']}」。"
                    + ("关联了 " + "、".join(related["related"]) if related["related"] else "暂无相邻知识。")
                    + ("" if item["local"] else " 这是共享资料，群内任务没有直接修改权限。"),
                ),
            )
        return findings


def batch_metrics(batch):
    normal = [_key(p.text) for p in batch if p.text.strip()]
    copies = sum(n - 1 for n in Counter(digest(s) for s in normal).values() if n > 1)
    return (
        f"本批 {len(batch)} 个消息片段，含 {sum(p.robot for p in batch)} 个机器人片段，"
        f"{copies} 个规范化后重复的片段，{sum(p.parts > 1 for p in batch)} 个长文分段。"
        "重复内容保留原件，不按出现次数判断真伪。"
    )
