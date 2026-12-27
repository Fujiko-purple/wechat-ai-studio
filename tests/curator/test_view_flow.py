"""View suggestions are editable, scoped browser preferences, not new facts or classifications."""

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools" / "eval"), str(ROOT / "tests" / "curator")]
from governance import VIEW_REQUEST, sample, seed_projects
from test_manual import service, SCOPE, launch, refused, DONE
from wxbot_studio.admin.routers.views import dispatch
from wxbot_studio.ontology import repo
from wxbot_studio.curator.views import ViewError

FIND_PROJECTS = dict(tool="find", arguments={"query": "游戏开发"})
DESIGN = dict(
    tool="classify",
    arguments=dict(
        name="开发中项目",
        definition="按领域查看设计、测试与项目用语",
        include=["团队确认的项目内容"],
        exclude=["普通玩家互相邀约"],
        examples=["渡口本轮要测哪些关卡"],
        counterexamples=["周末谁一起玩"],
        evidence=[],
        view=dict(
            layout="cards",
            fields=["kind", "summary", "updated"],
            group_by="domain",
            sort="updated",
            match={"any": ["游戏开发"], "none": ["游玩闲聊"]},
        ),
    ),
)


def cases(messages):
    assert "以后每周四读书会" not in str(messages)
    assert "外群专有" not in str(messages)
    return {"matches": [True, False]}


def prepare_demo(cfg):
    m = service(cfg, FIND_PROJECTS, DESIGN, cases, DONE)
    return launch(m, VIEW_REQUEST)


def view(cfg, command, **body):
    return dispatch(cfg, command, {**SCOPE, **body})


def save(cfg, p):
    return view(cfg, "save", key=p["key"], version=p["latest"], token=p["token"], definition=p["definition"])


def row_ids(data):
    return {r["id"] for g in data["groups"] for r in g["rows"]}


def test_class_to_live_view_without_chat_or_data_changes():
    with sample() as (cfg, w):
        ids = seed_projects(w)
        ver = w.execute("PRAGMA data_version").fetchone()[0]
        job = prepare_demo(cfg)
        assert job["status"] == "completed", job["summary"]
        assert job["classes"][0]["matches"] == 4 and not job["drafts"]
        draft = view(cfg, "preview", run=job["id"], **{"class": 0})
        assert row_ids(draft) == set(ids[:4]) and draft["added"] == 4
        assert len(view(cfg, "catalog")["views"]) == 2
        saved = save(cfg, draft)
        assert len(view(cfg, "catalog")["views"]) == 3
        assert w.execute("PRAGMA data_version").fetchone()[0] == ver
        more = repo.create_object(
            w,
            "entity",
            3,
            dict(canonical_name="改版", entity_type="新记录", domain="风廊", summary="游戏开发进度与修订"),
        )
        result = view(cfg, "read", key=saved["key"])
        assert row_ids(result) == set([*ids[:4], more])
        assert not w.execute("SELECT 1 FROM proposals").fetchone()
        assert view(cfg, "read", key="all")["total"] == 6
        assert any(g["name"] == "渡口" for g in result["groups"])


def test_cannot_apply_stale_view_or_modified_request():
    with sample() as (cfg, w):
        seed_projects(w)
        definition = DESIGN["arguments"]["view"] | {"name": "一个主题"}
        draft = view(cfg, "preview", definition=definition)
        refused(lambda: save(cfg, dict(draft, definition=dict(definition, name="另一个主题"))), 409)
        refused(lambda: view(cfg, "save", version=0, definition=definition, token="fake"), 409)
        refused(lambda: view(cfg, "catalog", room=4), 403)
        repo.create_object(w, "meme", 3, dict(term="第二版", meaning="游戏开发的下一版"))
        refused(lambda: save(cfg, draft), 409)
        assert len(view(cfg, "catalog")["views"]) == 2


def test_rearrangement_restores_definition_without_touching_underlying_records():
    with sample() as (cfg, w):
        ids = seed_projects(w)
        draft = view(cfg, "preview", definition={"name": "任意名", "match": {"include": ids[:3]}})
        saved = save(cfg, draft)
        key = saved["key"]
        change = view(
            cfg,
            "preview",
            key=key,
            definition=dict(draft["definition"], layout="timeline", match={"include": ids[1:4]}),
        )
        assert change["added"] == 1 and change["removed"] == 1
        assert save(cfg, change)["version"] == 2
        refused(lambda: save(cfg, change), 409)
        view(cfg, "archive", key=key, version=2)
        old = view(cfg, "read", key=key, version=1)
        assert old["latest"] == 3
        restore = view(cfg, "preview", key=key, definition=old["definition"])
        assert save(cfg, restore)["version"] == 4
        assert row_ids(view(cfg, "read", key=key)) == set(ids[:3])
        assert w.execute("SELECT count(*) FROM objects").fetchone()[0] == 6


def test_catalogue_cannot_mint_proposals_or_inject_page_code():
    with sample() as (cfg, w):
        seed_projects(w)

        def replay(messages):
            assert "以后每周四读书会" not in str(messages) and "外群专有" not in str(messages)
            return DESIGN

        job = launch(service(cfg, FIND_PROJECTS, replay, cases, DONE), VIEW_REQUEST)
        assert job["classes"][0]["view"]["layout"] == "cards"
        forbidden = launch(service(cfg, FIND_PROJECTS, dict(tool="draft", arguments={}), DONE), VIEW_REQUEST)
        assert not forbidden["drafts"]
        try:
            view(cfg, "preview", definition={"name": "不可信", "script": "bad"})
        except ViewError:
            pass
        else:
            raise AssertionError("脚本不应被接受")


def main():
    tests = [(name, f) for name, f in sorted(globals().items()) if name.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS " + name)
        except Exception:
            failed += 1
            print("FAIL " + name)
            traceback.print_exc()
    print(f"{len(tests) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
