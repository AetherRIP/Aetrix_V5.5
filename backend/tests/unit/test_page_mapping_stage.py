"""Which documents the mapping stage still has to map, and how it asks.

Two faults this pins, both found on a live correction job:

* ``session.scalars(...)`` returns a ``ScalarResult``, which has no ``limit``; the
  first version of this stage killed a job with ``AttributeError`` after the paper
  had already been marked.  The stage reads rows through ``session.execute(...)``.
* A mapping recorded as ``PARTIAL`` means some pages were never located.  Treating
  that as final froze the paper's coverage gap: no later attempt could map the
  missing pages, so every question stayed flagged.  Only a document that records
  itself ``MAPPED`` may skip the mapper.
"""

from __future__ import annotations

import uuid

from app.correction.aetrix.pipeline import pending_mapping_documents


class _Rows:
    def __init__(self, rows: list[tuple[uuid.UUID, str]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[uuid.UUID, str]]:
        return self._rows


class _Session:
    """A session that answers the mapping-status query and nothing else."""

    def __init__(self, statuses: list[tuple[uuid.UUID, str]]) -> None:
        self.statuses = statuses
        self.statements: list[object] = []

    def execute(self, statement: object) -> _Rows:
        self.statements.append(statement)
        return _Rows(self.statuses)

    def scalars(self, statement: object):  # pragma: no cover - must not be used
        raise AssertionError("the mapping stage must not call session.scalars()")

    def scalar(self, statement: object):  # pragma: no cover - must not be used
        raise AssertionError("the mapping stage must not call session.scalar()")


def test_a_fully_mapped_document_is_not_mapped_again() -> None:
    document_id = uuid.uuid4()
    session = _Session([(document_id, "MAPPED")])

    pending = pending_mapping_documents(
        session, uuid.uuid4(), [document_id]  # type: ignore[arg-type]
    )

    assert pending == []
    statement = str(session.statements[0]).upper()
    assert "MAPPING_STATUS" in statement


def test_a_partial_mapping_stays_closable() -> None:
    partial = uuid.uuid4()
    unverified = uuid.uuid4()
    done = uuid.uuid4()
    session = _Session(
        [(partial, "PARTIAL"), (unverified, "UNVERIFIED"), (done, "MAPPED")]
    )

    pending = pending_mapping_documents(
        session, uuid.uuid4(), [partial, unverified, done]  # type: ignore[arg-type]
    )

    assert pending == [partial, unverified]


def test_no_documents_means_no_query() -> None:
    session = _Session([])

    assert pending_mapping_documents(session, uuid.uuid4(), []) == []  # type: ignore[arg-type]
    assert session.statements == []
