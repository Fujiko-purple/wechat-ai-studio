"""Bounded cross-chapter lookups must stay inside two explicitly selected, verified chapters."""

import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from wxbot_studio.search import chapter_links as links
from wxbot_studio.search.engine import RecallRequest, RecallResult
from wxbot_studio.search.plan import SearchNeed, SearchPlan
from wxbot_studio.search.candidate import RecallCandidate


class Scope:
    def readable_ids(self):
        return (1, 2, 10)


def sample(n, work=8, scope=10, version=4, *, found=False):
    snippet = (
        "红蜡开启北门，蓝蜡开启南门。"
        if n == 1
        else ("门缝里残留着蓝蜡。" if found else "夜里来了两个人。")
    )
    return RecallCandidate(
        identity=f"id{n}-{found}",
        scope_id=scope,
        channel="fts",
        object_id=str(20 + n),
        object_type="chapter",
        title=f"第{n}章",
        snippet=snippet,
        provenance=dict(
            work_object_id=work,
            chapter_order=n,
            source_version=version,
            verified_work_filter="云图",
            need_keys=[str(n)],
            snippet_source="chapters.content",
            span_start=0,
            span_end=len(snippet),
        ),
    )


class ChapterGuards(unittest.TestCase):
    def setUp(self):
        self.plan = SearchPlan(
            intent="test",
            standalone_query="明确查两章",
            needs=tuple(
                SearchNeed(
                    key=str(n),
                    subject="云图",
                    question=q,
                    sources=("chapter",),
                    work_title="云图",
                    chapter_order=n,
                )
                for n, q in [(1, "北门和南门的开启条件"), (2, "他们走的是哪一侧")]
            ),
        )
        self.requests = [
            RecallRequest(local, Scope(), 10, before_ms=500, trigger_msg_uid="ask")
            for _, local in self.plan.local_plans()
        ]

    def extend(self, returned, *, first=None, second=None, requests=None, plan=None):
        active = [first or sample(1), second or sample(2)]
        batches = [
            (str(n), req, [hit])
            for n, (req, hit) in enumerate(zip(requests or self.requests, active), 1)
        ]
        notes = {}
        with patch.object(links, "run_recall", return_value=returned) as recall:
            extra = links.extend_chapters(
                None, None, plan or self.plan, batches, active, notes
            )
        return extra, recall, notes

    def test_only_one_original_with_the_same_identity_and_cutoff(self):
        fresh = sample(2, found=True)
        extra, recall, notes = self.extend(RecallResult(candidates=[fresh, fresh]))
        self.assertEqual([r.snippet for r in extra], [fresh.snippet])
        self.assertEqual(extra[0].provenance["linked_need_keys"], ["1"])
        self.assertFalse(extra[0].provenance["lexical_support"])
        self.assertEqual(notes["chapters"]["linked"], 1)
        recall.assert_called_once()
        request = recall.call_args.args[0]
        self.assertEqual(
            (request.catalogue_ids, request.before_ms, request.trigger_msg_uid),
            ((22,), 500, "ask"),
        )
        self.assertFalse(request.need_web)
        self.assertIn("蓝蜡", request.plan.standalone_query)

    def test_different_work_scope_source_or_version_never_contributes(self):
        for first in (sample(1, work=9), sample(1, scope=2), sample(1, scope=20)):
            extra, recall, _ = self.extend(RecallResult(), first=first)
            recall.assert_not_called()
            self.assertFalse(extra)
        for wrong in (
            sample(2, work=9, found=True),
            sample(2, scope=20, found=True),
            sample(2, version=5, found=True),
            sample(1),
        ):
            self.assertFalse(self.extend(RecallResult(candidates=[wrong]))[0])

    def test_no_relaxation_of_literal_catalogue_edition_or_source_check(self):
        for opts in [
            dict(locate_literal=True),
            dict(catalogue_ids=()),
            dict(catalogue_ids=(22,)),
        ]:
            requests = [self.requests[0], replace(self.requests[1], **opts)]
            self.extend(RecallResult(), requests=requests)[1].assert_not_called()
        versioned = self.plan.model_copy(
            update={
                "needs": (
                    self.plan.needs[0],
                    self.plan.needs[1].model_copy(update={"edition": "终稿"}),
                )
            }
        )
        self.extend(RecallResult(), plan=versioned)[1].assert_not_called()
        extra, _, notes = self.extend(
            RecallResult(
                candidates=[sample(2, found=True)],
                notes={"source_check_error": "changed"},
            )
        )
        self.assertEqual(extra, [])
        self.assertEqual(notes["chapters"]["errors"], 1)


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    failures = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - failures} passed, {failures} failed")
    raise SystemExit(bool(failures))
