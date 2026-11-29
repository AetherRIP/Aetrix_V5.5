"""A new prompt version registered by two parallel batches at once.

Batches of one document run concurrently, so the first extraction with a new
prompt version can have two threads insert the same ``(prompt_id, version)``
row. The unique constraint is the truth; the loser must adopt the winner's row
instead of failing its batch.
"""

from __future__ import annotations

import pytest
from app.core.errors import AppError
from app.db.models import PromptVersion
from app.db.repositories import PromptVersionRepository
from sqlalchemy.exc import IntegrityError

HASH = "d0998d47072e380b9b89c054ec5a928b89ef4bddf774a5bb4ec2c7b3072e6d71"


class _Nested:
    def __init__(self, session: _WinningSession) -> None:
        self.session = session

    def __enter__(self) -> _Nested:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is IntegrityError:
            self.session.insert_attempts += 1
            return False
        return False


class _WinningSession:
    """No row at first; the competing thread's row appears when the insert loses."""

    def __init__(self, winner: PromptVersion | None) -> None:
        self.winner = winner
        self.insert_attempts = 0
        self.reads = 0
        self.added: list[PromptVersion] = []

    def scalar(self, _statement):
        self.reads += 1
        return None if self.reads == 1 else self.winner

    def add(self, row: PromptVersion) -> None:
        self.added.append(row)

    def flush(self) -> None:
        raise IntegrityError("INSERT INTO prompt_versions", {}, Exception("duplicate key"))

    def begin_nested(self) -> _Nested:
        return _Nested(self)


def _winner() -> PromptVersion:
    return PromptVersion(
        prompt_id="blueprint_extraction",
        version=3,
        content_hash=HASH,
        path="/opt/aetrix/current/prompts/blueprint_extraction/v3.md",
        model_role="primary",
    )


def test_the_losing_batch_adopts_the_winning_row() -> None:
    session = _WinningSession(_winner())
    row = PromptVersionRepository(session).get_or_create(  # type: ignore[arg-type]
        prompt_id="blueprint_extraction",
        version=3,
        content_hash=HASH,
        path="/opt/aetrix/releases/8ed3393/prompts/blueprint_extraction/v3.md",
        model_role="primary",
    )
    assert row is session.winner
    assert session.insert_attempts == 1


def test_a_competing_row_with_different_content_is_still_a_conflict() -> None:
    winner = _winner()
    winner.content_hash = "0" * 64
    session = _WinningSession(winner)
    with pytest.raises(AppError) as raised:
        PromptVersionRepository(session).get_or_create(  # type: ignore[arg-type]
            prompt_id="blueprint_extraction",
            version=3,
            content_hash=HASH,
            path="/opt/aetrix/releases/8ed3393/prompts/blueprint_extraction/v3.md",
            model_role="primary",
        )
    assert "without incrementing its version" in str(raised.value)
