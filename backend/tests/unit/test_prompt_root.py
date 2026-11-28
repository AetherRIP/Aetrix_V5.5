"""The worker must find its prompt assets in an installed release.

``prompts/`` lives beside the release root, never inside the installed
distribution.  The API imports ``app`` from the release (uvicorn puts the working
directory on ``sys.path``) and resolves the manifest relative to the package;
the worker's console script imports the installed copy, so the package-relative
path points into ``site-packages`` where no manifest exists — which is exactly
how a real job failed after its criteria had already been stored.
"""

from __future__ import annotations

from pathlib import Path

from app.core.config import resolve_prompt_root


def _package_file(root: Path) -> Path:
    """A path shaped like ``<root>/app/core/config.py``."""

    config = root / "app" / "core" / "config.py"
    config.parent.mkdir(parents=True)
    config.write_text("# placeholder\n", encoding="utf-8")
    return config


def _with_manifest(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "manifest.json").write_text('{"prompts": []}', encoding="utf-8")
    return directory


def test_source_layout_wins(tmp_path: Path) -> None:
    source_root = tmp_path / "backend"
    _with_manifest(source_root / "prompts")
    other = _with_manifest(tmp_path / "elsewhere" / "prompts")

    assert resolve_prompt_root(_package_file(source_root), other.parent) == (
        source_root / "prompts"
    )


def test_installed_copy_falls_back_to_the_working_directory(tmp_path: Path) -> None:
    site_packages = tmp_path / "release" / ".venv" / "lib" / "python3.12" / "site-packages"
    package_file = _package_file(site_packages)
    release_root = tmp_path / "release"
    _with_manifest(release_root / "prompts")

    # The package-relative path (site-packages/prompts) does not exist; the
    # working directory is the release root, which carries the manifest.
    assert resolve_prompt_root(package_file, release_root) == release_root / "prompts"


def test_a_prompts_directory_without_a_manifest_is_not_accepted(tmp_path: Path) -> None:
    site_packages = tmp_path / "release" / ".venv" / "lib" / "python3.12" / "site-packages"
    package_file = _package_file(site_packages)
    release_root = tmp_path / "release"
    (release_root / "prompts").mkdir(parents=True)

    # An empty directory is not evidence of prompts: the answer stays the
    # package-relative path so the failure still names where it looked.
    assert resolve_prompt_root(package_file, release_root) == site_packages / "prompts"


def test_missing_everywhere_reports_the_package_relative_path(tmp_path: Path) -> None:
    site_packages = tmp_path / "release" / ".venv" / "lib" / "python3.12" / "site-packages"
    package_file = _package_file(site_packages)

    assert resolve_prompt_root(package_file, tmp_path / "empty") == (
        site_packages / "prompts"
    )
