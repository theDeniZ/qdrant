"""The usage skills, served by the MCP server itself (MCP Skills extension, SEP-2640).

The skills describe this server's own tools, so they ship in the same image: a deploy
updates both together, and nobody installs or re-uploads anything. ``skills/<name>/SKILL.md``
holds one skill; ``skills/references/*.md`` is shared, and every skill is served with all of it
as its own ``references/``.

* Clients with the extension list and load them natively (``skills/list``, ``skills/get``,
  ``resources/read`` of ``skill://<name>/…``).
* Every other client (scheduled tasks, ``claude -p``, the Agent SDK, older apps) reads the
  same text through the ``skill_get`` tool.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from mcp.extensions.skills.catalog import SkillCatalog
from mcp.extensions.skills.server import Skills
from mcp.server.mcpserver.exceptions import ToolError

SKILLS_DIR = Path(os.environ.get("SKILLS_DIR")
                  or Path(__file__).resolve().parent.parent / "skills")


@lru_cache(maxsize=1)
def catalog() -> SkillCatalog:
    """The skills of this image, validated once (a broken skill stops the start)."""
    shared = {f"references/{p.name}": p.read_bytes().decode("utf-8")
              for p in sorted((SKILLS_DIR / "references").glob("*.md"))}
    files = {}
    for main in sorted(SKILLS_DIR.glob("*/SKILL.md")):
        name = main.parent.name
        files[f"{name}/SKILL.md"] = main.read_bytes().decode("utf-8")
        files |= {f"{name}/{path}": text for path, text in shared.items()}
    return SkillCatalog(files)


def extension() -> Skills:
    return Skills(catalog())


def skill_get(name: str = "", file: str = "SKILL.md") -> dict:
    """Read how to use this server: its skills, for clients that do not list them as skills.

    Call it without arguments for the names and descriptions, then with a ``name`` and follow
    the returned text. A skill's text links to supporting files such as
    ``references/TOOLS.md``: read one by passing that path as ``file``.

    Returns:
        ``{"skills": [{name, description}]}`` without a name, else
        ``{"name", "file", "files", "text"}``.
    """
    cat = catalog()
    skills = {s.name: s for s in cat.skills.values()}
    if not name:
        return {"skills": [{"name": s.name, "description": s.description}
                           for _, s in sorted(skills.items())]}
    if name not in skills:
        raise ToolError(f"unknown skill {name!r}; available: {', '.join(sorted(skills))}")
    files = sorted(p.removeprefix(name + "/") for p in cat.files if p.startswith(name + "/"))
    if file not in files:
        raise ToolError(f"skill {name!r} has no file {file!r}; available: {', '.join(files)}")
    return {"name": name, "file": file, "files": files, "text": cat.files[f"{name}/{file}"]}
