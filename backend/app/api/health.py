"""Liveness, readiness and version endpoints.

``/health`` answers even when the database is down; ``/ready`` executes a real
query and refuses to claim readiness if it fails.  A load balancer should route
on ``/ready``, not on the process merely existing.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import ENGINE_NAME, __version__
from ..core.config import Settings, get_settings
from ..core.errors import ErrorCode
from ..core.release import release_field
from ..db.session import get_db_session
from ..schemas.api import HealthRead, ReadinessRead
from ..schemas.status import SystemStatusRead
from ..services.status import read_system_status

router = APIRouter(tags=["system"])


@router.get("/health", response_model=HealthRead)
def health() -> HealthRead:
    """Liveness, plus the identity of the artifact that is running.

    The release fields come from ``RELEASE_METADATA.json`` inside the installed
    release, which the deploy writes from the build it installed.  Reading it is
    a cached file read, so this endpoint still answers when the database is
    down: liveness must not depend on a query.  A release with no metadata is
    reported as null rather than guessed from the repository.
    """

    return HealthRead(
        status="ok",
        service=ENGINE_NAME,
        version=__version__,
        commit=release_field("commit"),
        release=release_field("release"),
        built_at=release_field("built_at"),
        migration_head=release_field("migration_head"),
    )


@router.get("/version", response_model=HealthRead)
def version(settings: Settings = Depends(get_settings)) -> HealthRead:
    """Environment, engine version and the release's own provenance.

    ``commit`` and ``release`` are read from the artifact's metadata file, so they
    describe the code that is running rather than the code someone meant to run.
    """

    return HealthRead(
        status=settings.env.value,
        service=ENGINE_NAME,
        version=__version__,
        commit=release_field("commit"),
        release=release_field("release"),
        built_at=release_field("built_at"),
        migration_head=release_field("migration_head"),
    )


@router.get("/status", response_model=SystemStatusRead)
def status(
    session: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> SystemStatusRead:
    """Every subsystem, observed separately.

    A 200 here is not a claim that everything works: it says the API answered.
    The body carries the database probe, the worker heartbeat and the feature
    registry, each with its own state.
    """

    return read_system_status(session, settings)


@router.get("/ready", response_model=ReadinessRead)
def ready(session: Session = Depends(get_db_session)) -> ReadinessRead | JSONResponse:
    """Readiness: the database answers, and it is at the release's migration.

    The applied migration is read from ``alembic_version``, so it describes the
    database rather than the artifact.  Readiness is the one place that must
    touch the database; that is why the migration head is reported here and not
    on ``/health``.
    """

    try:
        session.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "code": str(ErrorCode.SERVICE_NOT_READY),
                    "message": "The database is not reachable.",
                    "details": {},
                }
            },
        )
    applied = _applied_migration(session)
    expected = release_field("migration_head")
    return ReadinessRead(
        status="ready",
        database="ok",
        migration_head=applied,
        # Only a release that shipped its own head can say whether the database
        # matches it.  Without metadata this stays null instead of guessing.
        migrations_current=(applied == expected) if expected and applied else None,
    )


def _applied_migration(session: Session) -> str | None:
    """The revision the database is actually on (one indexed row)."""

    try:
        revision = session.execute(text("SELECT version_num FROM alembic_version")).scalar()
    except Exception:
        # A database without an alembic_version table has no applied revision.
        # The transaction is still usable for this response only, so roll back
        # to leave the session clean.
        session.rollback()
        return None
    return str(revision) if revision else None
