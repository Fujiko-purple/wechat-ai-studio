"""Local, authenticated governance workbench. GET never schedules work."""

import sqlite3

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ...curator.manual import Manual, Problem
from ...ontology.draft_policy import DraftError
from ...ontology.classification_registry import ClassificationError
from ...ontology.field_templates import TemplateError
from ...ontology.records import RecordError
from ...ontology.reorganization import ReorgError
from ...curator.task_reorganization import CandidateError
from ...curator.reorg_index import ReorgIndexError
from ..data_bookshelf import passage_href

router = APIRouter()


@router.get("/govern", response_class=HTMLResponse)
def govern(request: Request):
    state = request.app.state
    return state.templates.TemplateResponse(request, "govern.html", state.context(request))


@router.post("/api/govern/{action}")
def govern_api(request: Request, action: str, payload: dict):
    try:
        service = Manual(request.app.state.cfg)
        result = service.request(action, payload)
        if action == "event" and result["event"].get("tool") == "read_passage":
            fragment = result.get("output")
            if (isinstance(fragment, dict) and fragment.get("chapter_text")
                    and fragment.get("found") and not fragment.get("redacted")):
                offset = fragment.get("hit")
                result["reader"] = passage_href(
                    fragment.get("work_id"), fragment.get("id"),
                    fragment.get("start") if offset is None else offset,
                    fragment.get("hit_length") or len(fragment.get("text") or ""),
                    fragment.get("version"))
        return JSONResponse(result)
    except Problem as exc:
        return JSONResponse({"error": str(exc)}, status_code=exc.status)
    except DraftError as exc:
        return JSONResponse({"error": str(exc), "code": exc.code}, status_code=409)
    except (ClassificationError, TemplateError, RecordError, ReorgError, CandidateError, ReorgIndexError) as exc:
        return JSONResponse({"error": str(exc), "code": exc.code}, status_code=exc.status)
    except (sqlite3.Error, OSError):
        return JSONResponse(
            {"error": "无法访问工作记录或知识库。请核对存储状态，送审前先刷新。"}, status_code=503
        )
