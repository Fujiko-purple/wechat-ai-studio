"""Only fabricated v3 assets, synthetic IDs and independent temporary Studio stores."""

from contextlib import contextmanager
import json
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "src"),
    str(ROOT / "tools"),
    str(ROOT / "tools" / "eval"),
    str(Path(__file__).parent),
]
from test_manual import sample
from wxbot_studio.storage import worklog, settings_import, local_secrets
from wxbot_studio.pipeline import preferences
from wxbot_studio.search import public_settings as search
from wxbot_studio.admin.data_assistant import dispatch
import migrate_account_settings as migration


@contextmanager
def source(*, keys=True):
    with sample() as (cfg, world):
        old = cfg.base_dir / "former"
        base = old / "data"
        account, subject = world.execute(
            "SELECT account_id,subject_wxid FROM accounts WHERE scope_id=2"
        ).fetchone()
        if any(x in account for x in "/\\") or account in (".", ".."):
            raise AssertionError()
        private = base / "accounts" / account
        private.mkdir(parents=True)
        (base / "accounts.json").write_text(
            json.dumps({"accounts": {account: {"id": account, "subject_id": subject}}}),
            encoding="utf8",
        )
        (base / "persona.md").write_text(
            "这是公共文件，不是当前账号人设", encoding="utf8"
        )
        (base / f"persona.{account}.md").write_text("旧按号", encoding="utf8")
        (private / "persona.md").write_text(
            "人设测试专用　{now}\n实时信息先调 web_search\n{knowledge}\n不会被丢失。",
            encoding="utf8",
        )
        (base / "kb_plan_sys.txt").write_text("很早的查询规则", encoding="utf8")
        (base / "tool_plan_sys.txt").write_text(
            "原协议 search 不再使用", encoding="utf8"
        )
        (base / "memory_criteria.txt").write_text(
            "只保留原话确认的长期知识。\n【输出格式】\n旧格式", encoding="utf8"
        )
        (base / "digest_prompt.md").write_text("当天的事。", encoding="utf8")
        (base / "tool_desc.json").write_text(
            '{"web_search":"old web tool"}', encoding="utf8"
        )
        defaults = old / "prompts" / "defaults"
        defaults.mkdir(parents=True)
        (defaults / "tail_reminder.md").write_text("出厂的提醒", encoding="utf8")
        (defaults / "summary_sys.md").write_text("压缩规则", encoding="utf8")
        (old / "config.yaml").write_text(
            "ai:\n  tail_reminder_text: 提醒覆盖\n  search_daily_limit: 0\n",
            encoding="utf8",
        )
        data = dict(
            enabled=True,
            chain=[dict(provider="spare", model="offline")],
            search_chain=[dict(type="exa"), dict(type="parallel"), dict(type="tavily")] if keys else [],
            **({k + "_api_key": "private-value-for-test-" + k for k in search.VENDORS} if keys else {}),
        )
        (base / "ai_settings.json").write_text(
            json.dumps(dict(search=data)), encoding="utf8"
        )
        files = lambda: {p: p.read_bytes() for p in old.rglob("*") if p.is_file()}
        before = files()
        yield cfg, world, old, private, files
        assert before == files()


class ImportTest(unittest.TestCase):
    @unittest.skipUnless(local_secrets.available(), "Windows current-user encryption")
    def test_prompts_can_be_imported_when_account_has_no_search_credentials(self):
        with source(keys=False) as (cfg,w,old,private,_):
            result=migration.transfer(cfg,old,2,apply=True)
            self.assertTrue(result["applied"])
            self.assertEqual(result["credentials"],0)
            self.assertFalse(result["search_enabled"])
            self.assertGreater(result["originals"],0)
            bundle=dispatch(cfg,"imported",dict(account=2,number=result["draft_revision"]))
            self.assertIn("人设测试专用",str(bundle))

    def test_inspection_never_writes_or_outputs_the_user_material(self):
        with source() as (cfg, w, old, private, _):
            report = migration.transfer(cfg, old, 2)
            self.assertEqual(report["providers"], ["exa", "parallel", "tavily"])
            self.assertEqual(report["credentials"], 3)
            self.assertNotIn("private-value", str(report))
            self.assertNotIn("提醒覆盖", str(report))
            self.assertFalse(worklog.location(cfg.path("paths.world_db")).exists())
            material = migration.collect(cfg, w, old, 2)
            texts = {r["key"]: r["text"] for r in material.bundle["suggested"]}
            self.assertEqual(texts["reminder"], "提醒覆盖")
            self.assertIn("人设测试专用", texts["persona"])
            self.assertNotIn("web_search", texts["persona"])
            self.assertNotIn("旧格式", texts["memory_guidance"])
            self.assertNotIn("{knowledge}", texts["persona"])
            self.assertIn("不会被丢失", texts["persona"])
            self.assertIn(
                "1970-01-01 08:00", preferences.render_persona(texts["persona"], 0)
            )
            self.assertEqual(material.value["daily"], 0)
            self.assertFalse(material.value["enabled"])

    def test_mismatch_refuses_before_creating_any_worklog(self):
        with source() as (cfg, w, old, private, _):
            w.execute("UPDATE accounts SET subject_wxid='unrelated' WHERE scope_id=2")
            with self.assertRaises(migration.Refused):
                migration.transfer(cfg, old, 2, apply=True)
            self.assertFalse(worklog.location(cfg.path("paths.world_db")).exists())

    @unittest.skipUnless(local_secrets.available(), "Windows current-user encryption")
    def test_rerun_preserves_user_changes_decrypted_text_only_on_request(self):
        with source() as (cfg, w, old, private, _):
            owner = worklog.identity(w, 2)
            path = cfg.path("paths.world_db")
            worklog.save(
                path,
                owner,
                0,
                "draft",
                dict(preferences.DEFAULTS, persona="保留草稿"),
                "before",
            )
            outcome = migration.transfer(cfg, old, 2, apply=True)
            self.assertEqual((outcome["verified"], outcome["inserted"]), (3, 3))
            self.assertFalse(outcome["search_enabled"])
            initial = dispatch(cfg, "open", dict(account=2))
            self.assertEqual(initial["latest"]["value"]["persona"], "保留草稿")
            self.assertEqual(initial["active"]["revision"], 0)
            self.assertEqual(initial["incoming"]["revision"], 1)
            self.assertNotIn("private-value", str(initial))
            self.assertNotIn("人设测试专用", str(initial))
            bundle = dispatch(cfg, "imported", dict(account=2, number=1))
            self.assertIn("人设测试专用", str(bundle))
            self.assertNotIn("private-value", str(bundle))
            with worklog.open_work(path, write=True) as log:
                with self.assertRaises(ValueError):
                    settings_import.read(log, "other", 1)
                self.assertIsNone(settings_import.header(log, "other"))
                public = search.view(log, owner)
                self.assertNotIn("private-value", str(public))
                self.assertEqual(public["version"], 1)
                self.assertTrue(all(x["auth"] for x in public["vendors"]))
                search.change_key(log, owner, 1, "exa", "locally-replaced-key")
                search.change_key(log, owner, 2, "tavily", "", clear=True)
            outcome = migration.transfer(cfg, old, 2, apply=True)
            self.assertFalse(outcome["created"])
            self.assertEqual((outcome["verified"], outcome["inserted"]), (1, 0))
            with worklog.open_work(path) as log:
                keys = search.credentials_for(log, owner, search.VENDORS)
                self.assertEqual(keys["exa"], "locally-replaced-key")
                self.assertEqual(keys["tavily"], "")
                self.assertEqual(search.view(log, owner)["version"], 3)
            raw = worklog.location(path).read_bytes()
            for secret in ("人设测试专用", "private-value", "locally-replaced-key"):
                self.assertNotIn(secret.encode(), raw)

    @unittest.skipUnless(local_secrets.available(), "Windows current-user encryption")
    def test_partial_failure_has_no_mutations(self):
        with source() as (cfg, w, old, private, _):
            owner = worklog.identity(w, 2)
            path = cfg.path("paths.world_db")
            seal = local_secrets.seal

            def fail(secret, binding):
                if "parallel" in secret:
                    raise local_secrets.ProtectedError("deliberate")
                return seal(secret, binding)

            with (
                patch.object(local_secrets, "seal", fail),
                self.assertRaises(local_secrets.ProtectedError),
            ):
                migration.transfer(cfg, old, 2, apply=True)
            with worklog.open_work(path) as log:
                self.assertIsNone(settings_import.header(log, owner))
                self.assertFalse(
                    any(search.credentials_for(log, owner, search.VENDORS).values())
                )
                self.assertEqual(search.current(log, owner)[0], 0)


if __name__ == "__main__":
    unittest.main()
