"""群内动态视图的可见范围、组合规则和渲染数据回归。"""

from __future__ import annotations

from contextlib import closing, contextmanager
import json
from pathlib import Path
import sys
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from wxbot_studio.curator import views
from wxbot_studio.curator.manifest import authorize
from wxbot_studio.ontology import repo
from wxbot_studio.storage import db, schema_world

STAMP = "2026-11-30T17:15:00Z"
ROOM = 2
ACCOUNT = 3
OTHER = 4


@contextmanager
def fixture():
    with closing(db.connect_memory()) as w:
        schema_world.init(w)
        shared = schema_world.ensure_global_scope(w)
        for sid, kind in ((ROOM, "group"), (ACCOUNT, "account"), (OTHER, "group")):
            w.execute(
                "INSERT INTO scopes(id,scope_type,scope_key,created_at) VALUES(?,?,?,?)",
                (sid, kind, str(sid), STAMP),
            )
            if kind == "group":
                w.execute(
                    "INSERT INTO groups(scope_id,wx_group_id,name,created_at,updated_at) VALUES(?,?,?,?,?)",
                    (sid, "room-" + str(sid), "群" + str(sid), STAMP, STAMP),
                )
        w.execute(
            "INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,created_at,updated_at)"
            " VALUES(3,'a','bot','本地账号',?,?)",
            (STAMP, STAMP),
        )
        w.execute(
            "INSERT INTO account_groups(account_scope_id,group_scope_id,updated_at) VALUES(3,2,?)",
            (STAMP,),
        )
        scope = authorize(w, ACCOUNT, ROOM)
        person = repo.create_object(
            w, "member", shared, {"display_name": "织雨", "profile_summary": "全局隐私"}
        )
        for sid in (ROOM, OTHER):
            w.execute(
                "INSERT INTO group_members(group_scope_id,member_object_id,group_profile_summary,"
                "group_nickname,updated_at) VALUES(?,?,?,?,?)",
                (
                    sid,
                    person,
                    "本群动态" if sid == ROOM else "外群动态",
                    "昵称" + str(sid),
                    STAMP,
                ),
            )
        game = repo.create_object(
            w,
            "entity",
            ROOM,
            {
                "canonical_name": "环形港",
                "entity_type": "合作项目",
                "domain": "游戏",
                "summary": "引擎使用 Godot",
                "detail": "公开测试安排",
            },
        )
        old = repo.create_object(
            w,
            "entity",
            ROOM,
            {
                "canonical_name": "废案",
                "entity_type": "合作项目",
                "domain": "游戏",
                "summary": "已废弃",
            },
        )
        book = repo.create_object(
            w,
            "work",
            ROOM,
            {
                "title": "雾港",
                "author_object_id": person,
                "work_type": "开发日志",
                "overview": "游戏设计手记",
            },
        )
        part = repo.create_object(
            w,
            "chapter",
            ROOM,
            {
                "title": "重构",
                "content": "架构与存档",
                "work_object_id": book,
                "order_no": 1,
            },
        )
        hidden = repo.create_object(
            w,
            "entity",
            OTHER,
            {"canonical_name": "外群专用", "entity_type": "项目", "domain": "游戏"},
        )
        shared_obj = repo.create_object(w, "meme", ACCOUNT, {"term": "组队", "meaning": "等同搭档"})
        for sid, key, target in (
            (ROOM, "转圈", game),
            (OTHER, "隐藏别名", person),
            (ROOM, "不可见别名", hidden),
        ):
            w.execute(
                "INSERT INTO aliases(scope_id,alias,target_object_id,created_at,updated_at)"
                " VALUES(?,?,?,?,?)",
                (sid, key, target, STAMP, STAMP),
            )
        for sid in (ROOM, OTHER):
            w.execute(
                "INSERT INTO messages(group_scope_id,msg_uid,content,ts_ms,created_at) VALUES(?,?,?,?,?)",
                (sid, f"msg-{sid}", "一次引用", 1000, STAMP),
            )
            for role in ("evidence", "origin"):
                w.execute(
                    "INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(?,?,?,?)",
                    (game, f"msg-{sid}", role, STAMP),
                )
        w.execute(
            "INSERT INTO links(src_object_id,dst_object_id,relation,created_at) VALUES(?,?,?,?)",
            (part, book, "belongs_to", STAMP),
        )
        w.execute("UPDATE objects SET updated_at=?", (STAMP,))
        yield (
            w,
            scope,
            dict(
                person=person,
                book=book,
                part=part,
                game=game,
                old=old,
                hidden=hidden,
                shared=shared_obj,
            ),
        )


def _view(**rules):
    return {"name": "观察栏", "match": rules}


def _reject(fn):
    try:
        fn()
    except views.ViewError:
        return
    raise AssertionError("无效视图未被拒绝")


def _rows(result):
    return [r for group in result["groups"] for r in group["rows"]]


def test_definition_is_data_and_never_an_instruction():
    sample = {
        "name": "  素材集  ",
        "match": {"any": ["ＧｏＤｏｔ", "godot"], "include": [8, 8]},
    }
    clean = views.normalize(sample)
    assert clean["name"] == "素材集" and clean["layout"] == "cards"
    assert clean["match"]["any"] == ["ＧｏＤｏｔ"] and clean["match"]["include"] == [8]
    assert views.normalize(clean) == clean and sample["name"] == "  素材集  "
    for patch in (
        {"name": ""},
        {"name": "\ud800"},
        {"layout": "script"},
        {"sort": "updated; drop table"},
        {"fields": []},
        {"fields": ["summary", "summary"]},
        {"group_by": "token"},
        {"fields": ["summary", "category", "domain", "size", "scope", "version"]},
        {"match": {"include": [True]}},
        {"match": {"exclude": [0]}},
        {"match": {"all": [""]}},
        {"match": {"any": "游戏"}},
        {"match": {"kinds": ["游戏"]}},
        {"match": {"any": ["a"] * 25}},
        {"match": {"none": ["长" * 81]}},
        {"match": {"query": "OR 1=1"}},
        {"href": "https://invalid.example"},
        {"room": OTHER},
        {"name": "长" * 49},
        {"description": "长" * 501},
    ):
        _reject(lambda: views.normalize({**sample, **patch}))


def test_dynamic_thematic_views_and_grouped_values():
    with fixture() as (w, scope, ids):
        before = w.total_changes
        query = dict(
            _view(
                any=["游戏", "控制器"],
                all=["godot", "转圈"],
                none=["废弃"],
                include=[ids["shared"], ids["game"]],
                exclude=[ids["old"]],
            ),
            fields=["summary", "scope", "sources", "version", "category"],
            group_by="scope",
            sort="sources",
            layout="timeline",
        )
        result = views.preview(w, scope, query)
        rows = _rows(result)
        assert result["total"] == 2 and result["pages"] == 1
        assert [group["name"] for group in result["groups"]] == ["本群", "当前账号"]
        assert rows[0]["id"] == ids["game"] and rows[1]["id"] == ids["shared"]
        assert rows[0]["values"]["sources"] == "1"  # 一条原话以多种角色出现只算一次
        assert rows[0]["values"]["version"] == "v1"
        assert rows[0]["href"] == "/wiki/" + str(ids["game"])
        assert set(rows[0]["values"]) == set(query["fields"])
        assert views.preview(w, scope, query, query="搭档")["total"] == 1
        assert views.preview(w, scope, query, query="%")["total"] == 0
        assert w.total_changes == before
        profile = _view(kinds=["entity"], any=["游戏"], none=["废弃"])
        assert views.members(w, scope, profile) == {ids["game"]}
        extra = repo.create_object(
            w,
            "entity",
            ROOM,
            {"canonical_name": "新挑战", "entity_type": "关卡设计", "domain": "游戏"},
        )
        assert views.members(w, scope, profile) == {ids["game"], extra}
        assert views.members(w, scope, _view(include=[ids["game"]], exclude=[ids["game"]])) == set()


def test_explicit_references_do_not_bypass_scope_or_widen_after_archive():
    with fixture() as (w, scope, ids):
        all_visible = set(ids.values()) - {ids["hidden"]}
        assert views.members(w, scope, _view()) == all_visible
        for key in ("include", "exclude"):
            invalid = _view(**{key: [ids["hidden"]]})
            _reject(lambda: views.preview(w, scope, invalid))
            _reject(lambda: views.members(w, scope, invalid))
            assert views.sanitize(w, scope, invalid)["match"][key] == []
        only = _view(include=[ids["part"]])
        assert views.members(w, scope, only) == {ids["part"]}
        repo.archive_object(w, ids["book"], 1, scope_set=scope)
        _reject(lambda: views.members(w, scope, only))
        assert views.members(w, scope, only, strict=False) == set()
        assert views.preview(w, scope, only, strict=False)["groups"] == []
        assert views.sanitize(w, scope, only)["match"]["include"] == []
        assert not views.members(w, scope, _view(any=["架构与存档"]))
        w.execute("UPDATE account_groups SET state='inactive'")
        _reject(lambda: views.members(w, scope, _view()))
        _reject(lambda: views.sanitize(w, scope, _view()))


def test_author_parent_content_and_same_source_child_are_composable():
    with fixture() as (w, scope, ids):
        config = dict(
            _view(all=["架构与存档", "织雨"]),
            sort="items",
            group_by="month",
            fields=["author", "size", "updated", "items", "kind"],
        )
        result = views.preview(w, scope, config)
        assert result["groups"][0]["name"] == "2026-12"
        parent, chapter = _rows(result)
        assert parent["id"] == ids["book"] and chapter["id"] == ids["part"]
        assert "下属章节" in parent["reason"] and "下属章节" not in chapter["reason"]
        assert parent["href"] == f"/bookshelf/{ids['book']}"
        assert chapter["href"] == f"/bookshelf/{ids['book']}?chapter={ids['part']}"
        assert parent["values"]["items"] == "1" and chapter["values"]["items"] == "0"
        assert parent["values"]["size"] == chapter["values"]["size"] == str(len("架构与存档"))
        assert chapter["values"]["author"] == "织雨"
        repo.archive_object(w, ids["person"], 1, scope_set=scope)
        assert views.members(w, scope, config) == set()


def test_group_activity_titles_and_aliases_remain_private():
    with fixture() as (w, scope, ids):
        for hidden in (
            "全局隐私",
            "外群动态",
            "昵称4",
            "外群专用",
            "隐藏别名",
            "不可见别名",
        ):
            assert not views.members(w, scope, _view(any=[hidden]))
        assert views.members(w, scope, _view(any=["本群动态"])) == {ids["person"]}
        assert views.members(w, scope, _view(any=["昵称2"])) == {ids["person"]}
        body = json.dumps(
            views.preview(w, scope, dict(_view(), fields=["summary", "aliases"])),
            ensure_ascii=False,
        )
        assert "外群" not in body and "隐藏别名" not in body and "不可见别名" not in body


def test_facet_menu_matches_visible_catalogue_without_reading_messages_or_bodies():
    from collections import Counter

    with fixture() as (w, scope, ids):
        for archive in (None, "book"):
            if archive:
                repo.archive_object(w, ids[archive], 1, scope_set=scope)
            rows = views._catalogue(w, views._params(w, scope), set()).values()
            scanned = []
            w.set_trace_callback(scanned.append)
            try:
                choices = views.facet_choices(w, scope)
            finally:
                w.set_trace_callback(None)
            # Authorization has its own queries. The menu should need just one
            # catalogue query and never read full text or source messages.
            text = "\n".join(scanned).lower()
            assert text.count("from objects o") == 1
            assert not any(word in text for word in ("messages", "content", "transcript", "values_json"))
            for name, (field, _) in views.FACETS.items():
                items = Counter(r[field] for r in rows if r[field].strip() and len(r[field]) <= 80)
                assert list(choices[name].items()) == items.most_common()


def test_exact_dimensions_do_not_match_incidental_text_or_foreign_labels():
    with fixture() as (w, scope, ids):
        choices = views.facet_choices(w, scope)
        assert choices["domains"]["游戏"] == 2
        assert "项目" not in choices["categories"]
        game = _view(domains=["游戏"])
        assert views.members(w, scope, game) == {ids["game"], ids["old"]}
        assert ids["book"] in views.members(w, scope, _view(any=["游戏"]))
        assert views.members(
            w, scope, _view(domains=["游戏"], categories=["合作项目"], none=["已废弃"])
        ) == {ids["game"]}
        assert views.members(w, scope, _view(categories=["开发日志"])) == {
            ids["book"],
            ids["part"],
        }
        assert not views.members(
            w, scope, _view(domains=["游戏"], categories=["开发日志"])
        )
        assert views.members(
            w,
            scope,
            _view(domains=["游戏"], include=[ids["person"]], exclude=[ids["game"]]),
        ) == {ids["old"], ids["person"]}
        extra = repo.create_object(
            w, "meme", ROOM, {"term": "会合", "meaning": "按约定上线", "domain": "游戏"}
        )
        assert extra in views.members(w, scope, game)
        shown = views.preview(w, scope, game, query="会合")
        assert shown["total"] == 1 and "领域" in _rows(shown)[0]["reason"]
        assert views.normalize(_view()) == views.normalize(
            _view(domains=[], categories=[])
        )
        for bad in ("游戏", [""], ["X" * 81], [42], ["a"] * 25):
            _reject(lambda: views.normalize(_view(domains=bad)))


def test_stable_paging_and_runtime_filters():
    with fixture() as (w, scope, ids):
        for i in range(41):
            repo.create_object(w, "meme", ROOM, {"term": f"新词{i:02d}"})
        rule = dict(_view(kinds=["meme"]), sort="name")
        found = []
        for page in range(1, 4):
            result = views.preview(w, scope, rule, page=page, query="新词")
            assert result["total"] == 41 and result["page"] == page and result["pages"] == 3
            assert result["groups"][0]["name"] == ""
            found.extend(r["title"] for r in _rows(result))
        assert found == [f"新词{i:02d}" for i in range(41)]
        assert views.preview(w, scope, rule, page=140, query="新词")["page"] == 3
        _reject(lambda: views.preview(w, scope, rule, page=True))
        _reject(lambda: views.preview(w, scope, rule, query="a" * 201))


def main():
    tests = [(name, fn) for name, fn in globals().items() if name.startswith("test_")]
    failures = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS", name)
        except Exception:
            failures += 1
            print("FAIL", name)
            traceback.print_exc()
    print(len(tests) - failures, "passed,", failures, "failed")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
