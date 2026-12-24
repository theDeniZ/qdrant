"""Networked, read-only Qdrant MCP server (SoP + Bible tools).

Endpoints (Streamable HTTP, stateless, JSON responses)::

    /mcp        all nine lookup tools + the skills — for the claude.ai custom connector
    /sop/mcp    the six sop_* tools   (drop-in for a local "sop-tools")
    /bible/mcp  the three bible_* tools (drop-in for a local "bible-tools")
    /healthz    unauthenticated liveness probe
    /.well-known/oauth-*, /oauth/*   OAuth sign-in (``auth.py``)

Every MCP request needs a valid, unrevoked API key as
``Authorization: Bearer <key>``, or an OAuth access token obtained with one
(``auth.py``: the key as client secret, or pasted on the sign-in page). Keys
are managed in the admin UI (``admin.py``) on a separate, non-public port.

``/mcp`` also serves the usage skills (``skills.py``): natively to clients with the MCP
Skills extension, and through the ``skill_get`` tool to every other client.

Only the read tools of ``sop_tools`` / ``bible_tools`` are registered; the
server talks to Qdrant with search/scroll/GET calls only, and every tool is
annotated ``readOnlyHint`` so clients need not ask before calling it. Every tool
call is rate-limited per key (``ratelimit.py``) and logged (``calllog.py``).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import threading
import time

import anyio
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from . import admin, auth, bible_tools, calllog, keystore, ratelimit, seed, skills, sop_tools

log = logging.getLogger("qdrant-mcp")

SOP_TOOLS = [sop_tools.sop_lookup, sop_tools.sop_book_paragraphs, sop_tools.sop_list_books,
             sop_tools.sop_context, sop_tools.sop_parallel, sop_tools.sop_by_bible_ref]
BIBLE_TOOLS = [bible_tools.bible_search, bible_tools.bible_lookup,
               bible_tools.bible_list_translations]

# One shared embedder (the e5-large model is ~2 GB in RAM); lock the lazy load
# because tools now run in worker threads.
_embed_lock = threading.Lock()
_load_embedder = sop_tools._get_embedder


def _shared_embedder():
    with _embed_lock:
        return _load_embedder()


sop_tools._get_embedder = _shared_embedder
bible_tools._get_embedder = _shared_embedder


def _threaded(fn):
    """Async wrapper so blocking Qdrant/embedding calls don't stall the loop."""
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))
        except ToolError:
            raise
        except Exception as exc:
            # SDK 2 shows a client only the text of a ToolError. The lookup tools explain a
            # wrong argument (or an unreachable Qdrant) in plain exceptions, so pass that on.
            if not isinstance(exc, (ValueError, LookupError)):
                log.exception("tool %s failed", fn.__name__)
            raise ToolError(str(exc)) from exc
    return wrapper


def _transport_security() -> TransportSecuritySettings:
    hosts = [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if not hosts:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=hosts,
        allowed_origins=[f"https://{h}" for h in hosts] + [f"http://{h}" for h in hosts])


_READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                             idempotent_hint=True, open_world_hint=False)


def _reported_error(result) -> str:
    """The lookup tools return some failures as ``{"error": …}`` instead of raising."""
    data = getattr(result, "structured_content", None)
    if not isinstance(data, dict):
        try:
            data = json.loads(result.content[0].text)
        except (AttributeError, IndexError, TypeError, ValueError):
            return ""
    return str(data["error"]) if isinstance(data, dict) and data.get("error") else ""


class LoggedMCP(MCPServer):
    """Applies the key's rate limit to every tool call and logs how the call ended."""

    async def call_tool(self, name, arguments, context=None):
        key = auth.current_key.get() or {"id": None, "name": "", "limit_level": "standard"}
        searches = ratelimit.searches_in(name, arguments)
        start = time.monotonic()
        outcome, error = "error", "cancelled"       # what stands if the client goes away
        try:
            refused = ratelimit.check(key["id"], key["limit_level"], searches)
            if refused:
                outcome, error = "limited", refused
                raise ToolError(refused)
            result = await super().call_tool(name, arguments, context)
            error = _reported_error(result)
            outcome = "error" if error else "ok"
            return result
        except Exception as exc:
            error = str(exc)
            raise
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(functools.partial(
                    calllog.record, key_id=key["id"], key_name=key["name"], endpoint=self.name,
                    tool=name, outcome=outcome, searches=searches, error=error, args=arguments,
                    duration_ms=int((time.monotonic() - start) * 1000)))


def _build_mcp(name: str, tools, instructions: str, with_skills: bool = False) -> MCPServer:
    mcp = LoggedMCP(name, instructions=instructions,
                    extensions=[skills.extension()] if with_skills else [])
    for fn in tools:
        mcp.add_tool(_threaded(fn), annotations=_READ_ONLY)
    return mcp


def _http_app(mcp: MCPServer, path: str) -> Starlette:
    return mcp.streamable_http_app(streamable_http_path=path, stateless_http=True,
                                   json_response=True, transport_security=_transport_security())


_INSTR_SOP = ("Read-only Spirit of Prophecy (Ellen G. White) paragraph lookup against a "
              "multilingual Qdrant index. Query in the language you want results in.")
_INSTR_BIBLE = ("Read-only Bible verse lookup and semantic search across the indexed "
                "translations. OSIS keys are KJV-numbered; mind versification differences.")
_INSTR_SKILLS = ("Before quoting Scripture or Ellen White, load the matching skill of this server: "
                 "corpus-lookup (retrieve a verse or passage), corpus-research (a theme or a "
                 "verse), quote-verify (check quotations), quote-translate (quotations in another "
                 "language). If this client does not list them as skills, read them with skill_get.")

# The skills need both tool families, so only the full endpoint serves them.
MCP_PATHS = [
    ("/mcp", ("qdrant-tools", SOP_TOOLS + BIBLE_TOOLS + [skills.skill_get],
              " ".join((_INSTR_SOP, _INSTR_BIBLE, _INSTR_SKILLS)), True)),
    ("/sop/mcp", ("sop-tools", SOP_TOOLS, _INSTR_SOP, False)),
    ("/bible/mcp", ("bible-tools", BIBLE_TOOLS, _INSTR_BIBLE, False)),
]
SERVERS = [(_build_mcp(*spec), path) for path, spec in MCP_PATHS]


@contextlib.asynccontextmanager
async def _lifespan(app):
    keystore.init()
    calllog.init()
    # The persistent volume outlives the image, so the import pipeline's
    # working directories are established here rather than in the Dockerfile —
    # an existing named volume never receives a rebuilt image's new
    # directories. See app/seed.py. (Corpus data and metadata live in Qdrant
    # only; nothing about the corpus is kept on the volume.)
    seed.ensure_data_dirs()
    seed.remove_legacy_files()
    async with contextlib.AsyncExitStack() as stack:
        for s, _ in SERVERS:
            await stack.enter_async_context(s.session_manager.run())
        if os.environ.get("WARM_EMBEDDER", "1") == "1":
            threading.Thread(target=_shared_embedder, daemon=True).start()
        threading.Thread(target=sop_tools.warm_books, daemon=True).start()
        yield


async def _healthz(request):
    return PlainTextResponse("ok")


def _build_mcp_app() -> Starlette:
    routes = [Route("/healthz", _healthz)] + auth.routes([p for p, _ in MCP_PATHS])
    for s, path in SERVERS:
        routes.extend(_http_app(s, path).routes)
    return Starlette(routes=routes, lifespan=_lifespan)


app = auth.ApiKeyMiddleware(_build_mcp_app())


async def _serve() -> None:
    keystore.init()
    calllog.init()
    mcp_port = int(os.environ.get("MCP_PORT", "8765"))
    admin_port = int(os.environ.get("ADMIN_PORT", "8081"))
    if not os.environ.get("ADMIN_PASSWORD"):
        log.warning("ADMIN_PASSWORD not set — admin UI will reject every request")
    servers = [
        uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=mcp_port,
                                      proxy_headers=True, forwarded_allow_ips="*")),
        uvicorn.Server(uvicorn.Config(admin.app, host="0.0.0.0", port=admin_port)),
    ]
    await asyncio.gather(*(s.serve() for s in servers))


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
