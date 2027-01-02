# bible-sop

A read-only corpus of **Bible verses** (11 translations) and **Ellen G. White**
writings (12 languages), offered in three parts:

1. **MCP server** (`app/`, Docker): nine lookup tools and the skills that explain them,
   over Streamable HTTP, backed by an existing Qdrant instance, with per-client API keys you create and revoke
   in a small admin UI. The keys work as a bearer header or through OAuth
   (claude.ai custom connectors).
2. **Skills** (`skills/`): `corpus-lookup`, `corpus-research`, `quote-verify`,
   `quote-translate`. The server hands them out itself.
3. **Project setup** (`docs/`): instructions for new projects and for adding this
   to existing ones (claude.ai and Claude Code).

```
.
├── app/                    MCP server + admin UI (Python, Starlette, `mcp` 2)
│   └── pack/               stdlib-only .sopack reader used by the import service (format.py, contract.py)
├── sopack-rs/              `sopack` — the Rust CLI, the only packer (Homebrew tap: Formula/)
├── Dockerfile, docker-compose.yml, requirements.txt
├── Formula/                sopack.rb — this repo is the Homebrew tap (Formula/README.md)
├── .github/workflows/      release-sopack.yml (GitHub Actions)
├── skills/                 the served skills; references/ is shared by all of them
├── .claude/skills/         corpus-prep — maintainer-only sopack skill (not served)
└── docs/                   INTEGRATION, PROJECT-INSTRUCTIONS, IMPORT-PIPELINE, IMPORT-API, SOPACK-*, acquisition lists
```

## Tools

| Tool | Does |
|---|---|
| `bible_lookup(ref, bible?, numbering?)` | Verses by OSIS ref: verse, range, chapter or list; KJV→edition remapping |
| `bible_search(query, bible?, limit?)` | Semantic verse search |
| `bible_list_translations()` | Indexed translations + verse counts |
| `sop_lookup(query \| queries, codes?, lang?)` | Semantic paragraph search, single or batched |
| `sop_book_paragraphs(book_code, page_from, page_to?, lang?)` | Exact page ranges (paged) |
| `sop_list_books(lang?, search?)` | Languages, or books with codes and titles |
| `sop_context(book_code, para_key, lang?, before?, after?)` | Paragraphs around a known paragraph |
| `sop_parallel(book_code, para_key, lang?, target_lang?)` | Published de↔en counterpart of a paragraph |
| `sop_by_bible_ref(osis, lang?, limit?)` | Paragraphs citing a Bible verse |

| Endpoint | Tools |
|---|---|
| `/mcp` | all nine, the skills and `skill_get` |
| `/sop/mcp` | the six `sop_*` tools (drop-in for a `sop-tools` server) |
| `/bible/mcp` | the three `bible_*` tools (drop-in for a `bible-tools` server) |
| `/healthz` | liveness, no auth |

Only read calls reach Qdrant (`points/search[/batch]`, `points/scroll`, `facet`),
and every tool carries MCP's `readOnlyHint`. The server expects these payload
indexes: `bible`, `osis` on `bibles`; `lang`, `book_code`, `page`, `title`, `corpus`
(+ `bible_refs`) on `sop`. The import service creates them.

**Qdrant is the only data store.** Every `sop` point carries its book metadata
(`title`, `author`, `year`, `corpus`, `book_pair`, `page_kind`; a key is absent only
when unknown), and the contract fingerprint is in the collections' metadata
(`config.metadata.contract_fingerprint`). There is no title table. `corpus` is `egw`
(Ellen G. White's own writings, the only corpus quotable as Spirit of Prophecy),
`pioneers`, `adventist` or `reference`. `sop_list_books` is derived live from Qdrant
and cached until the next import, rollback or restore.

## Deploy

1. Edit `docker-compose.yml`: `QDRANT_URL`, `ADMIN_PASSWORD`, `PUBLIC_URL`, and the
   Traefik `Host(...)` rule, entrypoint and certresolver.
2. `docker compose up -d --build`. On first start the e5-large model (~2 GB)
   downloads into the `qdrant-mcp-data` volume, and the container needs about
   2.5 GB of RAM.
3. Open the admin UI on the host at `http://127.0.0.1:8081` (any username +
   `ADMIN_PASSWORD`), or tunnel it with `ssh -L 8081:127.0.0.1:8081 <host>`.

Update: `git pull && docker compose up -d --build`. Keys and the model cache
live in the volume and survive rebuilds. The volume holds nothing else but the
import pipeline's working dirs (`packs/`, `jobs/`, `uploads/`).

## Keys

In the admin UI you can create a named key (shown **once**), revoke it (takes
effect on the next request), or delete a revoked key. Keys are stored as SHA-256
hashes in `/data/keys.db`. Give each consumer its own key: usage and limits are per key.
Clients send `Authorization: Bearer qd_…`.

**OAuth** (`app/auth.py`), for claude.ai, whose custom connectors only speak
OAuth: the server is its own authorization server (`/.well-known/oauth-*`,
`/oauth/{authorize,token,register}`, authorization code + PKCE). The key is the
only credential. Either enter it as the connector's **OAuth Client Secret** (any
Client ID), or leave the credentials empty and paste the key on the sign-in page.
Issued tokens (`qda_…`, 1 h; refresh `qdr_…`, 180 days, rotated) stay bound to
the key, so revoking the key ends them. The admin UI counts live OAuth sessions
per key. `PUBLIC_URL` must be the exact public origin, because discovery
metadata is built from it. Optional: `OAUTH_REDIRECT_URIS` (extra allowed
callbacks), `OAUTH_ACCESS_TTL`, `OAUTH_REFRESH_TTL` (seconds).

## Limits and usage

**Rate limit** (`app/ratelimit.py`), per key and minute: 120 tool calls and 300 search
queries. A search query is one that runs the embedding model, and a batched `sop_lookup`
counts once per query. A refused call returns a tool error that says how long to wait.
Each key has a level in the admin UI: *standard*, *high* (five times as much) or
*unlimited*. **Set a key that a server or batch job uses (such as the sbl server's) to
*unlimited* or *high***: it sends many full batches in a row. `RATE_LIMIT_CALLS` and
`RATE_LIMIT_SEARCHES` change the standard level; `0` switches that limit off. The counters
are in memory, so a restart resets them.

**Call log** (`app/calllog.py`): every tool call is stored in `/data/keys.db` with the key,
tool, result, duration and shortened arguments, which include the text people search for.
Admin UI → **Usage** shows counts per key, tool and day, and the log itself. Rows are
deleted after `CALL_LOG_DAYS` (default 90; `0` keeps them). A deleted key's log stays.

## Qdrant API key

`QDRANT_API_KEY` (empty by default) is sent with every request to Qdrant: lookups, imports
and snapshots. The header of the admin UI shows whether Qdrant answers and whether a key is
set. To move a shared Qdrant to a key without downtime:

1. Set `QDRANT_API_KEY` here and in every other consumer, and restart them. A Qdrant
   without a key ignores it.
2. Set the same key in Qdrant (`QDRANT__SERVICE__API_KEY`) and restart it.
3. Check the admin UI's header: "Qdrant connected, API key set".

## Snapshots

Every import and book delete first takes a full snapshot of the collection, and writes nothing
if that fails. Qdrant answers only when the snapshot is complete, so the time grows with the
corpus. `SNAPSHOT_TIMEOUT_S` (default 1800) and `SNAPSHOT_RESTORE_TIMEOUT_S` (default 3600)
are the limits. After a timeout Qdrant may still finish the snapshot. Each one is
a full copy, so once a new snapshot exists only the newest 5 of that collection are kept, and
older ones are deleted, including any made by hand. A job whose snapshot is gone no longer
offers "Restore snapshot"; its own "Rollback" does not need one.

Several packs of the same profile can be imported as one job (drop them together in the admin UI):
they share one snapshot. An import that fails or is cancelled while it writes is rolled back as a
whole. After a restart of the server in the middle of an import, choose Resume or Rollback.

## Skills

`app/skills.py` serves `skills/` on `/mcp` with the MCP Skills extension
(`io.modelcontextprotocol/skills`, protocol 2026-07-28): `skills/list`, `skills/get` and
`resources/read` of `skill://<name>/…`. The files are baked into the image, so a deploy
updates the tools and their skills together. A client without the extension (scheduled
tasks, `claude -p`, the Agent SDK, older apps) reads the same text with the `skill_get`
tool. `/sop/mcp` and `/bible/mcp` serve no skills, because the skills need both tool families.

To change one, edit `skills/<name>/SKILL.md`, or `skills/references/*.md` for what all four share
(the server adds these files to each skill as its `references/`), and deploy.
`python -m app.tests.test_server` checks that they load and that their links resolve.

## Project setup

- Connecting claude.ai, Claude Code or another client, and adding the skills to
  a new or existing project (e.g. sbl): **[docs/INTEGRATION.md](docs/INTEGRATION.md)**
- Instruction blocks to paste: **[docs/PROJECT-INSTRUCTIONS.md](docs/PROJECT-INSTRUCTIONS.md)**

## Corpus import

Add books to the SoP or Bible collections using the **sopack** CLI
(`sopack-rs/`, a single Rust binary — macOS or Linux, no Python needed to
build or verify a pack). The workflow is:

1. Extract a book (EPUB, Markdown, text, sop_json) into a reviewable
   intermediate `book.json`, with the metadata you supply (flags or a
   `<source>.meta.toml`)
2. Pack it with embeddings into a `.sopack` file, then verify it offline
3. Upload and import it via the admin UI with a dry-run proof and rollback
   safety. The importer — not the CLI — decides book identity from the
   store: a taken code, or a title already live under another code, is
   refused at `preflight` (see [docs/IMPORT-API.md](docs/IMPORT-API.md) §3)

Steps 1–2 (metadata research through a verified pack) are the
**`corpus-prep`** project skill (`.claude/skills/corpus-prep/`, maintainers only,
not served by the server) — it drives `sopack extract/inspect/pack/
verify` end to end and hands the finished pack to you; it never uploads
or imports (step 3 is always a manual, confirmed action).

**References:**
- **[docs/IMPORT-PIPELINE.md](docs/IMPORT-PIPELINE.md)** — full design, stages,
  canary probes, and rollback / restore
- **[docs/IMPORT-API.md](docs/IMPORT-API.md)** — the server's import HTTP routes
- **sopack CLI** — `brew tap theDeniZ/qdrant https://github.com/theDeniZ/qdrant && brew install
  theDeniZ/qdrant/sopack`; releasing and tap details in **[Formula/README.md](Formula/README.md)**

## Development

```bash
pip install -r requirements.txt
QDRANT_URL=http://10.10.10.100:6333 ADMIN_PASSWORD=dev KEYS_DB=./keys.db \
  MCP_PORT=8765 ADMIN_PORT=8081 python -m app.server
```

`app/sop_tools.py` and `app/bible_tools.py` also run as stdio MCP servers
(`python app/sop_tools.py`). `app/versification.py` is a copy of sdarm's
`generator/src/sdarm/core/bible/versification.py`. (The old sdarm stdio copies
`translator/*_tools_mcp.py` are retired and archived.)

Books reach the corpus only as `.sopack` files through the admin UI's import service,
which stores the book metadata on the points themselves (there is no title table).
The old title scripts (`export_book_titles.py`, `merge_corpus_titles.py`,
`split_corpus.py`) are archived. When packing, always pass `--corpus` (`egw` for
Ellen White's works), `--author`, `--title` and, for a translation, `--book-pair <EN code>`.
