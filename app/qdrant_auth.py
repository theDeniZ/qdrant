"""The optional Qdrant API key, for every request this server sends to Qdrant.

``QDRANT_API_KEY`` empty or unset means no key is sent. A Qdrant without a
configured key ignores the header, so the key can be set here first and be
switched on in Qdrant once every other consumer sends it too.
"""

from __future__ import annotations

import os


def api_key() -> str:
    return os.environ.get("QDRANT_API_KEY", "").strip()


def headers() -> dict[str, str]:
    key = api_key()
    return {"api-key": key} if key else {}
