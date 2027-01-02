# Import API — wire contract

The interface between the import service (`app/import_service.py`, `app/jobs.py`)
and the admin UI (`app/admin.py`, `app/static/import.js`). Both sides build against
**this document**; neither invents a field.

All routes live in the **admin app** (`ADMIN_PORT`, default 8081), behind the existing
`_authorized()` HTTP Basic check and, for every mutating method, `_same_origin()`.
Responses are JSON unless stated. Errors are
`{"error": "<code>", "detail": "<human sentence>"}` with a 4xx/5xx status.

---

## 1. Upload

Packs are large by design, so the browser slices the file and no single request is
long. Parts must arrive in order; a gap is rejected.

| Method | Path | Body | Returns |
|---|---|---|---|
| `POST` | `/import/uploads` | `{"name": str, "size": int, "sha256": str}` | `{"upload_id": str, "part_size": int, "received": 0}` |
| `PUT` | `/import/uploads/{upload_id}/parts/{n}` | raw bytes (`application/octet-stream`), `n` is 0-based | `{"received": int, "bytes": int}` |
| `GET` | `/import/uploads/{upload_id}` | — | `{"upload_id", "name", "size", "bytes", "received", "part_size", "complete": bool}` |
| `POST` | `/import/uploads/{upload_id}/complete` | — | `{"pack_id": str, "manifest": {...}}` |
| `DELETE` | `/import/uploads/{upload_id}` | — | `204` |

- `part_size` is **8 MiB** (`8 * 1024 * 1024`).
- `complete` verifies total size and sha256 against what `POST /import/uploads`
  declared. Mismatch → `400 {"error": "checksum_mismatch"}` and the staging file is
  discarded.
- On success the file moves to `/data/packs/{pack_id}.sopack` and `complete` returns
  the parsed manifest so the UI can show what is about to be imported **before** a job
  is created.
- `GET` is what makes an interrupted upload resumable: the client resends from
  `received`.
- Uploads not completed within 24 h are pruned.

## 2. Packs

| Method | Path | Returns |
|---|---|---|
| `GET` | `/import/packs` | `{"packs": [{"pack_id", "name", "bytes", "uploaded_at", "profile", "points", "books", "imported_by": [job_id, …]}]}` |
| `GET` | `/import/packs/{pack_id}` | one pack incl. its full `manifest` |
| `DELETE` | `/import/packs/{pack_id}` | `204`; refuses with `409` if a job referencing it is `running` |

## 3. Jobs

| Method | Path | Body | Returns |
|---|---|---|---|
| `POST` | `/import/jobs` | `{"pack_ids": [str, …], "mode": "dry-run"\|"apply", "allow_overwrite": bool, "allow_same_title": bool}` (both flags optional, default `false`; `"pack_id": str` is accepted for one pack) | `{"job_id": str}` (202) |
| `GET` | `/import/jobs` | — | `{"jobs": [<job summary>, …]}` newest first |
| `GET` | `/import/jobs/{job_id}` | — | `<job>` (full) |
| `GET` | `/import/jobs/{job_id}/log?after={seq}` | — | `{"events": [<event>, …], "next": int}` |
| `GET` | `/import/jobs/{job_id}/report` | — | `text/markdown` |
| `POST` | `/import/jobs/{job_id}/cancel` | — | `{"status": "cancelling"}` |
| `POST` | `/import/jobs/{job_id}/resume` | — | `{"status": "running"}`; only from `interrupted`, and not if it was interrupted during a rollback |
| `POST` | `/import/jobs/{job_id}/rollback` | `{"confirm": "<job_id>"}` | `{"status": "rolling_back"}` |
| `POST` | `/import/jobs/{job_id}/restore-snapshot` | `{"confirm": "<snapshot name>"}` | `{"status": "restoring"}` |

`POST /import/jobs` returns `409 {"error": "busy"}` if another job is running — there
is one global import lock and never two concurrent imports.

**Several packs in one job.** `pack_ids` are imported in order as one all-or-nothing job: the same
flags apply to all, every pack must pass `open`, `probe` and `preflight` before anything is written,
and one snapshot covers them. They must have the same `profile` (`400` otherwise), because a
snapshot covers one collection. `preflight` also compares the packs with each other: the same book
in two packs is refused, and the same title under two codes needs `allow_same_title`.

**A failed or cancelled import is rolled back automatically**, whatever its number of packs, if it
had begun to write. The job keeps its status (`failed` / `cancelled`) and error, and
`rollback.performed_at` is set. If that rollback fails too (e.g. Qdrant is down),
`rollback.available` stays `true` and `POST …/rollback` repeats it. If the server process dies, the job
becomes `interrupted`: the operator resumes it or rolls it back.

**Book identity is decided here, from the store** — the client (`sopack`) knows
nothing about what is imported. `preflight` checks every book in the pack:

| Store state | Verdict | Override |
|---|---|---|
| `book_code`+`lang` held by a different `slug` | refused: a different work claims the code | none |
| `book_code`+`lang` held by the same `slug` | re-index; its existing point ids need overwriting | `allow_overwrite` |
| new `book_code`, but its `title` (and `author`, when both known) is live under another code | refused: most likely the same work under a stale code | `allow_same_title` (a separate volume or edition) |
| new `book_code`, title not live | new book | — |

Every `sop` point carries its `title` (and `corpus`, `author`, `year`, `book_pair`,
`page_kind`), so the same-title check covers every corpus. Besides identity, `preflight`
requires a `title` per book and a `book_pair` that is a plain English code (no `/`;
English books without one get their own code). A book with no `corpus` is imported as
`corpus: "egw"` (author defaults to Ellen G. White) — the legacy rule of packs built
before 2026-10-04 — and `preflight` lists every book it stamps this way. A pack's
`titles.json` is ignored.

Destructive routes require the `confirm` field to equal the value named above; a
mismatch is `400 {"error": "confirm_mismatch"}`. This is the UI's typed confirmation.

### Book delete

| Method | Path | Body | Returns |
|---|---|---|---|
| `GET` | `/import/books?lang=en&codes=BAB,MON` | — | `{"books": [{"lang", "book_code", "points", "title", "author", "year", "corpus", "paired": ["es:BAB", …]}]}` |
| `POST` | `/import/deletes` | `{"books": [{"lang", "book_code"}, …], "confirm": "en:BAB,en:MON", "allow_paired": bool}` | `{"job_id": str}` (202) |

Removes every point of each `lang` + `book_code` (e.g. a stale copy left live after the same
work was imported under its proper code). `confirm` is the books as `lang:code`, comma-joined
in request order. It runs as an ordinary job (`"kind": "delete"`, `"pack_id": null`, under the
same lock) with its own stages:
`preflight · snapshot · undo · delete · verify · report`.
`preflight` refuses a book with no points, and an English book that a live translation names
as its `book_pair` unless `allow_paired`. `undo` captures every point (payload and vector)
before anything is deleted, so `POST /import/jobs/{job_id}/rollback` re-inserts the books
exactly. The job carries `books` and `allow_paired`; `counts` is `{"deleted", "books"}`.

### Job object

```jsonc
{
  "job_id": "2026-09-22T10-14-03-ab12",
  "pack_id": "…",                       // null when the job has several packs
  "packs": [{"pack_id": "…", "name": "wdys.sopack"}],
  "mode": "apply",
  "profile": "sop",
  "collection": "sop",
  "status": "running",
  "stage": "upsert",
  "created_at": "2026-09-22T10:14:03Z",
  "started_at": "…", "finished_at": null,
  "operator": "admin",
  "allow_overwrite": false,
  "allow_same_title": false,

  "stages": [
    {"name": "open",      "status": "ok",      "started_at": "…", "finished_at": "…", "detail": "300 points, profile sop"},
    {"name": "contract",  "status": "ok",      "detail": "…"},
    {"name": "probe",     "status": "ok",      "detail": "8 canaries, worst cosine 1.00000"},
    {"name": "preflight", "status": "ok",      "detail": "51 new book_codes, 0 overwrites"},
    {"name": "snapshot",  "status": "ok",      "detail": "sop-2026-09-22-10-14-05.snapshot"},
    {"name": "undo",      "status": "skipped", "detail": "no overwrites"},
    {"name": "upsert",    "status": "running", "detail": "18432/60412"},
    {"name": "indexes",   "status": "pending"},
    {"name": "verify",    "status": "pending"},
    {"name": "report",    "status": "pending"}
  ],

  "progress": {"points_total": 60412, "points_written": 18432, "batches": 144},
  "snapshot": {"name": "sop-2026-09-22-10-14-05.snapshot", "size": 3821991234},
  "counts": {"created": 0, "overwritten": 0, "books": 51},
  "error": null,
  "rollback": {"available": true, "performed_at": null}   // + "started_at" once a rollback began
}
```

`snapshot.deleted: true` means that the snapshot was removed (the newest 5 are kept); it can no
longer be restored.

`status` ∈ `queued · running · ok · failed · cancelled · interrupted · rolled_back`.
Stage `status` ∈ `pending · running · ok · failed · skipped`.

Stage names, in order, are exactly:
`open · contract · probe · preflight · snapshot · undo · upsert · indexes · verify · report`

`verify` also checks that the stored points carry `title` and `corpus`. The `sop` payload
indexes are `lang`, `book_code`, `page`, `title`, `corpus` (+ `bible_refs`). After an apply
import, rollback or snapshot restore the server drops its cached book list.

### Log event (NDJSON, one per line in `log.ndjson`)

```jsonc
{"seq": 41, "ts": "2026-09-22T10:14:31Z", "stage": "upsert",
 "level": "info", "msg": "batch 144/473 ok", "data": {"written": 18432}}
```

`level` ∈ `debug · info · warn · error`. `seq` is monotonic from 0 and is what
`?after=` filters on, so the UI polls without re-reading the whole log.

---

## 4. Job directory on disk

```
/data/jobs/{job_id}/
  job.json                the object above, rewritten atomically on every change
  log.ndjson              append-only
  undo.jsonl              {"id", "payload", "vector"} of every point overwritten
  created_ids.txt         one point id per line — the exact rollback set, complete before the first write
  report.md
```

Atomic write = write `job.json.tmp`, `os.replace`. A reader must never see a partial
file.

## 5. UI polling

The page polls `GET /import/jobs/{id}` every 1 s while `status` is `running`, and
`GET /import/jobs/{id}/log?after={next}` alongside it. It stops polling on a terminal
status. No websockets.
