"""Write the release metadata that ships inside a production artifact.

The artifact is built from a commit, and this file records which one: the commit,
the release id the deploy script installs under, the build time and the Alembic
head the release expects.  ``GET /version`` reads it back, so the running process
can never claim a release it is not.

The file is generated, never committed: the build writes it into an extracted
copy of ``git archive`` output, so the tree that is archived stays exactly the
commit and no untracked file leaks into the artifact.

    python scripts/write_release_metadata.py --out <dir>/RELEASE_METADATA.json \
        --commit <sha> --release <release-id>
"""

from __future__ import annotations

import argparse
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]


def alembic_head() -> str | None:
    """The single migration head this release expects, read offline."""

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(BACKEND / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND / "migrations"))
    try:
        heads = ScriptDirectory.from_config(config).get_heads()
    except Exception:
        return None
    return heads[0] if len(heads) == 1 else ",".join(sorted(heads)) or None


def _git(*arguments: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", *arguments], cwd=BACKEND.parent, text=True, capture_output=True, check=False
        )
    except OSError:
        return None
    value = result.stdout.strip()
    return value or None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True)
    parser.add_argument("--commit")
    parser.add_argument("--release")
    #: Set when the artifact was cut from a working tree rather than a commit.
    #: The installed release has no ``.git``, so it cannot discover this itself.
    parser.add_argument("--working-tree-dirty", action="store_true")
    arguments = parser.parse_args()

    commit = arguments.commit or _git("rev-parse", "HEAD") or "unknown"
    subject = _git("log", "-1", "--pretty=%s") or ""
    dirty = arguments.working_tree_dirty or bool(_git("status", "--porcelain"))
    payload = {
        "commit": commit,
        "commit_short": commit[:9],
        "commit_subject": subject,
        "release": arguments.release or commit[:9],
        "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "migration_head": alembic_head(),
        # The build must be reproducible from the commit: a dirty tree is recorded
        # rather than hidden, so an operator can see it was not.
        "working_tree_dirty": dirty,
    }

    target = Path(arguments.out)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload))
    if dirty:
        print("warning: the working tree is dirty; the artifact still comes from the commit")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
