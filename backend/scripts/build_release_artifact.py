"""Build the release artifact from the reviewed working tree.

The Mission 5-9 work is uncommitted, so a commit id cannot identify it.  This
script packages exactly the source paths a release needs, writes a
``SHA256SUMS`` file over every member, and prints the digest of that checksum
file — the artifact's identity.  It never includes a virtual environment,
``node_modules``, build output, test-results, logs or any ``.env`` file.

    cd backend
    python scripts/build_release_artifact.py --output /tmp/aetrix-release.tar.gz

Deploy the artifact (or a commit whose contents match its ``SHA256SUMS``) and
nothing else; a dirty tree is never copied to the host wholesale.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import subprocess
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Source and configuration a release needs, by path relative to the repository.
INCLUDE = (
    "backend/app",
    "backend/migrations",
    "backend/prompts",
    "backend/alembic.ini",
    "backend/pyproject.toml",
    "backend/scripts",
    "backend/seed",
    "frontend/src",
    "frontend/tests",
    "frontend/package.json",
    "frontend/package-lock.json",
    "frontend/tsconfig.json",
    "frontend/vite.config.ts",
    "frontend/wrangler.jsonc",
    "frontend/index.html",
    "deploy",
    "docs/deployment",
    "docs/release",
    "benchmark",
)

# Everything below is excluded even when it sits inside an included directory.
EXCLUDE_DIRS = {
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "node_modules",
    "dist",
    "test-results",
    "playwright-report",
    ".tmp",
    "data",
}
EXCLUDE_SUFFIXES = {".pyc", ".pyo", ".log", ".sqlite3", ".tar.gz"}
EXCLUDE_NAMES = {".env", ".env.local", ".dev.vars", "SHA256SUMS", ".DS_Store"}


def included_files() -> list[Path]:
    files: list[Path] = []
    for relative in INCLUDE:
        path = ROOT / relative
        if path.is_file():
            files.append(path)
            continue
        if not path.is_dir():
            continue
        for candidate in sorted(path.rglob("*")):
            if not candidate.is_file():
                continue
            if any(part in EXCLUDE_DIRS for part in candidate.relative_to(ROOT).parts):
                continue
            if candidate.suffix in EXCLUDE_SUFFIXES or candidate.name in EXCLUDE_NAMES:
                continue
            files.append(candidate)
    return files


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, help="where to write the tarball")
    arguments = parser.parse_args()
    destination = Path(arguments.output).resolve()

    files = included_files()
    sums: list[str] = []
    for file in files:
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        sums.append(f"{digest}  {file.relative_to(ROOT).as_posix()}")
    checksums = "\n".join(sums) + "\n"
    checksum_digest = hashlib.sha256(checksums.encode("utf-8")).hexdigest()

    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True
    ).stdout.strip()
    branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=ROOT, capture_output=True, text=True
    ).stdout.strip()

    # Every member is written from bytes with a fixed header, and the gzip stream
    # carries no timestamp or file name, so two builds of one tree are the same
    # bytes. `tarfile.add` would copy each file's mtime, uid and gid and make the
    # archive differ between builds of identical content.
    def add_member(archive: tarfile.TarFile, name: str, data: bytes) -> None:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        info.mode = 0o644
        info.mtime = 0
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        archive.addfile(info, io.BytesIO(data))

    with (
        open(destination, "wb") as raw,
        gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as compressed,
        tarfile.open(fileobj=compressed, mode="w") as archive,
    ):
        for file in files:
            add_member(archive, file.relative_to(ROOT).as_posix(), file.read_bytes())
        add_member(archive, "SHA256SUMS", checksums.encode("utf-8"))

    print(f"branch: {branch}")
    print(f"commit: {commit} (working tree; contents are the release identity)")
    print(f"files: {len(files)}")
    print(f"artifact: {destination}")
    print(f"artifact_sha256: {hashlib.sha256(destination.read_bytes()).hexdigest()}")
    print(f"checksums_sha256: {checksum_digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
