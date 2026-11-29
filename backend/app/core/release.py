"""What release this process is actually running.

The deployed tree carries a ``RELEASE_METADATA.json`` written at build time from
the commit the artifact was produced from.  Reading it back is the only way
``/version`` can name a release honestly: the previous build had metadata that
said ``778d674-local`` while serving different code, which is worse than having
none.

When the file is absent (a test checkout, a development tree) every field is
``None`` and the endpoint says so instead of inventing an identity.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

#: Backend root: ``<release>/app/core/release.py`` -> ``<release>``.
_ROOT = Path(__file__).resolve().parents[2]
METADATA_FILENAME = "RELEASE_METADATA.json"


@lru_cache(maxsize=1)
def release_metadata() -> dict[str, Any]:
    path = _ROOT / METADATA_FILENAME
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def release_field(name: str) -> str | None:
    value = release_metadata().get(name)
    return str(value) if value not in (None, "") else None


__all__ = ["METADATA_FILENAME", "release_field", "release_metadata"]
