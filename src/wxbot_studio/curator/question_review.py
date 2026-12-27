"""Operator-selected follow-up checks. One independent judgment per step, replayable by input hash."""

from __future__ import annotations

from ..ontology.draft_policy import digest
from ..search.plan import SearchPlan
from . import evidence_tools, semantic_trial as semantic, view_trials
from .manifest import Problem
from .workspace import dumps


def _choice(text, count, topic_count):
    value = semantic.parse(text, count, topic_count)
    return dict(
        action=value.action,
        picks=[dict(id=n, reason=why) for n, why in value.picks],
        views=list(value.views),
    )


class QuestionReview:
    """Memory-only queue for one test_retrieval comparison, never a second background task."""

    def __init__(self, inventory, index, saved, driver, spec):
        self.inventory, self.index, self.saved, self.driver = (
            inventory,
            index,
            saved,
            driver,
        )
        self.target, self.before = spec["object"], spec["end"]
        self.items = []
        self.saved_check = None
        self.started = False

    def start(self, experiment, materials):
        if self.started:
            raise Problem("每次任务只能对照一组问法。")
        self.started = True
        positives = negatives = 0
        for i, case in enumerate(experiment["cases"], 1):
            if case["positive"]:
                positives += 1
            else:
                negatives += 1
            if (case["positive"] and positives > 2) or negatives > 1:
                continue
            context = case.get("context", "")
            question = case["text"]
            trial = materials[(question, context) if context else question]
            cards = list(trial.raw.values())
            if context:
                extra = materials[(question, context, "pool")]
                cards = semantic.scenario_pool(cards, extra)
            self.items.append(
                dict(
                    case=i,
                    row=case,
                    trial=trial,
                    cards=cards,
                    stage=1,
                    extra=0,
                    views=[],
                )
            )

    def pending(self):
        if not self.items:
            return None
        current = self.items[0]
        return dict(case=current["case"], stage=current["stage"])

    def run(self, args, replay):
        if not self.items or args != self.pending():
            raise Problem("只能按本次确认的问法依次核对。")
        self.saved_check = None
        job = self.items[0]
        question, cards = job["row"]["text"], job["cards"]
        inv = self.inventory.verified()
        if any(
            c.msg_uid
            or c.channel.value != "fts"
            or view_trials._object(c) not in inv.rows
            or inv.rows[view_trials._object(c)]["kind"] not in evidence_tools.SEARCHABLE
            for c in cards
        ):
            raise Problem("本次对照仅允许可见的静态目录候选。", 403)
        recent = job["row"].get("context", "")
        topics = []
        if job["stage"] == 1:
            job["catalogue"] = {}
            topics = self.saved.review_topics(
                question=question,
                recent=recent,
                candidates=cards,
                stats=job["catalogue"],
            )
        if not topics and not cards:
            return self._unavailable(job, "没有可供对照的候选材料或分类线索。")
        try:
            payload = semantic.request(
                question,
                recent,
                cards,
                topics,
                inv.scope,
                self.before,
                scenario=bool(recent),
            )
        except ValueError:
            return self._unavailable(job, "材料不适用于本次语义对照。")
        token = digest(
            [
                payload,
                [c.identity for c in cards],
                [(t["key"], t["version"]) for t in topics],
            ]
        )
        if replay is not None:
            check = replay.get("review") or {}
            if token != check.get("stamp"):
                raise Problem("上次语义选材的材料或范围发生变化。", 409)
            selected = check.get("selection")
            if selected is not None:
                selected = _choice(dumps(selected), len(cards), len(topics))
        else:
            # The operator sees the numbered reference table. The model only sees anonymous ordinal IDs.
            info = dict(
                catalogue=job["catalogue"],
                simulated_context=recent,
                question=question,
                materials=[
                    dict(
                        id=i,
                        title=c.title[:90],
                        excerpt=c.snippet[:220],
                        object=view_trials._object(c),
                        shortened=len(c.snippet) > 220,
                    )
                    for i, c in enumerate(cards, 1)
                ],
                topics=[
                    dict(id=i, name=t["name"], version=t["version"])
                    for i, t in enumerate(topics, 1)
                ],
            )
            selected = self.driver.call(
                f"第 {job['case']} 题 · "
                + ("语义选材" if job["stage"] == 1 else "核对补查材料"),
                probe=payload,
                questions=info,
                probe_type="materials",
                decode=lambda text: _choice(text, len(cards), len(topics)),
            )
        self.saved_check = dict(stamp=token, selection=selected)
        if not selected:
            return self._unavailable(job, "模型未给出有效的选材编号，保留原检索。")
        decision = semantic.parse(dumps(selected), len(cards), len(topics))
        trial = semantic.compile_selection(
            job["trial"],
            cards,
            decision,
            question=question,
            plan=SearchPlan(intent="local", standalone_query=question),
            scope=inv.scope,
            recent=[],
        )
        result = evidence_tools._result(trial, self.target, inv)
        result.update(action=decision.action, status="ok", candidate_count=len(cards))
        if decision.views:
            selected_topics = [topics[i - 1] for i in decision.views]
            job["views"] = [
                dict(name=t["name"], version=t["version"], key=t["key"])
                for t in selected_topics
            ]
            self.saved.verify()
            try:
                with evidence_tools._read(inv.world), evidence_tools._read(self.index):
                    inv.verified()
                    extra = semantic.supplement(
                        inv.world,
                        self.index,
                        inv.scope,
                        self.before,
                        selected_topics,
                        cards,
                        question=f"{question} {recent}".strip(),
                    )
            except ValueError:
                return self._unavailable(job, "分类补查未完成，保留原检索。")
            if extra:
                job.update(stage=2, extra=len(extra), cards=cards + extra, first=result)
                return dict(
                    question=question,
                    selection=result,
                    views=job["views"],
                    summary=f"第 {job['case']} 题按分类补查到 {len(extra)} 个新片段，等待独立复核。",
                )
        result.update(
            views=job["views"], extra=job["extra"], first_pass=job.get("first")
        )
        additional = {c.identity for c in cards[-job["extra"]:]} if job["extra"] else set()
        result["extra_kept"] = len(additional.intersection(trial.included))
        message = "目标入选" if result["selected"] else "目标未入选"
        if job["views"]:
            message += f" · 补查新增 {job['extra']} 个片段，采用 {result['extra_kept']} 个"
        return self._finish(job, result, message)

    def _unavailable(self, job, reason):
        return self._finish(
            job,
            dict(
                status="unavailable",
                error=reason,
                views=job["views"],
                extra=job["extra"],
                first_pass=job.get("first"),
            ),
            reason,
        )

    def _finish(self, job, result, message):
        self.items.pop(0)
        result["catalogue"] = job["catalogue"]
        job["row"]["semantic"] = result
        return dict(
            question=job["row"]["text"],
            selection=result,
            summary=f"第 {job['case']} 题 · {message}",
        )
