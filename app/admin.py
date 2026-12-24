"""Admin UI — keys, usage and the corpus import pipeline (routes; HTML in ``admin_views.py``).

Served on a separate port (``ADMIN_PORT``, default 8081) that is meant to be
reachable from the hosting machine / LAN (not necessarily just localhost),
never via the public proxy. Protected by HTTP Basic auth with
``ADMIN_PASSWORD`` (any username). Every mutating route additionally requires
a same-origin ``Origin`` header against CSRF.

Three areas:

* ``/`` — API keys and their rate-limit level.
* ``/usage`` — call counts and the call log (``app/calllog.py``).
* ``/import`` — chunked pack upload, pack library, and import jobs. The wire
  contract for every ``/import/...`` route is docs/IMPORT-API.md; this module
  implements it exactly, calling ``app/uploads.py`` (owned here) for upload
  and pack storage and ``app/import_service.py`` (owned elsewhere — see
  docs/IMPORT-PIPELINE-PLAN.md §6) for job execution.
"""

from __future__ import annotations

import base64
import os
import secrets
import time
from pathlib import Path

import anyio
import requests
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from . import (admin_views as views, calllog, import_service, keystore, qdrant_auth, ratelimit,
               uploads)

_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
_PUBLIC_URL = os.environ.get("PUBLIC_URL", "https://qdrant.example.com").rstrip("/")
# Matches app/jobs.py's own ``jobs_dir()`` — both sides must agree on where a
# job's report.md lives. Read directly rather than importing app.jobs: the
# seam this module calls is import_service, and the report file's location is
# a documented disk convention (docs/IMPORT-API.md §4), not a seam function.
_JOBS_DIR = os.environ.get("JOBS_DIR", "/data/jobs")
_STATIC_DIR = Path(__file__).parent / "static"
_STATIC = {"import.js": "text/javascript", "admin.js": "text/javascript", "admin.css": "text/css"}

_STAGES = ["open", "contract", "probe", "preflight", "snapshot", "undo",
           "upsert", "indexes", "verify", "report"]


def _authorized(request: Request) -> bool:
    if not _PASSWORD:
        return False
    raw = request.headers.get("authorization", "")
    if not raw.lower().startswith("basic "):
        return False
    try:
        _, _, pw = base64.b64decode(raw[6:]).decode().partition(":")
    except Exception:
        return False
    return secrets.compare_digest(pw, _PASSWORD)


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if origin is None:  # non-browser clients (curl) send none
        return True
    return origin.split("://", 1)[-1] == request.headers.get("host")


def _challenge() -> Response:
    msg = "Unauthorized" if _PASSWORD else "ADMIN_PASSWORD is not set — admin UI disabled"
    return Response(msg, status_code=401, headers={"WWW-Authenticate": 'Basic realm="qdrant-mcp admin"'})


def _guard(request: Request, mutating: bool = False) -> Response | None:
    """Common auth/CSRF check for a route. Returns a Response to short-circuit
    with, or None to continue."""
    if not _authorized(request):
        return _challenge()
    if mutating and not _same_origin(request):
        return Response("Bad origin", status_code=403)
    return None


def _operator(request: Request) -> str:
    """Best-effort operator name for job records: the Basic-auth username
    (the password is shared, but nothing stops an operator entering their own
    name as the username), falling back to "admin"."""
    raw = request.headers.get("authorization", "")
    if raw.lower().startswith("basic "):
        try:
            user, _, _ = base64.b64decode(raw[6:]).decode().partition(":")
            if user.strip():
                return user.strip()
        except Exception:
            pass
    return "admin"


def _err(code: str, detail: str, status: int = 400) -> Response:
    return JSONResponse({"error": code, "detail": detail}, status_code=status)


async def _json_body(request: Request) -> dict:
    try:
        data = await request.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


# ── key management ──────────────────────────────────────────────────────────

def _keys(new_key: tuple[str, str] | None = None, error: str = "") -> HTMLResponse:
    return HTMLResponse(views.keys_page(
        keystore.list_keys(), keystore.oauth_sessions(),
        calllog.totals_by_key(time.time() - 86400), _PUBLIC_URL, new_key=new_key, error=error))


async def index(request: Request) -> Response:
    if not _authorized(request):
        return _challenge()
    return _keys()


async def create_key(request: Request) -> Response:
    if not _authorized(request):
        return _challenge()
    if not _same_origin(request):
        return Response("Bad origin", status_code=403)
    name = str((await request.form()).get("name", ""))
    try:
        key = keystore.create(name)
    except Exception as exc:  # empty or duplicate name
        msg = "A key with that name already exists." if "UNIQUE" in str(exc) else str(exc)
        return _keys(error=msg)
    return _keys(new_key=(name.strip(), key))


async def revoke_key(request: Request) -> Response:
    if not _authorized(request):
        return _challenge()
    if not _same_origin(request):
        return Response("Bad origin", status_code=403)
    keystore.revoke(int(request.path_params["key_id"]))
    return RedirectResponse("/", status_code=303)


async def delete_key(request: Request) -> Response:
    if not _authorized(request):
        return _challenge()
    if not _same_origin(request):
        return Response("Bad origin", status_code=403)
    keystore.delete(int(request.path_params["key_id"]))
    return RedirectResponse("/", status_code=303)


async def limit_key(request: Request) -> Response:
    if (resp := _guard(request, mutating=True)) is not None:
        return resp
    level = str((await request.form()).get("level", ""))
    if level not in ratelimit.LEVELS:
        return Response("Unknown limit level", status_code=400)
    keystore.set_limit(int(request.path_params["key_id"]), level)
    return RedirectResponse("/", status_code=303)


# ── usage + call log ─────────────────────────────────────────────────────────

def _int(value: str | None) -> int | None:
    # 2**63: SQLite's integer range
    return int(value) if value and value.isascii() and value.isdigit() and int(value) < 2**63 else None


async def usage_page(request: Request) -> Response:
    if (resp := _guard(request)) is not None:
        return resp
    q = request.query_params
    span = q.get("range") if q.get("range") in views.RANGES else "7d"
    outcome = q.get("outcome", "") if q.get("outcome") in calllog.OUTCOMES else ""
    flt = {"key_id": _int(q.get("key")), "tool": q.get("tool", "")[:64], "outcome": outcome}

    def build() -> str:
        _, seconds, bucket = views.RANGES[span]
        now = time.time()
        # Whole buckets only, so that the first bar is not cut off.
        since = (int(now // bucket) - seconds // bucket + 1) * bucket
        rows, more = calllog.calls(since=since, before_id=_int(q.get("before")), **flt)
        return views.usage_page(calllog.usage(since, bucket, now=now, **flt), rows, more,
                                calllog.known_names(), span, flt)

    return HTMLResponse(await anyio.to_thread.run_sync(build))


# ── store status (page header) ───────────────────────────────────────────────

def _store_status() -> dict:
    url = os.environ.get("QDRANT_URL", "http://localhost:6333").rstrip("/")
    out = {"url": url, "api_key": bool(qdrant_auth.api_key()), "ok": False}
    try:
        r = requests.get(f"{url}/collections", headers=qdrant_auth.headers(), timeout=5)
    except requests.RequestException:
        return {**out, "detail": "Qdrant not reachable"}
    if r.status_code in (401, 403):
        return {**out, "detail": "Qdrant refuses access"}
    if r.status_code != 200:
        return {**out, "detail": f"Qdrant answers HTTP {r.status_code}"}
    return {**out, "ok": True, "detail": "Qdrant connected"}


async def status(request: Request) -> Response:
    if (resp := _guard(request)) is not None:
        return resp
    return JSONResponse(await anyio.to_thread.run_sync(_store_status))


# ── import: page + static assets ────────────────────────────────────────────

async def import_page(request: Request) -> Response:
    if not _authorized(request):
        return _challenge()
    return HTMLResponse(views.import_page(_STAGES))


async def static_file(request: Request) -> Response:
    if not _authorized(request):
        return _challenge()
    name = request.path_params["name"]
    if name not in _STATIC:
        return Response("not found", status_code=404)
    # no-cache: a redeployed asset must reach an already-open admin tab
    return Response((_STATIC_DIR / name).read_text(encoding="utf-8"), media_type=_STATIC[name],
                    headers={"Cache-Control": "no-cache"})


# ── import: uploads ──────────────────────────────────────────────────────────

async def upload_create(request: Request) -> Response:
    if (resp := _guard(request, mutating=True)) is not None:
        return resp
    body = await _json_body(request)
    try:
        rec = uploads.create(body.get("name"), body.get("size"), body.get("sha256"))
    except uploads.UploadError as exc:
        return _err(exc.code, exc.detail, exc.status)
    return JSONResponse({
        "upload_id": rec["upload_id"], "part_size": rec["part_size"], "received": rec["received"],
    })


async def upload_put_part(request: Request) -> Response:
    if (resp := _guard(request, mutating=True)) is not None:
        return resp
    upload_id = request.path_params["upload_id"]
    n = request.path_params["n"]
    try:
        result = await uploads.write_part(upload_id, n, request.stream())
    except uploads.UploadError as exc:
        return _err(exc.code, exc.detail, exc.status)
    return JSONResponse(result)


async def upload_status(request: Request) -> Response:
    if (resp := _guard(request)) is not None:
        return resp
    try:
        return JSONResponse(uploads.status(request.path_params["upload_id"]))
    except uploads.UploadError as exc:
        return _err(exc.code, exc.detail, exc.status)


async def upload_complete(request: Request) -> Response:
    if (resp := _guard(request, mutating=True)) is not None:
        return resp
    try:
        return JSONResponse(uploads.complete(request.path_params["upload_id"]))
    except uploads.UploadError as exc:
        return _err(exc.code, exc.detail, exc.status)


async def upload_delete(request: Request) -> Response:
    if (resp := _guard(request, mutating=True)) is not None:
        return resp
    try:
        uploads.delete(request.path_params["upload_id"])
    except uploads.UploadError as exc:
        return _err(exc.code, exc.detail, exc.status)
    return Response(status_code=204)


# ── import: packs ────────────────────────────────────────────────────────────

def _safe_list_jobs() -> list[dict]:
    try:
        return import_service.list_jobs()
    except Exception:
        return []


async def packs_list(request: Request) -> Response:
    if (resp := _guard(request)) is not None:
        return resp
    packs = uploads.list_packs()
    by_pack: dict[str, list[str]] = {}
    for job in _safe_list_jobs():
        by_pack.setdefault(job.get("pack_id"), []).append(job.get("job_id"))
    for p in packs:
        p["imported_by"] = by_pack.get(p["pack_id"], [])
    return JSONResponse({"packs": packs})


async def packs_get(request: Request) -> Response:
    if (resp := _guard(request)) is not None:
        return resp
    try:
        return JSONResponse(uploads.get_pack(request.path_params["pack_id"]))
    except uploads.UploadError as exc:
        return _err(exc.code, exc.detail, exc.status)


async def packs_delete(request: Request) -> Response:
    if (resp := _guard(request, mutating=True)) is not None:
        return resp
    pack_id = request.path_params["pack_id"]
    for job in _safe_list_jobs():
        if job.get("pack_id") == pack_id and job.get("status") == "running":
            return _err("busy", f"job {job.get('job_id')} is running against this pack", 409)
    try:
        uploads.delete_pack(pack_id)
    except uploads.UploadError as exc:
        return _err(exc.code, exc.detail, exc.status)
    return Response(status_code=204)


# ── import: jobs ─────────────────────────────────────────────────────────────
#
# import_service's job-lookup functions (get_job/cancel/resume/rollback/
# restore_snapshot) all bottom out in app.jobs.load(), which raises
# FileNotFoundError for an unknown job_id rather than returning None — and
# start_job/resume/rollback/restore_snapshot raise import_service.Busy when
# the one global import lock is held by another job. _map_exc turns those
# (plus a plain ValueError for a bad request the seam rejects, e.g. resuming
# a job that isn't 'interrupted') into the {"error","detail"} shape every
# other route in this file already uses.

def _map_exc(exc: Exception) -> tuple[str, str, int]:
    if isinstance(exc, import_service.Busy):
        return "busy", str(exc), 409
    if isinstance(exc, FileNotFoundError):
        return "not_found", str(exc), 404
    if isinstance(exc, ValueError):
        return "bad_request", str(exc), 400
    return "error", str(exc), 500


async def jobs_create(request: Request) -> Response:
    if (resp := _guard(request, mutating=True)) is not None:
        return resp
    body = await _json_body(request)
    pack_id = body.get("pack_id")
    mode = body.get("mode")
    allow_overwrite = bool(body.get("allow_overwrite", False))
    allow_same_title = bool(body.get("allow_same_title", False))
    if not pack_id or mode not in ("dry-run", "apply"):
        return _err("bad_request", "pack_id and mode ('dry-run'|'apply') are required")
    try:
        job_id = import_service.start_job(pack_id, mode, allow_overwrite, _operator(request),
                                          allow_same_title=allow_same_title)
    except Exception as exc:
        code, detail, status = _map_exc(exc)
        return _err(code, detail, status)
    return JSONResponse({"job_id": job_id}, status_code=202)


# ── import: book delete ──────────────────────────────────────────────────────

def _book_label(b: dict) -> str:
    return f"{str(b.get('lang') or '').strip()}:{str(b.get('book_code') or '').strip()}"


async def books_describe(request: Request) -> Response:
    if (resp := _guard(request)) is not None:
        return resp
    lang = request.query_params.get("lang", "").strip()
    codes = [c.strip() for c in request.query_params.get("codes", "").split(",") if c.strip()]
    try:
        books = import_service.describe_books([{"lang": lang, "book_code": c} for c in codes])
    except Exception as exc:
        code, detail, status = _map_exc(exc)
        return _err(code, detail, status)
    return JSONResponse({"books": books})


async def deletes_create(request: Request) -> Response:
    if (resp := _guard(request, mutating=True)) is not None:
        return resp
    body = await _json_body(request)
    books = body.get("books")
    if not isinstance(books, list) or not books:
        return _err("bad_request", "books must be a non-empty list of {lang, book_code}")
    want = ",".join(_book_label(b) for b in books if isinstance(b, dict))
    if body.get("confirm") != want:
        return _err("confirm_mismatch", f"confirm must equal {want!r}", 400)
    try:
        job_id = import_service.start_delete(books, _operator(request),
                                             allow_paired=bool(body.get("allow_paired", False)))
    except Exception as exc:
        code, detail, status = _map_exc(exc)
        return _err(code, detail, status)
    return JSONResponse({"job_id": job_id}, status_code=202)


async def jobs_list(request: Request) -> Response:
    if (resp := _guard(request)) is not None:
        return resp
    return JSONResponse({"jobs": _safe_list_jobs()})


async def jobs_get(request: Request) -> Response:
    if (resp := _guard(request)) is not None:
        return resp
    try:
        job = import_service.get_job(request.path_params["job_id"])
    except FileNotFoundError:
        return _err("not_found", "no such job", 404)
    return JSONResponse(job)


async def jobs_log(request: Request) -> Response:
    if (resp := _guard(request)) is not None:
        return resp
    job_id = request.path_params["job_id"]
    try:
        import_service.get_job(job_id)  # existence check
    except FileNotFoundError:
        return _err("not_found", "no such job", 404)
    try:
        after = int(request.query_params.get("after", 0) or 0)
    except ValueError:
        after = 0
    return JSONResponse(import_service.read_log(job_id, after))


async def jobs_report(request: Request) -> Response:
    if (resp := _guard(request)) is not None:
        return resp
    job_id = request.path_params["job_id"]
    path = Path(_JOBS_DIR) / job_id / "report.md"
    if not path.exists():
        return _err("not_found", "no report for this job", 404)
    return Response(path.read_text(encoding="utf-8"), media_type="text/markdown")


async def _job_action(request: Request, fn, ok_status: str) -> Response:
    job_id = request.path_params["job_id"]
    try:
        fn(job_id)
    except Exception as exc:
        code, detail, status = _map_exc(exc)
        return _err(code, detail, status)
    return JSONResponse({"status": ok_status})


async def jobs_cancel(request: Request) -> Response:
    if (resp := _guard(request, mutating=True)) is not None:
        return resp
    return await _job_action(request, import_service.cancel, "cancelling")


async def jobs_resume(request: Request) -> Response:
    if (resp := _guard(request, mutating=True)) is not None:
        return resp
    return await _job_action(request, import_service.resume, "running")


async def jobs_rollback(request: Request) -> Response:
    if (resp := _guard(request, mutating=True)) is not None:
        return resp
    job_id = request.path_params["job_id"]
    try:
        job = import_service.get_job(job_id)
    except FileNotFoundError:
        return _err("not_found", "no such job", 404)
    body = await _json_body(request)
    if body.get("confirm") != job_id:
        return _err("confirm_mismatch", "confirm must equal the job id", 400)
    try:
        import_service.rollback(job_id)
    except Exception as exc:
        code, detail, status = _map_exc(exc)
        return _err(code, detail, status)
    return JSONResponse({"status": "rolling_back"})


async def jobs_restore_snapshot(request: Request) -> Response:
    if (resp := _guard(request, mutating=True)) is not None:
        return resp
    job_id = request.path_params["job_id"]
    try:
        job = import_service.get_job(job_id)
    except FileNotFoundError:
        return _err("not_found", "no such job", 404)
    snap = (job.get("snapshot") or {}).get("name")
    body = await _json_body(request)
    if not snap or body.get("confirm") != snap:
        return _err("confirm_mismatch", "confirm must equal the snapshot name", 400)
    try:
        import_service.restore_snapshot(job_id)
    except Exception as exc:
        code, detail, status = _map_exc(exc)
        return _err(code, detail, status)
    return JSONResponse({"status": "restoring"})


app = Starlette(routes=[
    Route("/", index),
    Route("/keys", create_key, methods=["POST"]),
    Route("/keys/{key_id:int}/revoke", revoke_key, methods=["POST"]),
    Route("/keys/{key_id:int}/delete", delete_key, methods=["POST"]),
    Route("/keys/{key_id:int}/limit", limit_key, methods=["POST"]),
    Route("/usage", usage_page),
    Route("/status", status),

    Route("/import", import_page),
    Route("/static/{name}", static_file),

    Route("/import/uploads", upload_create, methods=["POST"]),
    Route("/import/uploads/{upload_id}/parts/{n:int}", upload_put_part, methods=["PUT"]),
    Route("/import/uploads/{upload_id}", upload_status, methods=["GET"]),
    Route("/import/uploads/{upload_id}/complete", upload_complete, methods=["POST"]),
    Route("/import/uploads/{upload_id}", upload_delete, methods=["DELETE"]),

    Route("/import/packs", packs_list, methods=["GET"]),
    Route("/import/packs/{pack_id}", packs_get, methods=["GET"]),
    Route("/import/packs/{pack_id}", packs_delete, methods=["DELETE"]),

    Route("/import/books", books_describe, methods=["GET"]),
    Route("/import/deletes", deletes_create, methods=["POST"]),

    Route("/import/jobs", jobs_create, methods=["POST"]),
    Route("/import/jobs", jobs_list, methods=["GET"]),
    Route("/import/jobs/{job_id}", jobs_get, methods=["GET"]),
    Route("/import/jobs/{job_id}/log", jobs_log, methods=["GET"]),
    Route("/import/jobs/{job_id}/report", jobs_report, methods=["GET"]),
    Route("/import/jobs/{job_id}/cancel", jobs_cancel, methods=["POST"]),
    Route("/import/jobs/{job_id}/resume", jobs_resume, methods=["POST"]),
    Route("/import/jobs/{job_id}/rollback", jobs_rollback, methods=["POST"]),
    Route("/import/jobs/{job_id}/restore-snapshot", jobs_restore_snapshot, methods=["POST"]),
])
