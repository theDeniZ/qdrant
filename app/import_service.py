"""The corpus import stage machine (docs/IMPORT-PIPELINE-PLAN.md §6).

Stages, exactly in this order::

    open · contract · probe · preflight · snapshot · undo · upsert ·
    indexes · verify · report

A book-delete job (``kind: "delete"``, no pack) runs its own, shorter list::

    preflight · snapshot · undo · delete · verify · report

Its ``undo`` captures every point it is about to delete (payload and vector),
so the ordinary :func:`rollback` puts the books back exactly.

Book metadata (``title``, ``author``, ``year``, ``corpus``, ``book_pair``,
``page_kind``) travels on every point's payload — Qdrant is the only store of
it. Preflight refuses a ``sop`` pack whose books lack a title (a missing
corpus is the legacy "Ellen White" case and is stamped ``egw``), and verify
reads them back from the stored points.

Each stage asserts its own output and refuses to hand a half-result to the
next (R8). Public entry points for the admin UI::

    start_job(pack_ids, mode, allow_overwrite, operator, allow_same_title=False) -> job_id
    describe_books(books) -> list[dict]
    start_delete(books, operator, allow_paired=False) -> job_id
    get_job(job_id) -> dict
    list_jobs() -> list[dict]
    read_log(job_id, after) -> {"events": [...], "next": int}
    cancel(job_id)
    resume(job_id)
    rollback(job_id)
    restore_snapshot(job_id)

An import job carries one or more packs of the same profile. They pass every
stage together, so there is one snapshot and one undo ledger, and nothing is
written before every pack has passed ``preflight``. An import that fails or is
cancelled after its first write is rolled back as a whole (:func:`_finish`);
one whose process died is left ``interrupted``, to be resumed or rolled back.

Jobs run in a worker thread under the one global import lock
(``jobs.try_acquire_import_lock``). Every stage talks to the backend only
through ``ctx.adapter`` (``app/store_adapter.py``, M1: SOPACK-AUTONOMY.md
§3.3) — this module itself makes no HTTP calls and no longer imports
``requests``. Stdlib only, and must never import fastembed, onnxruntime,
numpy or qdrant_client (rule #5 of the brief). Packs are read through
``app.pack`` (stdlib-only reader); they are written by the Rust ``sopack``
CLI, never by this server.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import zipfile
from pathlib import Path

from .pack import contract
from .pack.format import PackError, PackReader

from . import jobs, snapshots, store_adapter

_TIMEOUT_S = float(os.environ.get("IMPORT_TIMEOUT_S", "60"))
_UPSERT_TIMEOUT_S = float(os.environ.get("IMPORT_UPSERT_TIMEOUT_S", "120"))
_MAX_RETRIES = 5
_BACKOFF_CAP_S = 60.0
_PREFLIGHT_BATCH = 512
_UPSERT_BATCH = 128
_UNDO_BATCH = 128
_ROLLBACK_DELETE_BATCH = 1000

# Stages that always re-run, even on resume — they are read-only against
# Qdrant and they rebuild transient state (`_Ctx.readers`, live vector config)
# that a fresh worker thread has no other way to recover after a process
# restart.
#
# `preflight` is deliberately NOT here: once it has reached 'ok' it has
# already written overwrite_ids.txt, which is what `allow_overwrite` was
# checked against. Re-deriving it on resume would compare the live
# collection against itself *after* this job's own (possibly-interrupted)
# upsert had already written some of those points, making a job's own prior
# writes look like a foreign overwrite and wrongly refuse a resume that
# should just continue (R5: "re-running a completed job is a no-op").
_ALWAYS_RERUN = {"open", "contract", "probe"}

# Book-level payload keys of a ``sop`` point — ``title``, ``author``, ``year``,
# ``corpus``, ``book_pair``, ``page_kind`` — each present whenever its value
# is known (Qdrant stores no nulls, so an unknown value is simply absent).
# ``book_pair`` is the book_code of the English original (the book's own code
# for an English book); ``corpus`` is one of ``egw`` · ``pioneers`` ·
# ``adventist`` · ``reference``. Every book must have a ``title``. Until
# 2026-10-04 the rule everywhere was "Ellen White's books carry no corpus", and
# packs built under it are still valid, so :func:`_normalized` reads a missing
# corpus as ``egw`` (and a missing author as Ellen G. White) — preflight lists
# every book it stamps that way. It also gives an English book its own code
# as ``book_pair``.
REQUIRED_BOOK_FIELDS = ("title", "corpus")
EGW_AUTHOR = "Ellen G. White"


def _normalized(meta: dict) -> dict:
    """*meta* (a manifest book entry or a point payload) with the legacy
    fills applied: no corpus means Ellen White (``corpus: "egw"``, and her name
    as author when none is given); an English book with no ``book_pair`` is
    paired with itself. Anything the pack does state is left exactly as is."""
    out = dict(meta)
    if not out.get("corpus"):
        out["corpus"] = "egw"
        out["author"] = out.get("author") or EGW_AUTHOR
    if out.get("lang") == "en" and not out.get("book_pair") and out.get("book_code"):
        out["book_pair"] = out["book_code"]
    return out


def _qdrant_url() -> str:
    return os.environ.get("QDRANT_URL", "http://localhost:6333").rstrip("/")


def _packs_dir() -> Path:
    return Path(os.environ.get("PACKS_DIR", "/data/packs"))


class StageFailure(Exception):
    """A stage refuses to hand a half-result to the next one. Fails the job."""

    def __init__(self, stage: str, msg: str):
        super().__init__(msg)
        self.stage = stage


class Busy(Exception):
    """Another import job is already running (one global import lock)."""


class Cancelled(Exception):
    """The job was asked to cancel mid-stage."""


# ── job context (transient, per worker-thread run; never persisted) ─────────

def _make_adapter() -> store_adapter.QdrantAdapter:
    """The adapter every real job uses. A separate function (rather than
    inlining ``store_adapter.QdrantAdapter(_qdrant_url())`` at each call site)
    so a future multi-backend deployment has one place to choose an adapter
    from job/profile config; for M1 there is exactly one backend."""
    return store_adapter.QdrantAdapter(_qdrant_url(), timeout_s=_TIMEOUT_S,
                                       upsert_timeout_s=_UPSERT_TIMEOUT_S)


class _Ctx:
    def __init__(self, job_id: str, adapter: store_adapter.StoreAdapter | None = None):
        job = jobs.load(job_id)
        self.job_id = job_id
        self.kind = job.get("kind", "import")
        self.books = job.get("books") or []
        self.allow_paired = bool(job.get("allow_paired", False))
        self.packs = jobs.packs_of(job)
        self.mode = job["mode"]
        self.collection = job["collection"]
        self.allow_overwrite = bool(job["allow_overwrite"])
        self.allow_same_title = bool(job.get("allow_same_title", False))
        self.profile = contract.get_profile(job["profile"])
        self.target_collection = (self.collection if self.mode == "apply"
                                  else f"{self.collection}__dryrun")
        self.readers: list[PackReader] = []     # filled by the open stage, in pack order
        self.adapter = adapter or _make_adapter()

    def books_by_pack(self) -> list[tuple[int, dict]]:
        """Every manifest book of the job, with the index of its pack."""
        return [(i, b) for i, r in enumerate(self.readers) for b in r.manifest.get("books") or []]

    def batches(self, size: int):
        """Every pack's points, one pack after the other."""
        for reader in self.readers:
            yield from reader.batches(size=size)

    @property
    def count(self) -> int:
        return sum(r.count for r in self.readers)

    def close(self) -> None:
        for reader in self.readers:
            reader.close()


def _check_cancel(job_id: str) -> None:
    if jobs.load(job_id).get("status") == "cancelling":
        raise Cancelled()


# ── stages ───────────────────────────────────────────────────────────────────

def _each_pack(ctx: _Ctx, job_id: str, stage: str, fn) -> list[str]:
    """``fn(i)`` for every pack; its details. Checks all packs before it
    refuses, so one run names every bad pack."""
    details, problems = [], []
    for i, pack in enumerate(ctx.packs):
        _check_cancel(job_id)
        label = f"{pack['name']}: " if len(ctx.packs) > 1 else ""
        try:
            detail = fn(i)
        except StageFailure as exc:
            problems.append(f"{label}{exc}")
            continue
        details.append(detail)
        if label:
            jobs.append_log(job_id, stage, "info", f"{label}{detail}")
    if problems:
        raise StageFailure(stage, "; ".join(problems))
    return details


def _open_pack(ctx: _Ctx, i: int) -> str:
    path = _packs_dir() / f"{ctx.packs[i]['pack_id']}.sopack"
    if not path.is_file():
        raise StageFailure("open", f"pack not found: {path}")
    try:
        reader = PackReader(path)
    except PackError as exc:
        raise StageFailure("open", str(exc)) from exc
    ctx.readers.append(reader)
    errors = reader.check()
    if errors:
        raise StageFailure("open", "; ".join(errors))
    return f"{reader.count} point(s), profile {reader.profile.name}"


def _stage_open(ctx: _Ctx, job_id: str) -> dict:
    details = _each_pack(ctx, job_id, "open", lambda i: _open_pack(ctx, i))
    if len(details) == 1:
        return {"detail": details[0]}
    return {"detail": f"{len(details)} packs, {ctx.count} point(s), profile {ctx.profile.name}"}


def _stage_contract(ctx: _Ctx, job_id: str) -> dict:
    try:
        ctx.adapter.ensure_collection(ctx.profile.name, contract.VECTOR_SIZE)
    except store_adapter.AdapterError as exc:
        raise StageFailure("contract", str(exc)) from exc
    return {"detail": f"live collection {ctx.collection!r} matches "
                      f"{store_adapter.QDRANT_VECTOR_NAME}/{contract.VECTOR_SIZE}/"
                      f"{store_adapter.QDRANT_DISTANCE}"}


def run_calibration_probe(reader: PackReader, adapter: store_adapter.StoreAdapter,
                          profile, collection: str, *, fixture: dict | None = None) -> str:
    """The ``sopack/2`` probe (SOPACK-2-FORMAT.md §4, steps 1-3), model-free.

    Store-neutral by construction — everything it touches goes through
    *adapter*, so this same function is what ``_stage_probe_v2`` runs against
    a live Qdrant AND what the round-trip acceptance test
    (app/tests/test_store_adapter.py) runs against an ``InMemoryAdapter``,
    proving the same ``.sopack`` verifies the same way against a second
    backend (SOPACK-AUTONOMY.md §5.5).

    *fixture* defaults to ``None``, which loads this importer's own committed
    calibration fixture (production, always). Tests pass the SAME fixture
    doc a test pack was calibrated against (``sopack.pack.pack``'s
    ``calibration=`` override), so the two sides agree on what "this
    fixture" hashes to without a real committed file
    (``contract.calibration_fixture_sha256``).

    Raises :class:`StageFailure` (stage ``"probe"``) on any violation;
    returns a human-readable detail string on success.
    """
    manifest_probe = reader.manifest.get("probe") or {}
    entries = manifest_probe.get("entries") or []
    if not entries:
        raise StageFailure("probe", "pack carries no calibration probe — refusing (not "
                                    "skippable, no flag)")
    pack_vectors = reader.probe_vectors()
    if len(pack_vectors) != len(entries):
        raise StageFailure("probe", f"probe vector count ({len(pack_vectors)}) != entry count "
                                    f"({len(entries)})")

    if fixture is None:
        try:
            fixture = contract.load_calibration()
        except contract.CalibrationError as exc:
            raise StageFailure("probe", f"this importer's calibration fixture is unusable: "
                                        f"{exc}") from exc
        importer_fixture_sha = contract.CALIBRATION_SHA256
    else:
        importer_fixture_sha = contract.calibration_fixture_sha256(fixture)

    # Step 1: pack <-> fixture.
    fixture_sha = manifest_probe.get("fixture_sha256")
    if fixture_sha != importer_fixture_sha:
        raise StageFailure(
            "probe", f"pack was calibrated against a different fixture "
                     f"(fixture_sha256 {fixture_sha!r} != this importer's "
                     f"{importer_fixture_sha!r})")
    fixture_by_id = {e["id"]: e for e in fixture["entries"]}
    problems = []
    worst1 = 1.0
    for i, e in enumerate(entries):
        fx = fixture_by_id.get(e.get("id"))
        if fx is None:
            problems.append(f"fixture entry {e.get('id')} not found in this importer's "
                            "calibration.json")
            continue
        cos = contract.cosine(pack_vectors[i], fx["vector"])
        worst1 = min(worst1, cos)
        if cos < contract.PROBE_MIN_COSINE:
            problems.append(f"pack<->fixture {e.get('id')}: cosine {cos:.5f} < "
                            f"{contract.PROBE_MIN_COSINE}")
    if problems:
        raise StageFailure("probe", "; ".join(problems))

    # Step 2: fixture <-> store (only the entries relevant to THIS profile).
    relevant = [e for e in fixture["entries"] if e.get("profile") == profile.name]
    ids = [e["id"] for e in relevant]
    stored_by_id = {}
    if ids:
        for row in adapter.retrieve(collection, ids, with_payload=False, with_vector=True):
            if row.get("vector"):
                stored_by_id[row["id"]] = row["vector"]
    present = [e for e in relevant if e["id"] in stored_by_id]

    if not present:
        # Step 3: empty store (or none of the fixture's ids are in it yet) —
        # the fixture DEFINES the store's space; record the contract
        # fingerprint on first import, and refuse a later import under a
        # different one.
        existing_fp = adapter.get_fingerprint(collection)
        if existing_fp is None:
            adapter.set_fingerprint(collection, contract.CONTRACT_SHA256)
            fp_detail = (f"empty store: recorded contract fingerprint "
                        f"{contract.CONTRACT_SHA256[:12]}…")
        elif existing_fp != contract.CONTRACT_SHA256:
            raise StageFailure(
                "probe", f"store {collection!r} was previously imported under a different "
                         f"contract (recorded fingerprint {existing_fp[:12]}… != this pack's "
                         f"{contract.CONTRACT_SHA256[:12]}…) — refusing")
        else:
            fp_detail = (f"empty store: contract fingerprint {contract.CONTRACT_SHA256[:12]}… "
                        "already recorded, matches")
    else:
        step2_problems = []
        worst2 = 1.0
        for e in present:
            cos = contract.cosine(stored_by_id[e["id"]], e["vector"])
            worst2 = min(worst2, cos)
            if cos < contract.PROBE_MIN_COSINE:
                step2_problems.append(f"fixture<->store {e['id']}: cosine {cos:.5f} < "
                                      f"{contract.PROBE_MIN_COSINE}")
        if step2_problems:
            raise StageFailure("probe", "; ".join(step2_problems))
        fp_detail = f"fixture<->store: {len(present)} fixture point(s), worst cosine {worst2:.5f}"

    return (f"{len(entries)} calibration entries: pack<->fixture worst cosine {worst1:.5f}; "
           f"{fp_detail}")


def _stage_probe(ctx: _Ctx, job_id: str) -> dict:
    """Schema-aware (SOPACK-2-FORMAT.md §4): a ``sopack/1`` pack keeps the
    live-canary probe (unchanged since before M1); a ``sopack/2`` pack runs
    the three-step calibration probe instead."""
    def probe(i: int) -> str:
        reader = ctx.readers[i]
        if reader.manifest.get("schema") == contract.SCHEMA_PACK_V1:
            return _probe_v1(ctx, reader)
        return run_calibration_probe(reader, ctx.adapter, ctx.profile, ctx.collection)

    details = _each_pack(ctx, job_id, "probe", probe)
    return {"detail": details[0] if len(details) == 1 else f"all {len(details)} packs passed"}


def _probe_v1(ctx: _Ctx, reader: PackReader) -> str:
    probe = reader.manifest.get("probe") or {}
    canaries = probe.get("canaries") or []
    if not canaries:
        raise StageFailure("probe", "pack carries no canary probe — refusing (not skippable, "
                                    "no flag)")
    vectors = reader.probe_vectors()
    if len(vectors) != len(canaries):
        raise StageFailure("probe", f"probe vector count ({len(vectors)}) != canary count "
                                    f"({len(canaries)})")

    by_collection: dict[str, list[int]] = {}
    for i, c in enumerate(canaries):
        by_collection.setdefault(c.get("collection") or ctx.collection, []).append(i)

    found: dict[str, dict] = {}
    for coll, idxs in by_collection.items():
        ids = [canaries[i]["id"] for i in idxs]
        for row in ctx.adapter.retrieve(coll, ids, with_payload=False, with_vector=True):
            found[row["id"]] = row

    worst = 1.0
    problems = []
    for i, c in enumerate(canaries):
        pid = str(c["id"])
        point = found.get(pid)
        if point is None:
            problems.append(f"canary {pid} missing from {c.get('collection') or ctx.collection}")
            continue
        stored = point.get("vector")
        if not stored:
            problems.append(f"canary {pid} carries no vector")
            continue
        cos = contract.cosine(vectors[i], stored)
        worst = min(worst, cos)
        min_required = max(contract.PROBE_MIN_COSINE, float(c.get("cosine_expected_min") or 0))
        if cos < min_required:
            problems.append(f"canary {pid}: cosine {cos:.5f} < {min_required}")
    if problems:
        raise StageFailure("probe", "; ".join(problems))
    return f"{len(canaries)} canaries, worst cosine {worst:.5f}"


def _manifest_code(profile, b: dict):
    """A manifest book's identity value. sopack-rs records every book as
    ``book_code`` (also a bible's, whose payload identity is ``bible``)."""
    return b.get(profile.identity) or b.get("book_code")


def _identity_probe(adapter: store_adapter.StoreAdapter, collection: str, profile, code,
                    lang) -> tuple[bool, str | None]:
    """Does (code[, lang]) already exist? For the sop profile also returns a
    sample existing point's ``slug``, which is what tells a re-index apart
    from a genuine collision (failure #10): same slug -> re-index, different
    (non-empty) slug -> a different work claiming a taken code.

    Existence + sample come from one ``scroll(limit=1)`` call rather than a
    ``facet`` + a second ``scroll`` (the two calls the pre-adapter code made)
    — a store-neutral adapter need not expose Qdrant's faceting endpoint for
    this, and one call is strictly less work for the same answer."""
    must = [{"key": profile.identity, "match": {"value": code}}]
    if lang and profile.name == "sop":
        must.append({"key": "lang", "match": {"value": lang}})
    rows = adapter.scroll(collection, {"must": must}, 1, with_payload=True)
    if not rows:
        return False, None
    if profile.name != "sop":
        return True, None
    slug = rows[0].get("payload", {}).get("slug")
    return True, slug


_SAME_TITLE_SAMPLE = 64


def _same_title_holders(adapter: store_adapter.StoreAdapter, collection: str, code, lang,
                        title, author) -> list[str]:
    """Other book_codes that already hold *title* in *lang* — the same work
    arriving under a new code (e.g. a manifest's provisional ``TATS`` for the
    live ``BP3``), which the code/slug probe above cannot see. Answered from
    the store's own payloads, nothing else: the store is the authority on
    what is imported. A holder whose author is known and differs is a
    different work that happens to share a title, and is not reported.
    EGW points carry no ``title`` payload, so this never fires for them."""
    if not title:
        return []
    must = [{"key": "title", "match": {"value": title}}]
    if lang:
        must.append({"key": "lang", "match": {"value": lang}})
    flt = {"must": must, "must_not": [{"key": "book_code", "match": {"value": code}}]}
    holders: list[str] = []
    for row in adapter.scroll(collection, flt, _SAME_TITLE_SAMPLE, with_payload=True):
        payload = row.get("payload", {})
        other = payload.get("book_code")
        if not other or other in holders:
            continue
        if author and payload.get("author") and payload["author"] != author:
            continue
        holders.append(other)
    return holders


def _missing_book_metadata(books: list[dict]) -> list[str]:
    """What a ``sop`` pack's manifest lacks for a uniform collection: every
    book must name a title and a corpus, and ``book_pair`` (when given) must be
    a plain English book_code — the old ``BW/SC`` form is not accepted."""
    problems = []
    for b in map(_normalized, books):
        label = f"{b.get('lang')}:{b.get('book_code')}"
        absent = [f for f in REQUIRED_BOOK_FIELDS if not b.get(f)]
        if absent:
            problems.append(f"{label} has no {'/'.join(absent)}")
        pair = b.get("book_pair")
        if pair and "/" in str(pair):
            problems.append(f"{label} book_pair {pair!r} must be the English original's "
                            "book_code alone")
    return problems


def _retrieve_existing_ids(adapter: store_adapter.StoreAdapter, collection: str,
                           ids: list[str]) -> set[str]:
    rows = adapter.retrieve(collection, ids, with_payload=False, with_vector=False)
    return {row["id"] for row in rows}


def _clashes_between_packs(ctx: _Ctx) -> tuple[list[str], list[str]]:
    """What the store cannot show, because no pack of the job is in it yet:
    ``(same book in two packs, same title under two codes)``. The second
    follows the author rule of :func:`_same_title_holders`."""
    same_book, same_title = [], []
    by_code: dict[tuple, int] = {}
    by_title: dict[tuple, list[tuple[int, str, str | None]]] = {}
    for i, b in ctx.books_by_pack():
        code = _manifest_code(ctx.profile, b)
        lang = b.get("lang") if ctx.profile.name == "sop" else None
        label = f"{lang + ':' if lang else ''}{code}"
        first = by_code.setdefault((lang, code), i)
        if first != i:
            same_book.append(f"{label} is in {ctx.packs[first]['name']} and {ctx.packs[i]['name']}")
            continue
        if ctx.profile.name != "sop":
            continue
        author = b.get("author")
        seen = by_title.setdefault((lang, b.get("title")), [])
        for j, other, other_author in seen:
            if j != i and other != code and not (author and other_author and author != other_author):
                same_title.append(f"{label} — {b.get('title')!r} is also in "
                                  f"{ctx.packs[j]['name']} as {other}")
        seen.append((i, code, author))
    return same_book, same_title


def _stage_preflight(ctx: _Ctx, job_id: str) -> dict:
    profile = ctx.profile
    books = [b for _, b in ctx.books_by_pack()]
    stamped_egw = []
    if profile.name == "sop":
        missing = _missing_book_metadata(books)
        if missing:
            raise StageFailure("preflight", "book metadata incomplete, refusing (re-pack with "
                                            "--title/--book-pair): " + "; ".join(missing))
        stamped_egw = [f"{b.get('lang')}:{b.get('book_code')}" for b in books
                       if not b.get("corpus")]
    same_book, same_title = _clashes_between_packs(ctx)
    if same_book:
        raise StageFailure("preflight", f"{len(same_book)} book(s) are in more than one pack, "
                                        "refusing: " + "; ".join(same_book))
    collisions, reindexed, new_books = [], [], []

    for b in books:
        code = _manifest_code(profile, b)
        lang = b.get("lang")
        exists, existing_slug = _identity_probe(ctx.adapter, ctx.collection, profile, code, lang)
        if not exists:
            new_books.append(f"{lang + ':' if lang else ''}{code}")
            if profile.name == "sop":
                holders = _same_title_holders(ctx.adapter, ctx.collection, code, lang,
                                              b.get("title"), b.get("author"))
                if holders:
                    same_title.append(f"{lang}:{code} — {b.get('title')!r} is already imported "
                                      f"as {', '.join(holders)}")
            continue
        if profile.name == "sop":
            incoming_slug = b.get("slug")
            if existing_slug and incoming_slug and existing_slug != incoming_slug:
                collisions.append(f"{lang}:{code} (existing slug {existing_slug!r} != "
                                  f"incoming {incoming_slug!r})")
            else:
                reindexed.append(f"{lang}:{code}")
        else:
            reindexed.append(str(code))

    if collisions:
        # A different work claiming a taken code is always a hard stop,
        # regardless of allow_overwrite (failure #10).
        raise StageFailure("preflight", f"{len(collisions)} book_code collision(s), refusing: "
                                        + "; ".join(collisions))

    if same_title and not ctx.allow_same_title:
        # Most likely a re-import under a new code, which would duplicate the
        # work. A genuinely separate edition or volume with the identical
        # title and author is the exception the operator opts into.
        raise StageFailure("preflight", f"{len(same_title)} new book(s) duplicate a live title, "
                                        "refusing without allow_same_title (re-pack under the "
                                        "live code to re-import): " + "; ".join(same_title))

    overwrite_ids: list[str] = []
    new_ids: list[str] = []
    for points, _vectors in ctx.batches(_PREFLIGHT_BATCH):
        _check_cancel(job_id)
        ids = [p["id"] for p in points]
        existing = _retrieve_existing_ids(ctx.adapter, ctx.collection, ids)
        for pid in ids:
            if pid in existing:
                overwrite_ids.append(pid)
            else:
                new_ids.append(pid)

    if len(ctx.packs) > 1:
        repeated = len(overwrite_ids) + len(new_ids) - len({*overwrite_ids, *new_ids})
        if repeated:
            raise StageFailure("preflight", f"{repeated} point id(s) occur more than once in "
                                            "these packs, refusing")
    if overwrite_ids and not ctx.allow_overwrite:
        raise StageFailure("preflight", f"{len(overwrite_ids)} point(s) already exist; "
                                        "refusing without allow_overwrite")

    d = jobs.job_dir(job_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / "overwrite_ids.txt").write_text("\n".join(overwrite_ids), encoding="utf-8")
    # The rollback set, complete before the first write: a process that dies
    # mid-upsert must not leave points that no ledger names.
    (d / "created_ids.txt").write_text("\n".join(new_ids), encoding="utf-8")

    jobs.update(job_id, counts={**jobs.load(job_id)["counts"], "books": len(books),
                                "overwritten": len(overwrite_ids)})
    detail = (f"{len(new_books)} new book(s), {len(reindexed)} re-index book(s), "
              f"{len(new_ids)} new point(s), {len(overwrite_ids)} overwrite point(s)")
    if same_title:
        detail += "; allowed same title: " + "; ".join(same_title)
    if stamped_egw:
        detail += (f"; {len(stamped_egw)} book(s) without corpus imported as corpus egw "
                   f"(legacy rule): " + ", ".join(stamped_egw))
    return {"detail": detail}


def _read_ids(job_id: str, name: str) -> list[str]:
    p = jobs.job_dir(job_id) / name
    if not p.is_file():
        return []
    return [line for line in p.read_text(encoding="utf-8").splitlines() if line]


def _overwrite_ids(job_id: str) -> list[str]:
    return _read_ids(job_id, "overwrite_ids.txt")


def _stage_snapshot(ctx: _Ctx, job_id: str) -> dict:
    if ctx.mode == "dry-run":
        ctx.adapter.create_scratch_collection(ctx.target_collection, contract.VECTOR_SIZE)
        return {"skipped": True,
                "detail": f"dry-run: scratch collection {ctx.target_collection} created "
                          "instead of a snapshot"}
    try:
        snap = snapshots.create(ctx.collection)
    except snapshots.SnapshotError as exc:
        # Nothing is written if this fails — that is the whole point.
        raise StageFailure("snapshot", str(exc)) from exc
    jobs.update(job_id, snapshot={"name": snap.get("name"), "size": snap.get("size")})
    _prune_snapshots(ctx.collection, job_id, snap["name"])
    return {"detail": snap.get("name")}


def _prune_snapshots(collection: str, job_id: str, newest: str) -> None:
    """Keep the newest ``snapshots.DEFAULT_RETENTION`` snapshots of *collection*, and
    mark the jobs whose snapshot went, so none offers a restore that cannot work. The
    new backup exists by now, so a failed cleanup is logged and never fails the job."""
    try:
        gone = snapshots.prune(collection, protect=newest)
    except Exception as exc:
        jobs.append_log(job_id, "snapshot", "warn", f"could not delete old snapshots: {exc}")
        gone = []
    try:
        # What is really there, not only what this call deleted: a cleanup that stopped
        # half-way, or a snapshot removed by hand, leaves jobs to mark too.
        left = {s["name"] for s in snapshots.list_snapshots(collection)}
        for job in jobs.list_jobs():
            snap = job.get("snapshot") or {}
            if (job.get("collection") == collection and snap.get("name")
                    and snap["name"] not in left and not snap.get("deleted")
                    and job["job_id"] != job_id):
                jobs.update(job["job_id"], snapshot={**snap, "deleted": True})
    except Exception as exc:
        jobs.append_log(job_id, "snapshot", "warn", f"could not check old snapshots: {exc}")
    if gone:
        jobs.append_log(job_id, "snapshot", "info",
                        f"deleted {len(gone)} old snapshot(s): {', '.join(gone)}")


def _stage_undo(ctx: _Ctx, job_id: str) -> dict:
    if ctx.mode == "dry-run":
        return {"skipped": True,
                "detail": "dry-run: scratch collection starts empty, nothing to preserve"}
    overwrite_ids = _overwrite_ids(job_id)
    if not overwrite_ids:
        return {"skipped": True, "detail": "no overwrites"}
    captured = _capture_undo(ctx, job_id, overwrite_ids, "overwritten")
    return {"detail": f"captured {captured} point(s) for rollback"}


def _capture_undo(ctx: _Ctx, job_id: str, ids: list[str], what: str) -> int:
    """Write the current payload + vector of every point in *ids* to the
    job's ``undo.jsonl`` — what :func:`rollback` re-upserts."""
    path = jobs.job_dir(job_id) / "undo.jsonl"
    captured = 0
    with path.open("w", encoding="utf-8") as fh:
        for i in range(0, len(ids), _UNDO_BATCH):
            _check_cancel(job_id)
            chunk = ids[i:i + _UNDO_BATCH]
            result = ctx.adapter.retrieve(ctx.collection, chunk, with_payload=True, with_vector=True)
            for p in result:
                fh.write(json.dumps({"id": p["id"], "payload": p.get("payload") or {},
                                     "vector": p.get("vector")}, ensure_ascii=False) + "\n")
                captured += 1

    if captured != len(ids):
        raise StageFailure("undo", f"captured prior state for {captured}/{len(ids)} "
                                   f"{what} point(s) — refusing an incomplete undo ledger")
    return captured


def _with_retry(call, job_id: str, stage: str, what: str) -> None:
    delay = 1.0
    last_exc: Exception | None = None
    for attempt in range(1, _MAX_RETRIES + 1):
        try:
            call()
            return
        except store_adapter.AdapterError as exc:
            last_exc = exc
            if attempt == _MAX_RETRIES:
                break
            jobs.append_log(job_id, stage, "warn",
                            f"{what} failed (attempt {attempt}/{_MAX_RETRIES}): {exc}; "
                            f"retrying in {delay:.0f}s")
            time.sleep(min(delay, _BACKOFF_CAP_S))
            delay = min(delay * 2, _BACKOFF_CAP_S)
    raise StageFailure(stage, f"{what} failed after {_MAX_RETRIES} attempts: {last_exc}")


def _stage_upsert(ctx: _Ctx, job_id: str) -> dict:
    total = ctx.count
    overwritten = _overwrite_ids(job_id)
    created = _read_ids(job_id, "created_ids.txt")
    if len(created) + len(overwritten) != total:
        # A job interrupted under a version that wrote this ledger batch by batch.
        known = set(overwritten)
        created = [p["id"] for points, _ in ctx.batches(_PREFLIGHT_BATCH) for p in points
                   if p["id"] not in known]
        (jobs.job_dir(job_id) / "created_ids.txt").write_text("\n".join(created),
                                                              encoding="utf-8")
    jobs.update(job_id, progress={"points_total": total, "points_written": 0, "batches": 0})
    if ctx.mode == "apply":     # from here on there is something to roll back
        jobs.update(job_id, rollback={"available": True, "performed_at": None})

    written = 0
    batches_done = 0
    for i, reader in enumerate(ctx.readers):
        if len(ctx.readers) > 1:
            jobs.append_log(job_id, "upsert", "info",
                            f"pack {i + 1}/{len(ctx.readers)}: {ctx.packs[i]['name']}")
        for points, vectors in reader.batches(size=_UPSERT_BATCH):
            _check_cancel(job_id)
            body_points = [
                {"id": p["id"], "vector": v,
                 "payload": _normalized(p["payload"]) if ctx.profile.name == "sop" else p["payload"]}
                for p, v in zip(points, vectors)
            ]
            _with_retry(lambda: ctx.adapter.upsert(ctx.target_collection, body_points),
                        job_id, "upsert", "batch")
            written += len(points)
            batches_done += 1
            jobs.update(job_id, progress={"points_total": total, "points_written": written,
                                          "batches": batches_done})
            jobs.append_log(job_id, "upsert", "info", f"batch {batches_done} ok",
                            data={"written": written})

    if written != total:
        raise StageFailure("upsert", f"wrote {written} point(s), pack declares {total}")

    jobs.update(job_id, counts={**jobs.load(job_id)["counts"], "created": len(created),
                                "overwritten": len(overwritten)})
    return {"detail": f"{written} point(s) written to {ctx.target_collection}"}


def _stage_indexes(ctx: _Ctx, job_id: str) -> dict:
    created = []
    for field, schema in store_adapter.indexes_for(ctx.profile.name).items():
        try:
            ctx.adapter.ensure_index(ctx.target_collection, field, schema)
        except store_adapter.AdapterError as exc:
            raise StageFailure("indexes", f"could not ensure index {field!r}: {exc}") from exc
        created.append(field)
    return {"detail": f"ensured payload index(es): {', '.join(created)}"}


def invalidate_book_cache() -> None:
    """Drop ``sop_tools``' in-memory book list so the next ``sop_list_books``
    re-reads it from Qdrant — called after anything that adds, replaces or
    removes points. Only if that module is already loaded: ``sop_tools``
    imports the MCP framework at module scope, which this service has no
    business dragging in. In the real server ``server.py`` has imported it
    long before an import job runs."""
    mod = sys.modules.get("app.sop_tools") or sys.modules.get("sop_tools")
    if mod is not None:
        mod.invalidate_books()


def _filter_for(profile, code, lang) -> dict:
    must = [{"key": profile.identity, "match": {"value": code}}]
    if lang and profile.name == "sop":
        must.append({"key": "lang", "match": {"value": lang}})
    return {"must": must}


def _points_count(adapter: store_adapter.StoreAdapter, collection: str, profile, code, lang) -> int:
    return adapter.count(collection, _filter_for(profile, code, lang))


def _retrievable(adapter: store_adapter.StoreAdapter, collection: str, profile, code, lang) -> bool:
    rows = adapter.scroll(collection, _filter_for(profile, code, lang), 1, with_payload=False)
    return bool(rows)


def _stage_verify(ctx: _Ctx, job_id: str) -> dict:
    books = [b for _, b in ctx.books_by_pack()]
    problems = []
    for b in books:
        code = _manifest_code(ctx.profile, b)
        lang = b.get("lang")
        want = int(b.get("points", 0))
        got = _points_count(ctx.adapter, ctx.target_collection, ctx.profile, code, lang)
        if got != want:
            problems.append(f"{lang or ''}:{code}: expected {want} point(s), found {got}")
        # The real retrieval check (failure #12): an imported book that a
        # filtered search cannot reach is a failed import, not a quiet success.
        if not _retrievable(ctx.adapter, ctx.target_collection, ctx.profile, code, lang):
            problems.append(f"{lang or ''}:{code}: not reachable by a filtered search")
        if ctx.profile.name == "sop":
            rows = ctx.adapter.scroll(ctx.target_collection, _filter_for(ctx.profile, code, lang), 1,
                                      with_payload=True)
            payload = rows[0].get("payload", {}) if rows else {}
            empty = [f for f in REQUIRED_BOOK_FIELDS if not payload.get(f)]
            if empty:
                problems.append(f"{lang}:{code}: stored metadata incomplete "
                                f"(missing {'/'.join(empty)})")
    if problems:
        raise StageFailure("verify", "; ".join(problems))
    return {"detail": f"{len(books)} book(s) verified: point count, retrievability"
                      + (", book metadata" if ctx.profile.name == "sop" else "") + " all ok"}


def _stage_report(ctx: _Ctx, job_id: str) -> dict:
    job = jobs.load(job_id)
    d = jobs.job_dir(job_id)
    if ctx.kind == "delete":
        head = [
            f"# Delete report — {job_id}",
            "",
            f"- books: {', '.join(_book_label(b) for b in ctx.books)}",
            f"- profile / collection: `{job['profile']}` / `{ctx.collection}`",
            f"- operator: {job['operator']}",
            f"- allow_paired: {ctx.allow_paired}",
        ]
    else:
        head = [
            f"# Import report — {job_id}",
            "",
            *(f"- pack: `{p['pack_id']}`" + (f" ({p['name']})" if p["name"] != p["pack_id"] else "")
              for p in ctx.packs),
            f"- profile / collection: `{job['profile']}` / `{ctx.target_collection}`",
            f"- mode: {job['mode']}",
            f"- operator: {job['operator']}",
            f"- allow_overwrite: {job['allow_overwrite']}",
            f"- allow_same_title: {job.get('allow_same_title', False)}",
        ]
    lines = [
        *head,
        f"- started: {job.get('started_at')}",
        f"- counts: {json.dumps(job.get('counts', {}))}",
        f"- progress: {json.dumps(job.get('progress', {}))}",
        f"- snapshot: {json.dumps(job.get('snapshot'))}",
        "",
        "## Stages",
        "",
    ]
    for s in job["stages"]:
        line = f"- **{s['name']}**: {s['status']}"
        if s.get("detail"):
            line += f" — {s['detail']}"
        lines.append(line)
    (d / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"detail": "report.md written"}


_PIPELINE = [
    ("open", _stage_open),
    ("contract", _stage_contract),
    ("probe", _stage_probe),
    ("preflight", _stage_preflight),
    ("snapshot", _stage_snapshot),
    ("undo", _stage_undo),
    ("upsert", _stage_upsert),
    ("indexes", _stage_indexes),
    ("verify", _stage_verify),
    ("report", _stage_report),
]


# ── book delete ──────────────────────────────────────────────────────────────
#
# Removes whole books (every point of a ``lang`` + ``book_code``) — e.g. a
# stale copy left live after the same work was imported under its proper
# code. Same job machinery, lock, snapshot and rollback as an import.

_PAIRED_SAMPLE = 256


def _book_label(b: dict) -> str:
    return f"{b.get('lang')}:{b.get('book_code')}"


def _book_filter(b: dict) -> dict:
    return {"must": [{"key": "book_code", "match": {"value": b["book_code"]}},
                     {"key": "lang", "match": {"value": b["lang"]}}]}


def _paired_translations(adapter: store_adapter.StoreAdapter, collection: str,
                         b: dict) -> list[str]:
    """``lang:book_code`` of every translation whose ``book_pair`` names the
    English book *b* — deleting *b* would leave them paired to nothing.
    Non-English books are never anyone's pair. One scroll per language found
    (each round excludes the languages already seen)."""
    if b["lang"] != "en":
        return []
    seen_langs = ["en"]
    out: list[str] = []
    while True:
        flt = {"must": [{"key": "book_pair", "match": {"value": b["book_code"]}}],
               "must_not": [{"key": "lang", "match": {"any": list(seen_langs)}}]}
        rows = adapter.scroll(collection, flt, _PAIRED_SAMPLE, with_payload=True)
        if not rows:
            return out
        langs_now = []
        for row in rows:
            payload = row.get("payload", {})
            label = f"{payload.get('lang')}:{payload.get('book_code')}"
            if label not in out:
                out.append(label)
            if payload.get("lang") not in langs_now:
                langs_now.append(payload.get("lang"))
        new_langs = [lg for lg in langs_now if lg and lg not in seen_langs]
        if not new_langs:
            return out
        seen_langs.extend(new_langs)


def _describe(adapter: store_adapter.StoreAdapter, collection: str, b: dict) -> dict:
    n = adapter.count(collection, _book_filter(b))
    rows = adapter.scroll(collection, _book_filter(b), 1, with_payload=True) if n else []
    payload = rows[0].get("payload", {}) if rows else {}
    return {"lang": b["lang"], "book_code": b["book_code"], "points": n,
            "title": payload.get("title"), "author": payload.get("author"),
            "year": payload.get("year"), "corpus": payload.get("corpus"),
            "paired": _paired_translations(adapter, collection, b) if n else []}


def _clean_books(books) -> list[dict]:
    """``[{"lang", "book_code"}, …]``, stripped and de-duplicated; ValueError
    on anything else."""
    if not isinstance(books, list) or not books:
        raise ValueError("books must be a non-empty list of {lang, book_code}")
    out: list[dict] = []
    for b in books:
        if not isinstance(b, dict):
            raise ValueError(f"not a book: {b!r}")
        lang, code = str(b.get("lang") or "").strip(), str(b.get("book_code") or "").strip()
        if not lang or not code:
            raise ValueError(f"book needs lang and book_code: {b!r}")
        if {"lang": lang, "book_code": code} not in out:
            out.append({"lang": lang, "book_code": code})
    return out


def _stage_delete_preflight(ctx: _Ctx, job_id: str) -> dict:
    found, problems, paired = [], [], []
    ids: list[str] = []
    for b in ctx.books:
        info = _describe(ctx.adapter, ctx.collection, b)
        if not info["points"]:
            problems.append(f"{_book_label(b)} has no points")
            continue
        rows = ctx.adapter.scroll(ctx.collection, _book_filter(b), info["points"] + 1,
                                  with_payload=False)
        if len(rows) != info["points"]:
            problems.append(f"{_book_label(b)}: counted {info['points']} point(s), "
                            f"listed {len(rows)}")
        ids.extend(r["id"] for r in rows)
        if info["paired"]:
            paired.append(f"{_book_label(b)} ← {', '.join(info['paired'])}")
        found.append(f"{_book_label(b)} {info['title']!r} ({info['points']})")
    if problems:
        raise StageFailure("preflight", "refusing: " + "; ".join(problems))
    if paired and not ctx.allow_paired:
        raise StageFailure("preflight", f"{len(paired)} book(s) are the English original of a "
                                        "live translation, refusing without allow_paired: "
                                        + "; ".join(paired))
    (jobs.job_dir(job_id) / "delete_ids.txt").write_text("\n".join(ids), encoding="utf-8")
    jobs.update(job_id, progress={"points_total": len(ids), "points_written": 0, "batches": 0})
    detail = f"{len(ids)} point(s) in {len(found)} book(s): " + "; ".join(found)
    if paired:
        detail += "; translations left unpaired: " + "; ".join(paired)
    return {"detail": detail}


def _delete_ids(job_id: str) -> list[str]:
    return _read_ids(job_id, "delete_ids.txt")


def _stage_delete_undo(ctx: _Ctx, job_id: str) -> dict:
    captured = _capture_undo(ctx, job_id, _delete_ids(job_id), "to-be-deleted")
    return {"detail": f"captured {captured} point(s) for rollback"}


def _stage_delete(ctx: _Ctx, job_id: str) -> dict:
    ids = _delete_ids(job_id)
    done = 0
    for i in range(0, len(ids), _UPSERT_BATCH):
        _check_cancel(job_id)
        chunk = ids[i:i + _UPSERT_BATCH]
        try:
            ctx.adapter.delete_points(ctx.collection, chunk)
        except store_adapter.AdapterError as exc:
            raise StageFailure("delete", f"after {done} point(s): {exc}") from exc
        done += len(chunk)
        jobs.update(job_id, progress={"points_total": len(ids), "points_written": done,
                                      "batches": i // _UPSERT_BATCH + 1})
    jobs.update(job_id, counts={**jobs.load(job_id)["counts"], "deleted": done})
    return {"detail": f"{done} point(s) deleted from {ctx.collection}"}


def _stage_delete_verify(ctx: _Ctx, job_id: str) -> dict:
    left = [f"{_book_label(b)}: {n} point(s) left" for b in ctx.books
            if (n := ctx.adapter.count(ctx.collection, _book_filter(b)))]
    if left:
        raise StageFailure("verify", "; ".join(left))
    return {"detail": f"{len(ctx.books)} book(s) gone"}


_DELETE_PIPELINE = [
    ("preflight", _stage_delete_preflight),
    ("snapshot", _stage_snapshot),
    ("undo", _stage_delete_undo),
    ("delete", _stage_delete),
    ("verify", _stage_delete_verify),
    ("report", _stage_report),
]


# ── orchestration ────────────────────────────────────────────────────────────

def _cleanup(ctx: _Ctx, job_id: str) -> None:
    ctx.close()
    if ctx.mode == "dry-run":
        try:
            ctx.adapter.delete_collection(ctx.target_collection)
            jobs.append_log(job_id, "report", "info",
                            f"dropped scratch collection {ctx.target_collection}")
        except Exception as exc:  # best-effort; never masks the real outcome
            jobs.append_log(job_id, "report", "warn",
                            f"could not drop scratch collection {ctx.target_collection}: {exc}")


def _end(job_id: str, **fields) -> None:
    """Save a job's final state and free the import lock as one step: whoever
    sees the final status may start the next job or a rollback right away."""
    with jobs._lock:        # try_acquire_import_lock waits for it
        try:
            jobs.update(job_id, **fields)
        finally:
            jobs.release_import_lock()


def _finish(job_id: str, ctx: _Ctx, *, status: str, error: str | None = None) -> None:
    """End the job. An import that did not succeed but already wrote is rolled
    back first, all packs of it; it keeps its own status and error, and
    ``rollback.performed_at`` says that the store is as before. If that
    rollback fails too, it stays available for the operator to repeat."""
    _cleanup(ctx, job_id)
    fields = {}
    if status != "ok" and ctx.kind == "import" and jobs.load(job_id)["rollback"]["available"]:
        jobs.append_log(job_id, "rollback", "warn", f"import {status}: rolling back every write")
        try:
            _undo_writes(job_id)
            fields["rollback"] = {"available": False, "performed_at": jobs.now_iso()}
        except Exception as exc:
            jobs.append_log(job_id, "rollback", "error", str(exc))
            error = f"{error or status}; the automatic rollback failed, run Rollback: {exc}"
            status = "failed"
    _end(job_id, status=status, finished_at=jobs.now_iso(), error=error, **fields)


def _run(job_id: str) -> None:
    jobs.update(job_id, status="running", started_at=jobs.now_iso())
    ctx = _Ctx(job_id)
    pipeline = _DELETE_PIPELINE if ctx.kind == "delete" else _PIPELINE
    try:
        for name, fn in pipeline:
            job = jobs.load(job_id)
            entry = jobs.stage_entry(job, name)
            if entry["status"] == "ok" and name not in _ALWAYS_RERUN:
                continue  # resume: already done, and safe to trust (see _ALWAYS_RERUN)
            if job.get("status") == "cancelling":
                jobs.append_log(job_id, name, "warn", "cancel requested before this stage")
                _finish(job_id, ctx, status="cancelled")
                return

            jobs.update_stage(job_id, name, status="running", started_at=jobs.now_iso())
            jobs.update(job_id, stage=name)
            jobs.append_log(job_id, name, "info", f"stage {name} starting")
            try:
                result = fn(ctx, job_id)
            except StageFailure as exc:
                jobs.update_stage(job_id, name, status="failed", finished_at=jobs.now_iso(),
                                  detail=str(exc))
                jobs.append_log(job_id, name, "error", str(exc))
                _finish(job_id, ctx, status="failed", error=f"{name}: {exc}")
                return
            except Cancelled:
                jobs.update_stage(job_id, name, status="failed", finished_at=jobs.now_iso(),
                                  detail="cancelled")
                jobs.append_log(job_id, name, "warn", "cancelled mid-stage")
                _finish(job_id, ctx, status="cancelled")
                return
            except Exception as exc:  # an internal bug must fail the job, not vanish silently
                jobs.update_stage(job_id, name, status="failed", finished_at=jobs.now_iso(),
                                  detail=f"internal error: {exc}")
                jobs.append_log(job_id, name, "error", f"internal error: {exc}")
                _finish(job_id, ctx, status="failed", error=f"{name}: internal error: {exc}")
                return

            skipped = bool(result.get("skipped"))
            jobs.update_stage(job_id, name, status="skipped" if skipped else "ok",
                              finished_at=jobs.now_iso(), detail=result.get("detail", ""))
            jobs.append_log(job_id, name, "info",
                            f"stage {name} {'skipped' if skipped else 'ok'}: "
                            f"{result.get('detail', '')}")

        job = jobs.load(job_id)
        job["rollback"]["available"] = (job["mode"] == "apply")
        jobs.save(job_id, job)
        if job["mode"] == "apply":
            invalidate_book_cache()
        _finish(job_id, ctx, status="ok")
    except Exception as exc:  # belt-and-braces: never leave the lock held
        jobs.append_log(job_id, None, "error", f"unhandled error: {exc}")
        _finish(job_id, ctx, status="failed", error=str(exc))


# ── public API ───────────────────────────────────────────────────────────────

def _peek_manifest(pack_id: str) -> dict:
    """A pack's manifest, without the full integrity check of the open stage."""
    path = _packs_dir() / f"{pack_id}.sopack"
    if not path.is_file():
        raise FileNotFoundError(f"pack not found: {path}")
    try:
        with zipfile.ZipFile(path) as zf:
            return json.loads(zf.read("manifest.json"))
    except (zipfile.BadZipFile, KeyError, ValueError) as exc:
        raise ValueError(f"cannot open pack {pack_id}: {exc}") from exc


def _pack_name(pack_id: str) -> str:
    """The uploaded file's name (``app/uploads.py`` keeps it beside the pack)."""
    try:
        meta = json.loads((_packs_dir() / f"{pack_id}.meta.json").read_text(encoding="utf-8"))
        return meta.get("name") or pack_id
    except (OSError, ValueError):
        return pack_id


def start_job(pack_ids: str | list[str], mode: str, allow_overwrite: bool, operator: str,
              allow_same_title: bool = False) -> str:
    """Import one pack, or several as one all-or-nothing job: one snapshot,
    the same flags for all. They must share a profile, since a snapshot covers
    one collection."""
    if isinstance(pack_ids, str):
        pack_ids = [pack_ids]
    if mode not in ("dry-run", "apply"):
        raise ValueError(f"mode must be 'dry-run' or 'apply', got {mode!r}")
    if not pack_ids:
        raise ValueError("no pack given")
    if len(set(pack_ids)) != len(pack_ids):
        raise ValueError("the same pack is given more than once")
    packs = [{"pack_id": p, "name": _pack_name(p)} for p in pack_ids]
    profiles = [contract.get_profile(_peek_manifest(p).get("profile", "")) for p in pack_ids]
    profile = profiles[0]
    if any(p.name != profile.name for p in profiles):
        raise ValueError("packs of different profiles cannot share one import, because each "
                         "profile has its own collection and snapshot: "
                         + ", ".join(f"{k['name']} ({p.name})" for k, p in zip(packs, profiles)))

    job_id = jobs.new_job_id()
    if not jobs.try_acquire_import_lock(job_id):
        raise Busy("another import job is already running")
    try:
        jobs.create(job_id, packs=packs, mode=mode, profile=profile.name,
                   collection=store_adapter.collection_for(profile.name), operator=operator,
                   allow_overwrite=allow_overwrite, allow_same_title=allow_same_title)
    except Exception:
        jobs.release_import_lock()
        raise

    t = threading.Thread(target=_run, args=(job_id,), name=f"import-{job_id}", daemon=True)
    t.start()
    return job_id


def describe_books(books) -> list[dict]:
    """What a delete of *books* would remove, read from the store: point
    count, title/author/year/corpus, and the translations paired to each."""
    adapter = _make_adapter()
    collection = store_adapter.collection_for("sop")
    return [_describe(adapter, collection, b) for b in _clean_books(books)]


def start_delete(books, operator: str, allow_paired: bool = False) -> str:
    """Delete whole ``sop`` books (``[{"lang", "book_code"}, …]``) as a job:
    snapshot, undo ledger, delete, verify. Rollback re-inserts them."""
    books = _clean_books(books)
    job_id = jobs.new_job_id()
    if not jobs.try_acquire_import_lock(job_id):
        raise Busy("another import job is already running")
    try:
        jobs.create(job_id, packs=[], mode="apply", profile="sop",
                    collection=store_adapter.collection_for("sop"), operator=operator,
                    allow_overwrite=False, kind="delete", books=books,
                    allow_paired=allow_paired)
    except Exception:
        jobs.release_import_lock()
        raise
    t = threading.Thread(target=_run, args=(job_id,), name=f"delete-{job_id}", daemon=True)
    t.start()
    return job_id


def get_job(job_id: str) -> dict:
    return jobs.load(job_id)


def list_jobs() -> list[dict]:
    return jobs.list_jobs()


def read_log(job_id: str, after: int = -1) -> dict:
    events, next_seq = jobs.read_log(job_id, after)
    return {"events": events, "next": next_seq}


def cancel(job_id: str) -> None:
    job = jobs.load(job_id)
    if job["status"] in ("queued", "running"):
        jobs.update(job_id, status="cancelling")
        jobs.append_log(job_id, job.get("stage"), "warn", "cancel requested")


def resume(job_id: str) -> None:
    job = jobs.load(job_id)
    if job["status"] != "interrupted":
        raise ValueError(f"job {job_id} is {job['status']!r}, not 'interrupted'")
    if (job.get("rollback") or {}).get("started_at"):
        raise ValueError(f"job {job_id} was interrupted during its rollback; run Rollback again")
    if not jobs.try_acquire_import_lock(job_id):
        raise Busy("another import job is already running")
    jobs.append_log(job_id, job.get("stage"), "info", "resuming interrupted job")
    t = threading.Thread(target=_run, args=(job_id,), name=f"import-{job_id}-resume", daemon=True)
    t.start()


def _undo_writes(job_id: str) -> None:
    """Delete the points the job created and put back those it overwrote or
    deleted. Safe to repeat, and to run over a half-finished write."""
    job = jobs.load(job_id)
    collection = job["collection"]
    jobs.update(job_id, status="rolling_back",
                rollback={**job["rollback"], "started_at": jobs.now_iso()})
    adapter = _make_adapter()
    try:
        created = _read_ids(job_id, "created_ids.txt")
        for i in range(0, len(created), _ROLLBACK_DELETE_BATCH):
            chunk = created[i:i + _ROLLBACK_DELETE_BATCH]
            _with_retry(lambda: adapter.delete_points(collection, chunk),
                        job_id, "rollback", "delete")
        if created:
            jobs.append_log(job_id, "rollback", "info", f"deleted {len(created)} created point(s)")

        restored = 0
        batch: list[dict] = []

        def flush() -> None:
            nonlocal restored
            _with_retry(lambda: adapter.upsert(collection, batch), job_id, "rollback", "restore")
            restored += len(batch)
            batch.clear()

        undo_path = jobs.job_dir(job_id) / "undo.jsonl"
        if undo_path.is_file():
            # Line by line: with its vectors, the ledger of several packs can exceed the RAM.
            with undo_path.open(encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        rec = json.loads(line)
                        batch.append({k: rec[k] for k in ("id", "vector", "payload")})
                    if len(batch) >= _UNDO_BATCH:
                        flush()
            if batch:
                flush()
        jobs.append_log(job_id, "rollback", "info", f"restored {restored} overwritten point(s)")
    finally:
        invalidate_book_cache()


def _do_rollback(job_id: str) -> None:
    try:
        _undo_writes(job_id)
        _end(job_id, status="rolled_back", finished_at=jobs.now_iso(),
             rollback={"available": False, "performed_at": jobs.now_iso()})
    except Exception as exc:
        jobs.append_log(job_id, "rollback", "error", str(exc))
        _end(job_id, status="failed", error=f"rollback: {exc}")
        raise


def rollback(job_id: str) -> None:
    """Fine rollback (docs/IMPORT-PIPELINE-PLAN.md §7): delete created_ids.txt's
    ids, re-upsert undo.jsonl (payloads included, so book metadata comes back
    with the points), drop the cached book list. Exact, seconds, no collateral
    damage to anything written since."""
    job = jobs.load(job_id)
    if not (job.get("rollback") or {}).get("available"):
        raise ValueError(f"job {job_id} has no rollback available")
    if not jobs.try_acquire_import_lock(f"rollback-{job_id}"):
        raise Busy("another import job is already running")
    jobs.update(job_id, status="rolling_back")
    t = threading.Thread(target=_do_rollback, args=(job_id,), name=f"rollback-{job_id}",
                        daemon=True)
    t.start()


def _do_restore_snapshot(job_id: str) -> None:
    job = jobs.load(job_id)
    try:
        name = job["snapshot"]["name"]
        jobs.append_log(job_id, "restore-snapshot", "info", f"restoring {name}")
        snapshots.restore(job["collection"], name)
        invalidate_book_cache()
        jobs.append_log(job_id, "restore-snapshot", "info", "restore complete")
    except Exception as exc:
        jobs.append_log(job_id, "restore-snapshot", "error", str(exc))
        raise
    finally:
        jobs.release_import_lock()


def restore_snapshot(job_id: str) -> None:
    """The coarse rollback: puts the whole collection back from the job's
    snapshot, losing anything else written since."""
    job = jobs.load(job_id)
    snap = job.get("snapshot")
    if not snap or not snap.get("name"):
        raise ValueError(f"job {job_id} has no snapshot")
    if snap.get("deleted"):
        raise ValueError(f"the snapshot of job {job_id} was deleted (only the newest "
                         f"{snapshots.DEFAULT_RETENTION} are kept)")
    if not jobs.try_acquire_import_lock(f"restore-{job_id}"):
        raise Busy("another import job is already running")
    t = threading.Thread(target=_do_restore_snapshot, args=(job_id,),
                        name=f"restore-{job_id}", daemon=True)
    t.start()


# Boot recovery: a job still marked as mid-flight when this module is
# (re)imported means the process that was driving it is gone.
boot_recovered = jobs.boot_recover()
