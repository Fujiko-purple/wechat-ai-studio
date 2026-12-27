"""Account media library and explicit local file upload."""

import json
import sqlite3
from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response

from ...ontology import media_assets as assets
from ...storage.worklog import Conflict
from .. import data_media

router = APIRouter()


def respond(call):
    try:
        return JSONResponse(call(), headers={"Cache-Control": "no-store"})
    except assets.MediaError as exc:
        return JSONResponse({"error": str(exc)}, status_code=exc.status)
    except Conflict as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
        return JSONResponse({"error": "素材读取或保存失败，请核对账号与素材库。"}, status_code=400)


@router.get("/media", response_class=HTMLResponse)
def page(request: Request):
    state = request.app.state
    return state.templates.TemplateResponse(request, "media.html", state.context(request, assistant=True),
        headers={"Cache-Control": "no-store"})


@router.post("/api/media/{action}")
def api(request: Request, action: str, payload: dict):
    return respond(lambda: data_media.dispatch(request.app.state.cfg, action, payload))


@router.post("/api/media-upload")
def upload(request: Request, account: int = Form(...), value: str = Form(...), file: UploadFile = File(...)):
    def save():
        data = file.file.read(assets.MAX_BYTES + 1)
        with data_media.connection(request.app.state.cfg, write=True) as world:
            return assets.add(world, account, data, json.loads(value))
    try:
        return respond(save)
    finally:
        file.file.close()


@router.get("/api/media/{account}/{uid}/image")
def image(request: Request, account: int, uid: str):
    try:
        with data_media.connection(request.app.state.cfg) as world:
            row = assets.asset(world, account, uid)
            return Response(content=row["data"], media_type=row["mime"],
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
    except (assets.MediaError, ValueError, sqlite3.Error):
        return Response(status_code=404)


@router.get("/api/media-legacy/{account}/{source}/{uid}/image")
def legacy_image(request: Request, account: int, source: str, uid: str):
    try:
        with data_media.connection(request.app.state.cfg) as world:
            rows, _ = data_media.legacy(request.app.state.cfg, world, account, source)
            row = next((r for r in rows if r["id"] == uid), None)
            if row is None:
                return Response(status_code=404)
            with row["file"].open("rb") as file:
                data = file.read(assets.MAX_BYTES + 1)
            shape = assets.inspect(data)
            return Response(content=data, media_type=shape["mime"], headers={"Cache-Control": "no-store"})
    except (assets.MediaError, ValueError, OSError, sqlite3.Error):
        return Response(status_code=404)
