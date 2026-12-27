"""tests.ontology · ScopePolicy 纯函数测试（母文档 §21 第 11 / 15 / 24 项）。

纯函数，不需要建库。可直接运行：python tests/ontology/test_scope_policy.py
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wxbot_studio.ontology import scope_policy as sp  # noqa: E402

G = 1
A = 2
GROUP = 3
SET = sp.resolve_scope_set(G, A, GROUP)


def test_readable_in_scope():
    assert sp.check_readable(SET, G)
    assert sp.check_readable(SET, GROUP)


def test_readable_other_group_denied():
    d = sp.check_readable(SET, 99)
    assert not d
    assert d.code == "scope_not_visible"


def test_archived_denied():
    d = sp.check_readable(SET, GROUP, status="archived")
    assert not d
    assert d.code == "object_archived"


def test_account_group_gate():
    assert sp.check_account_group(True, True, "active")
    assert sp.check_account_group(False, True, "active").code == "account_disabled"
    assert sp.check_account_group(True, False, "active").code == "group_disabled"
    assert sp.check_account_group(True, True, "inactive").code == "account_group_inactive"


def test_member_must_be_global():
    assert sp.check_member_scope("global")
    assert sp.check_member_scope("group").code == "member_must_be_global"


def test_chapter_scope_must_match_work():
    assert sp.check_chapter_scope(GROUP, GROUP)
    assert sp.check_chapter_scope(99, GROUP).code == "chapter_scope_mismatch"


def test_episode_scope_must_match_object():
    assert sp.check_episode_scope(GROUP, GROUP)
    assert sp.check_episode_scope(GROUP, G).code == "episode_scope_mismatch"


def test_global_alias_only_to_global():
    assert sp.check_alias("global", G, G, G)
    assert sp.check_alias("global", G, GROUP, G).code == "global_alias_target_must_be_global"


def test_group_alias_to_global_or_same_group():
    assert sp.check_alias("group", GROUP, G, G)
    assert sp.check_alias("group", GROUP, GROUP, G)
    assert sp.check_alias("group", GROUP, 88, G).code == "alias_target_out_of_scope"


def test_link_same_scope_or_global():
    assert sp.check_link(GROUP, GROUP, G)
    assert sp.check_link(GROUP, G, G)
    assert sp.check_link(88, 99, G).code == "link_scope_mismatch"


def test_source_group_must_match():
    assert sp.check_source("group", GROUP, GROUP, False)
    assert sp.check_source("group", GROUP, 88, False).code == "source_group_mismatch"


def test_source_global_requires_approval():
    assert sp.check_source("global", G, GROUP, True)
    assert sp.check_source("global", G, GROUP, False).code == "global_source_requires_approval"


def test_source_account_needs_authorized_group():
    assert sp.check_source("account", A, GROUP, False, authorized_group_ids=(GROUP,))
    assert sp.check_source("account", A, 88, False, authorized_group_ids=(GROUP,)).code == "account_source_group_not_authorized"


def main() -> int:
    tests = [(n, o) for n, o in sorted(globals().items()) if n.startswith("test_") and callable(o)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS " + name)
        except Exception:
            failed += 1
            print("FAIL " + name)
            traceback.print_exc()
    print("")
    print(str(len(tests) - failed) + " passed, " + str(failed) + " failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

