"""Temporary Studio stores. No model, v3 process, or data from a real group."""

import json
import os
import re
import sys
import unittest
from unittest.mock import patch

from test_admin_app import _fixture, NOW, db
from wxbot_studio.admin import model_records as mr
from wxbot_studio.curator.manifest import authorize, MODEL
from wxbot_studio.curator.workspace import binding
from wxbot_studio.llm.types import CompletionResult, Usage
from wxbot_studio.storage import worklog


class ActivityTest(unittest.TestCase):
    def setUp(self):
        path, self.cfg, _, self.client, base = _fixture()
        self.addCleanup(self.client.close)
        self.path = path / "world.db"
        self.w = db.connect(self.path)
        self.addCleanup(self.w.close)
        self.w.execute(
            "INSERT INTO account_groups(account_scope_id, group_scope_id, updated_at) VALUES(3,2,?)",
            (NOW,),
        )
        self.bucket = binding(self.w, authorize(self.w, 3, 2))
        self.headers = {
            "origin": base,
            "x-csrf-token": re.search(
                r'name="csrf-token" content="([^"]+)"', self.client.get("/logs").text
            )[1],
        }

    def post(self, mode="usage", **more):
        return self.client.post(
            "/api/activity", json=dict(mode=mode, **more), headers=self.headers
        )

    def trace(self, **more):
        self.w.execute(
            "UPDATE turn_traces SET trace_json=?, started_at='2026-12-11T16:30:00Z'",
            (json.dumps(more, ensure_ascii=False),),
        )

    def job(self, id, result, *, state="completed", bucket=None, mode="catalog"):
        with worklog.open_work(self.path, write=True) as conn:
            conn.execute(
                "INSERT INTO jobs VALUES(?,?,?,0,?,?,?)",
                (
                    id,
                    bucket or self.bucket,
                    state,
                    NOW,
                    json.dumps(dict(model=MODEL, mode=mode)),
                    json.dumps(result),
                ),
            )

    def test_historical_untagged_attempt_and_ledger(self):
        self.trace(
            notes={"l4": {"roles": ["system", "user"]}},
            usage={
                "l1": {"total_tokens": 20, "model_id": "A"},
                "l4": {"total_tokens": 40, "model_id": "B"},
            },
            attempts=[
                dict(
                    provider="service",
                    model_id="B",
                    ok=True,
                    sent=True,
                    usage={"total_tokens": 40},
                )
            ],
            config_snapshot={"private": "private-sentinel"},
        )
        result = self.post().json()
        self.assertEqual(result["summary"]["calls"], 2)
        self.assertEqual(result["summary"]["total"], 60)
        self.assertEqual(result["summary"]["unsplit"], 60)
        self.assertNotIn("private-sentinel", str(result))
        self.w.execute(
            "INSERT INTO usage_logs(trace_id,stage,provider,model,input_tokens,output_tokens,created_at)"
            " VALUES('trace-1','l4_reply','service','B',40,6,?)",
            (NOW,),
        )
        result = self.post().json()
        self.assertEqual(result["summary"]["calls"], 2)
        self.assertEqual(result["summary"]["total"], 66)
        self.assertEqual(result["summary"]["unsplit"], 20)
        self.assertEqual(
            self.post(purpose="reply").json()["rows"][0]["rows"][0]["source"], "ledger"
        )
        self.assertEqual(
            self.post(start="2026-12-12", end="2026-12-12").json()["found"], 2
        )
        self.assertEqual(self.post(end="2026-12-11").json()["found"], 0)
        self.assertFalse(worklog.location(self.path).exists())

    def test_attempts_skipped_failed_and_model_scope(self):
        attempts = [
            dict(provider="A", ok=False, sent=False, usage=dict(total_tokens=200)),
            dict(provider="B", model_id="M", ok=False, sent=True),
            dict(
                provider="C",
                model_id="N",
                ok=True,
                sent=True,
                usage=dict(prompt_tokens=50, completion_tokens=10),
            ),
        ]
        self.trace(
            notes={"calls": [dict(purpose="reply", attempts=attempts)]},
            attempts=attempts,
            usage={"l4": {"reported": True, "total_tokens": 999}},
        )
        result = self.post("logs").json()
        self.assertEqual(result["found"], 1)
        self.assertEqual(result["summary"]["skipped"], 1)
        self.assertEqual(result["summary"]["failed"], 1)
        self.assertEqual(result["summary"]["unknown"], 1)
        self.assertEqual(result["summary"]["total"], 60)
        self.assertEqual(self.post().json()["found"], 2)
        self.assertEqual(self.post(model="N").json()["summary"]["input"], 50)
        self.assertEqual(self.post(status="failed").json()["summary"]["calls"], 1)
        self.assertEqual(self.post("logs", status="failed").json()["found"], 0)

    def test_historical_summary_is_not_twelve_failed_calls(self):
        self.job("old", {"usage": {"calls": 12, "tokens": 72070}}, state="failed")
        data = self.post().json()
        self.assertEqual(data["found"], 1)
        self.assertEqual(data["summary"]["total"], 72070)
        self.assertEqual(data["summary"]["calls"], 12)
        self.assertEqual(data["summary"]["failed"], 0)
        self.assertEqual(data["rows"][0]["status"], "unknown")
        self.assertEqual(self.post("logs", status="failed").json()["found"], 1)
        self.assertEqual(self.post("logs", search="old").json()["found"], 1)
        self.w.execute(
            "INSERT INTO curator_runs(run_id,trigger,scope_id,charter_version,status,created_at,usage_json) "
            "VALUES('old','manual',2,'1','failed',?,?)",
            (NOW, '{"llm_calls":12,"total_tokens":72070}'),
        )
        self.assertEqual(self.post().json()["summary"]["calls"], 12)

    def test_governance_account_ownership_and_unknown(self):
        self.job(
            "hidden", {"usage": {"calls": 90, "tokens": 900000}}, bucket="not-this-room"
        )
        self.job(
            "new",
            {
                "usage": {"calls": 3, "tokens": 180, "unknown_calls": 1},
                "events": [
                    dict(
                        kind="model",
                        seq=1,
                        status="ok",
                        usage=dict(input=50, output=20, total=70),
                    ),
                    dict(
                        kind="model",
                        seq=2,
                        status="ok",
                        usage=dict(input=0, output=0, total=110, estimated=True),
                    ),
                    dict(kind="tool", seq=3, status="ok", usage=dict(total=5000)),
                    dict(kind="model", seq=4, status="error", usage=None),
                ],
            },
            mode="member_day",
        )
        result = self.post(account=3, room=2).json()
        self.assertEqual(result["summary"]["calls"], 3)
        self.assertEqual(result["summary"]["total"], 70)
        self.assertEqual(result["summary"]["estimated"], 110)
        self.assertEqual(result["summary"]["unknown"], 1)
        self.assertEqual(result["summary"]["failed"], 1)
        self.assertNotIn("hidden", str(result))
        self.assertEqual(self.post(purpose="summary").json()["found"], 3)
        self.w.execute("UPDATE account_groups SET state='inactive'")
        self.assertEqual(self.post(account=3, room=2).status_code, 403)
        self.assertEqual(self.post().json()["found"], 0)

    def test_no_body_in_working_history(self):
        owner, room = worklog.identity(self.w, 3, 2)
        worklog.save(
            self.path, owner, 0, "draft", dict(persona="do-not-display"), "base"
        )
        for uid, meta in (
            ("one", dict(purpose="trial")),
            ("two", dict(purpose="lab", audience=room)),
            ("three", dict(purpose="lab", audience="foreign")),
        ):
            worklog.trial(self.path, owner, uid, "running", {})
            worklog.trial(
                self.path,
                owner,
                uid,
                "completed",
                dict(meta, usage=dict(total_tokens=25), text="sensitive"),
            )
        report = self.post("logs").json()
        self.assertEqual(report["kinds"], dict(turn=1, profile=1, trial=1, lab=1))
        self.assertNotIn("do-not-display", str(report))
        self.assertNotIn("sensitive", str(report))
        self.assertEqual(self.post(account=3, room=2).json()["summary"]["total"], 25)

    @patch.dict(os.environ, STUDIO_EVAL_KEY="sample-only")
    @patch("wxbot_studio.admin.data_studio.OpenAICompatClient")
    def test_lab_measures_sent_question(self, client):
        def complete(req):
            out = '{"route":"local","standalone_query":"纸飞机","intent":"local"}'
            return CompletionResult(
                text=out, spec=req.spec, usage=Usage(total_tokens=56)
            )

        client.return_value.complete.side_effect = complete
        result = self.client.post(
            "/api/studio/experiment",
            headers=self.headers,
            json=dict(account=3, room=2, text="纸飞机", ai=True),
        )
        self.assertEqual(result.status_code, 200)
        data = self.post(purpose="lab").json()
        self.assertEqual(data["summary"]["total"], 56)
        self.assertNotIn("纸飞机", str(data))

    def test_failed_provider_and_successful_ledger_target_are_not_conflated(self):
        self.trace(
            attempts=[
                dict(stage="reply", provider="failed-target", ok=False, sent=True)
            ]
        )
        self.w.execute(
            "INSERT INTO usage_logs(trace_id,stage,provider,model,input_tokens,output_tokens,created_at)"
            " VALUES('trace-1','reply','backup','M',40,6,?)",
            (NOW,),
        )
        result = self.post().json()
        self.assertEqual(result["summary"]["calls"], 2)
        self.assertEqual(result["summary"]["total"], 46)
        self.assertEqual(result["summary"]["failed"], 1)
        self.assertEqual(result["summary"]["unknown"], 1)

    def test_same_model_different_services_and_rate_visibility(self):
        self.trace(
            usage={
                "l1": {"total_tokens": 7, "provider": "first", "model_id": "M"},
                "l4": {"total_tokens": 23, "provider": "second", "model_id": "M"},
            }
        )
        query = self.post(model="M", provider="second").json()
        self.assertEqual(query["providers"], ["first", "second"])
        self.assertEqual(query["summary"]["total"], 23)
        self.assertEqual(query["rows"][0]["rows"][0]["purpose"], "reply")
        self.assertEqual(self.post(model="M").json()["summary"]["total"], 30)
        self.assertEqual(self.post(model="M", provider="removed").json()["found"], 0)

    def test_bad_inputs_pages_and_dates(self):
        self.assertEqual(
            self.client.post("/api/activity", json=dict(mode="logs")).status_code, 403
        )
        for params in (
            dict(page=-5),
            dict(room=True),
            dict(status="bad"),
            dict(start="2"),
            dict(end="2026-10-01", start="2026-10-02"),
            dict(purpose=[]),
        ):
            self.assertEqual(self.post(**params).status_code, 400)
        self.w.execute("UPDATE turn_traces SET trace_json='[bad]'")
        self.assertEqual(self.post("logs").json()["found"], 1)
        for i in range(35):
            self.w.execute(
                "INSERT INTO usage_logs(stage,input_tokens,created_at) VALUES('other',?,?)",
                (i + 1, NOW),
            )
        result = self.post(order="total", page=2).json()
        self.assertEqual(len(result["rows"]), 5)
        self.assertEqual(result["summary"]["total"], 630)
        self.assertEqual(result["rows"][0]["totals"]["total"], 5)
        self.assertEqual(self.post(account=3).json()["found"], 0)
        self.assertEqual(
            mr.usage(dict(total=True, input="42", output=-3))["total"], None
        )


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.errors) + len(result.failures)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
