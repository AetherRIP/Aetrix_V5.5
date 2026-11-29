"""Read-only inventory of the prompt versions the production database knows.

The prompt registry refuses to reuse a version number whose content hash has
changed, so a release that ships ``v2`` must match the ``v2`` row already
stored. This prints those rows; it issues SELECTs only.

    sudo -n /opt/aetrix/releases/c8bdbef/.venv/bin/python \
        /tmp/inspect_prompt_versions.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import sqlalchemy as sa

ENV_FILE = Path("/opt/aetrix/shared/.env")


def load_environment() -> None:
    for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip().rstrip("\r")
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def main() -> None:
    load_environment()
    sys.path.insert(0, str(Path("/opt/aetrix/current")))
    from app.core.config import get_settings

    url = get_settings().database.url
    engine = sa.create_engine(url.get_secret_value() if hasattr(url, "get_secret_value") else url)
    with engine.connect() as connection:
        rows = connection.execute(
            sa.text(
                "SELECT prompt_id, version, content_hash, path, created_at "
                "FROM prompt_versions ORDER BY prompt_id, version"
            )
        )
        for prompt_id, version, content_hash, path, created_at in rows:
            print(
                f"{prompt_id} v{version} {content_hash[:16]} "
                f"{path} {created_at:%Y-%m-%d %H:%M}"
            )


if __name__ == "__main__":
    main()
