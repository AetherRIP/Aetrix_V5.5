"""``RELEASE_METADATA.json`` is the only honest source of a release's identity.

A deployed process that prints a commit it cannot read is worse than one that
says nothing: the previous build served code from one commit while its metadata
named another.  These tests pin the three states that matter — present, absent
and malformed — against the same reader every endpoint uses.
"""

from __future__ import annotations

from app.core import release


def test_a_complete_metadata_file_names_the_release(monkeypatch):
    monkeypatch.setattr(
        release,
        "release_metadata",
        lambda: {
            "commit": "0123456789abcdef0123456789abcdef01234567",
            "release": "48b4d1f-local",
            "built_at": "2026-11-30T13:31:24+00:00",
            "migration_head": "0054_job_input_hash",
        },
    )

    assert release.release_field("commit") == "0123456789abcdef0123456789abcdef01234567"
    assert release.release_field("release") == "48b4d1f-local"
    assert release.release_field("migration_head") == "0054_job_input_hash"


def test_missing_metadata_claims_nothing(monkeypatch):
    monkeypatch.setattr(release, "release_metadata", dict)

    for name in ("commit", "release", "built_at", "migration_head"):
        assert release.release_field(name) is None


def test_malformed_values_are_not_printed(monkeypatch):
    """A container or a blank string is not an identity."""

    monkeypatch.setattr(
        release,
        "release_metadata",
        lambda: {
            "commit": {"sha": "0123456"},
            "release": ["48b4d1f"],
            "built_at": "   ",
            "migration_head": 54,
        },
    )

    assert release.release_field("commit") is None
    assert release.release_field("release") is None
    assert release.release_field("built_at") is None
    # A scalar is nameable even when the file wrote it as a number.
    assert release.release_field("migration_head") == "54"


def test_an_unreadable_file_is_treated_as_absent(tmp_path, monkeypatch):
    broken = tmp_path / release.METADATA_FILENAME
    broken.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(release, "_ROOT", tmp_path)
    release.release_metadata.cache_clear()
    try:
        assert release.release_metadata() == {}
        assert release.release_field("commit") is None
    finally:
        release.release_metadata.cache_clear()
