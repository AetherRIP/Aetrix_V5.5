"""Apply the release's pending Alembic revisions on the VM, recording the schema.

Runs as root because /opt/aetrix/shared/.env is readable only by the service
account and root. The file is parsed as literal ``KEY=VALUE`` lines: one value
contains spaces, which is legal for systemd's EnvironmentFile but not for the
shell, so this step must not source it.

The production database is at 0046_platform_settings and the committed release
ships one further revision, 0047_criterion_adjudication: a nullable column and
widened CHECK vocabularies. Nothing is dropped and no row is rewritten.

    sudo -n /opt/aetrix/releases/c8bdbef/.venv/bin/python \
        /tmp/apply_pending_migration.py
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

RELEASE = Path("/opt/aetrix/releases/c8bdbef")
ENV_FILE = Path("/opt/aetrix/shared/.env")
SCHEMA_SCRIPT = Path("/tmp/inspect_production_schema.py")


def load_environment() -> None:
    for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip().rstrip("\r")
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def run_schema(label: str) -> None:
    print(f"=== schema {label} ===")
    result = subprocess.run(
        [sys.executable, str(SCHEMA_SCRIPT)],
        cwd=RELEASE,
        text=True,
        capture_output=True,
        check=False,
    )
    print(result.stdout.rstrip())
    if result.returncode != 0:
        print("schema inspection failed:", result.stderr.strip()[-2000:])
        raise SystemExit(result.returncode)


def run_alembic(*args: str) -> None:
    from alembic.config import main

    print(f"=== alembic {' '.join(args)} ===")
    main(argv=["-c", str(RELEASE / "alembic.ini"), *args], prog="alembic")


def main() -> None:
    load_environment()
    # The ini records ``script_location = migrations``, resolved against the
    # working directory, so every Alembic call must run from the release root.
    os.chdir(RELEASE)
    run_schema("before")
    run_alembic("upgrade", "head")
    run_schema("after")
    run_alembic("current")


if __name__ == "__main__":
    main()
