"""Typed configuration.

Every value is read from ``AETRIX_*`` environment variables (or ``backend/.env``
for development).  Production validation is deliberately strict: the engine
refuses to start with development authentication, a non-PostgreSQL database or
an unset credential-encryption key.  A misconfigured deployment must fail at
boot, not silently mark papers with weaker settings.

No secret is ever stored in this module, printed by ``repr`` or written to a log:
``SecretStr`` fields hide their value and the application only reads them at the
point of use.
"""

from __future__ import annotations

import logging
import os
import secrets
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from ..correction.transcription import TRANSCRIPTION_REQUEST_MAX_PAGES
from .marking_policy import (
    PRIMARY_MARKING_MODELS,
    PRODUCTION_MARKING_MODEL,
    SECONDARY_MARKING_MODELS,
    assignment_problem,
    marking_group,
    marking_model_problem,
)
from .model_permissions import (
    AICapability,
    PermissionStatus,
    permission_for,
    permission_problem,
    role_configuration_problem,
)
from .model_registry import get_model

DEV_ENCRYPTION_KEY = "dev-only-not-for-production-rotate-me-0000000000="

#: The one correction engine this build contains.  Historical rows may name
#: engines that no longer exist; those values are read as stored, never rewritten.
CORRECTION_ENGINE_NAME = "aetrix_v5_5"
CORRECTION_ENGINE_VERSION = "5.5.0"

#: The engine-selection variable earlier builds read.  Selection is gone, so a
#: deployment that still asks for another engine must fail at startup rather
#: than silently run this one instead.
OBSOLETE_CORRECTION_ENGINE_ENV = "AETRIX_ENGINE__CORRECTION_ENGINE"

#: Files the settings layer reads, relative to the working directory.
ENV_FILES = (".env", "backend/.env")


def _obsolete_engine_setting() -> str | None:
    """The obsolete engine-selection value, from the environment or an env file.

    ``backend/.env`` is read by the settings layer itself, so a value written
    there is as real as an exported variable and is refused the same way.  The
    value is returned, never logged.
    """

    for key, value in os.environ.items():
        if key.upper() == OBSOLETE_CORRECTION_ENGINE_ENV:
            return value
    for name in ENV_FILES:
        path = Path(name)
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            entry = line.strip()
            if not entry or entry.startswith("#") or "=" not in entry:
                continue
            key, _, value = entry.partition("=")
            if key.strip().upper() == OBSOLETE_CORRECTION_ENGINE_ENV:
                return value.strip().strip("\"'")
    return None


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


class ReviewMode(StrEnum):
    ECONOMY = "ECONOMY"
    BALANCED = "BALANCED"
    ACCURACY = "ACCURACY"


class DatabaseSettings(BaseModel):
    """PostgreSQL only.  SQLite is not a supported production dialect."""

    url: SecretStr
    #: A Supabase *session* pooler allows only 15 clients for the whole project,
    #: shared by the API, the worker and any migration process.  The old defaults
    #: (5 + 10 overflow per process) let two services alone reach 30 and produced
    #: intermittent ``EMAXCONNSESSION`` 500s.  Five connections per process keeps
    #: two services at 10 with headroom for migrations; raise it deliberately,
    #: never by reverting to a per-process ceiling above the project's pool size.
    pool_size: int = Field(default=4, ge=1, le=50)
    max_overflow: int = Field(default=1, ge=0, le=100)
    pool_pre_ping: bool = True
    pool_recycle_seconds: int = Field(default=1800, ge=60)
    statement_timeout_ms: int = Field(default=15_000, ge=1_000, le=300_000)

    def dsn(self) -> str:
        return self.url.get_secret_value()


class AuthSettings(BaseModel):
    supabase_url: str | None = None
    jwks_url: str | None = None
    jwt_secret: SecretStr | None = None
    jwt_audience: str = "authenticated"
    jwt_issuer: str | None = None
    dev_mode: bool = False
    dev_tenant_id: UUID | None = None
    dev_user_id: UUID | None = None

    #: Open access admits any verified identity into one shared workspace instead
    #: of refusing every account that has no invitation.  It is a deliberate
    #: posture for a private pilot deployment, not a default: it never widens
    #: tenancy (every read stays scoped to that one workspace), the workspace is
    #: resolved from this setting rather than from a token or a request body, and
    #: every admission is written to the audit log as ``method: open_access``.
    open_access: bool = False
    open_access_tenant_slug: str = "pilot"
    open_access_tenant_name: str = "Pilot workspace"
    open_access_role: Literal["OWNER", "ADMIN", "TEACHER", "REVIEWER", "VIEWER"] = "TEACHER"

    @field_validator("jwt_secret", mode="before")
    @classmethod
    def _empty_secret_is_none(cls, value: Any) -> Any:
        if value == "" or value is None:
            return None
        return value

    @field_validator("dev_tenant_id", "dev_user_id", mode="before")
    @classmethod
    def _empty_uuid_is_none(cls, value: Any) -> Any:
        if value == "" or value is None:
            return None
        return value

    @field_validator("open_access_tenant_slug", "open_access_tenant_name")
    @classmethod
    def _open_access_field_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("open-access workspace fields must not be blank")
        return value.strip()

    @field_validator("jwks_url", "supabase_url", "jwt_issuer", mode="before")
    @classmethod
    def _empty_string_is_none(cls, value: Any) -> Any:
        if value == "":
            return None
        return value


class PlatformAdminSettings(BaseModel):
    """Supabase Auth administration for platform account management.

    Absent configuration is a normal, reported state: the account routes answer
    ``ADMIN_NOT_CONFIGURED`` rather than pretending to list accounts.  The key is
    a ``SecretStr`` and is only read at the point of use; it is never logged,
    returned in a response or compiled into the browser bundle.
    """

    supabase_url: str | None = None
    service_role_key: SecretStr | None = None
    timeout_seconds: int = Field(default=15, ge=5, le=60)
    #: A hard ceiling on accounts read per request.  The response says when the
    #: ceiling was reached instead of silently showing a partial list.
    max_accounts: int = Field(default=5000, ge=1, le=50_000)
    page_size: int = Field(default=200, ge=1, le=1000)
    #: How long the platform overview reuses its Supabase role census.  Reading
    #: every account pages the admin API, so a dashboard refresh must not do it
    #: each time; a manual refresh bypasses this cache.
    census_ttl_seconds: int = Field(default=60, ge=0, le=3600)

    @field_validator("supabase_url", "service_role_key", mode="before")
    @classmethod
    def _empty_string_is_none(cls, value: Any) -> Any:
        if value == "" or value is None:
            return None
        return value

    def configured(self) -> bool:
        return bool(self.supabase_url and self.service_role_key)


class ClassroomSettings(BaseModel):
    """Google Classroom OAuth client and discovery bounds.

    Absent configuration is a reported state: the Classroom screens say OAuth
    is not configured and never fabricate a connected account.  The client
    secret is a ``SecretStr``; tokens are encrypted separately with the
    credential-encryption key before they touch the database.
    """

    client_id: str | None = None
    client_secret: SecretStr | None = None
    #: The frontend route Google redirects to.  It must be registered byte for
    #: byte on the Google OAuth client; it is never derived from a request Host.
    redirect_uri: str | None = None
    auth_url: str = "https://accounts.google.com/o/oauth2/v2/auth"
    token_url: str = "https://oauth2.googleapis.com/token"
    revoke_url: str = "https://oauth2.googleapis.com/revoke"
    api_base_url: str = "https://classroom.googleapis.com/v1"
    drive_base_url: str = "https://www.googleapis.com/drive/v3"
    userinfo_url: str = "https://openidconnect.googleapis.com/v1/userinfo"
    timeout_seconds: int = Field(default=20, ge=5, le=60)
    #: One request is retried at most this many times for a 429 or 5xx.
    request_attempts: int = Field(default=3, ge=1, le=5)
    retry_backoff_seconds: float = Field(default=0.5, ge=0.0, le=10.0)
    #: Per-course ceilings.  Reaching one truncates the sync and says so.
    max_roster_students: int = Field(default=5000, ge=1, le=50_000)
    max_submissions: int = Field(default=5000, ge=1, le=50_000)
    #: Largest attachment fetched from Drive.  A larger file is refused
    #: with an explicit reason; it is never silently dropped.
    max_attachment_bytes: int = Field(
        default=25_000_000, ge=1_000_000, le=100_000_000
    )
    #: A short window for the signed OAuth state.  The code exchange also
    #: verifies that the state belongs to the authenticated workspace account.
    state_ttl_seconds: int = Field(default=600, ge=60, le=1800)
    max_courses: int = Field(default=2000, ge=1, le=10_000)
    # -- automatic submission monitoring ----------------------------------
    #: The worker's monitoring thread is off unless a deployment asks for it.
    #: Even then, no assignment is polled until a teacher enables monitoring on
    #: that coursework: the two switches are separate on purpose.
    monitoring_enabled: bool = False
    monitor_interval_seconds: int = Field(default=300, ge=60, le=86_400)
    #: Failures back off exponentially from the interval up to this ceiling.
    monitor_max_backoff_seconds: int = Field(default=3600, ge=60, le=86_400)
    #: How many due assignments one cycle will poll before waiting for the next.
    monitor_max_per_cycle: int = Field(default=10, ge=1, le=200)
    #: How long the worker waits between two monitoring cycles.
    monitor_tick_seconds: int = Field(default=60, ge=10, le=3600)
    #: A Google Workspace document larger than this is refused rather than
    #: exported into memory.
    monitor_max_pages: int = Field(default=80, ge=1, le=500)
    #: A file this small cannot be a usable answer script.  Deliberately low:
    #: a one-page PDF with a few lines of text is legitimately under 2 KB, and
    #: a page-level check is the real test of usability.
    monitor_min_bytes: int = Field(default=512, ge=1)

    @field_validator("client_id", "client_secret", "redirect_uri", mode="before")
    @classmethod
    def _empty_string_is_none(cls, value: Any) -> Any:
        if value == "" or value is None:
            return None
        return value

    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret and self.redirect_uri)


class SecuritySettings(BaseModel):
    encryption_key: SecretStr | None = None
    max_upload_bytes: int = Field(default=25 * 1024 * 1024, ge=1024)
    allowed_mime_types: tuple[str, ...] = ("application/pdf", "image/png", "image/jpeg")
    signed_url_ttl_seconds: int = Field(default=300, ge=30, le=3600)

    @field_validator("encryption_key", mode="before")
    @classmethod
    def _empty_key_is_none(cls, value: Any) -> Any:
        if value == "" or value is None:
            return None
        return value


class ModelChainEntry(BaseModel):
    """One model in an ordered fallback chain for one correction role.

    The chain is ordered: the first enabled entry that answers is the one whose
    reply is used.  Everything a model needs in order to be *reachable by this
    deployment* lives here rather than in the correction engine, so adding a
    model is a configuration change, not an engine change:

    * ``max_attempts`` — the attempt budget for this model, over the platform
      default.  A model that times out once should not consume the whole job's
      budget.
    * ``timeout_seconds`` — a per-model wall clock, because a slow reasoning
      model and a fast lite model do not deserve the same timeout.
    * ``max_output_tokens`` — a per-model ceiling, capped again by the caller.
    * ``thinking_budget`` — request compatibility.  Some Gemini models refuse a
      zero thinking budget with an unnamed 400; recording the value here makes
      that a configuration fact instead of a request that is rediscovered.

    ``None`` means "inherit the platform default", never "zero".
    """

    model: str = Field(min_length=1, max_length=120)
    enabled: bool = True
    max_attempts: int | None = Field(default=None, ge=1, le=8)
    timeout_seconds: float | None = Field(default=None, ge=5, le=900)
    max_output_tokens: int | None = Field(default=None, ge=256, le=65536)
    thinking_budget: int | None = Field(default=None, ge=0, le=65536)
    #: The documented thinking depth for a model that takes a *level* rather than
    #: a budget.  Gemini 4 Hydrogen is one: it rejects ``thinkingBudget`` and
    #: ``MINIMAL`` with an HTTP 400 naming no field, and accepts only
    #: ``low``/``medium``/``high``/``xhigh``.  ``None`` means the model takes the
    #: deployment's budget-shaped default instead.
    thinking_level: str | None = Field(
        default=None, pattern="^(low|medium|high|xhigh)$"
    )
    #: True for a model that answers 400 to ``thinkingConfig``.  Measured, not
    #: guessed: ``gemini-3.5-flash-lite`` does, and the request omits the block
    #: for it instead of spending a call to rediscover the same 400.
    thinking_config_unsupported: bool = False

    @field_validator("model")
    @classmethod
    def _model_shape(cls, value: str) -> str:
        candidate = value.strip()
        if not candidate or "/" in candidate or " " in candidate:
            raise ValueError("a chain entry must be a bare model id")
        return candidate


#: The correction roles a chain may be configured for.  These are the same role
#: names the prompt manifest and ``provider_model_selections`` already use, so a
#: chain and an operator's saved selection cannot disagree about vocabulary.
MODEL_CHAIN_ROLES = ("primary", "review", "lightweight")


def _default_model_chains() -> dict[str, list[ModelChainEntry]]:
    """The production chains.

    ``primary`` is the primary-examination chain, in the owner's declared order:
    the three primary models and nothing else.  A paper is assigned to one of
    them; the rest of the chain is walked only when a model cannot produce a
    usable response for a recoverable *provider* reason (a timeout, a 5xx, an
    empty or truncated reply, output that will not satisfy the correction
    schema).  The walk stops at the end of the primary group: it never continues
    into the secondary models.  A valid reply that the engine's evidence or
    mathematics then rejects never becomes a fallback either: that is a finding
    about the marking and it goes to review.

    ``ProviderSettings`` validates this list against
    :data:`app.core.marking_policy.PRIMARY_MARKING_MODELS` at boot: a reordered,
    extended or duplicated chain, or one naming a secondary model, is refused
    rather than silently used.

    ``review`` is the secondary-examination chain: the independent evidence
    checker and the blind transcription reader, used only by the optional double
    check, criterion adjudication and transcription.  It names the two secondary
    models and no primary model may be configured here.  A secondary model never
    marks a paper, so the ledger's independence check cannot see one that did.

    ``lightweight`` is the blind transcription reader: extraction and reading
    work, performed by ``gemini-3.1-flash-lite``.

    ``gemini-2.5-flash`` was retired by Google on 2026-10-20 and is no longer
    named by any default chain.  A deployment that still names it fails at the
    routing boundary with an actionable refusal rather than silently calling a
    retired model.
    """

    return {
        "primary": [
            # Primary tier, in priority order.  Hydrogen takes a thinking level,
            # not a budget: ``high`` is its documented default and the depth a
            # marking request needs.
            ModelChainEntry(model="gemini-4-hydrogen", thinking_level="high"),
            ModelChainEntry(model="gemini-3.8-flash", timeout_seconds=300.0),
            ModelChainEntry(model="gemini-3.6-flash", timeout_seconds=300.0),
        ],
        # The evidence checker first; the blind reader after it.  A review call
        # takes the first, a transcription call skips it and takes the second,
        # because each entry is filtered by the capability of the call.  This is
        # the secondary group's own chain; it is never a continuation of the
        # primary chain.
        "review": [
            ModelChainEntry(
                model="gemini-3.5-flash-lite",
                timeout_seconds=180.0,
                # Measured: this model answers 400 to ``thinkingConfig``, so the
                # block is omitted for it instead of rediscovering the 400.
                thinking_config_unsupported=True,
            ),
            ModelChainEntry(model="gemini-3.1-flash-lite", timeout_seconds=180.0),
        ],
        "lightweight": [
            ModelChainEntry(model="gemini-3.1-flash-lite", timeout_seconds=120.0),
        ],
    }


def resolve_prompt_root(package_file: Path, working_dir: Path) -> Path:
    """The prompt assets of the build this process is running from.

    ``prompts/`` ships beside the release root, not inside the installed
    distribution, so the package-relative path is only correct when ``app`` is
    imported from the source tree.  uvicorn puts the working directory on
    ``sys.path`` and the API does; the worker is started from a console script,
    so it imports the installed copy and the package-relative path lands in
    ``site-packages``, where no manifest exists.  Both units run with the
    working directory set to the release root, so that is the fallback, and a
    directory only counts when the manifest is actually inside it.
    """

    package_root = Path(package_file).resolve().parents[2] / "prompts"
    if (package_root / "manifest.json").is_file():
        return package_root
    working_root = Path(working_dir).resolve() / "prompts"
    if (working_root / "manifest.json").is_file():
        return working_root
    return package_root


class ProviderSettings(BaseModel):
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    #: The one production marking model.  Configuration validation refuses any
    #: other value, so this is not a preference an environment can override.
    model_primary: str = PRODUCTION_MARKING_MODEL
    #: Every model eligible to be assigned a paper, highest priority first.  A
    #: paper is assigned exactly one of them; see ``app.services.model_scheduler``.
    primary_marking_models: list[str] = Field(
        default_factory=lambda: list(PRIMARY_MARKING_MODELS)
    )
    #: Whether the scheduler chooses among the eligible primaries.  On by
    #: default: the three primaries are registered, each has a declared Aetrix
    #: budget, and a paper is assigned to exactly one of them by the load-aware
    #: policy in ``app.services.model_scheduler`` (fewest papers in flight, then
    #: most remaining budget, then recent reliability, then declared priority).
    #: A model that is unavailable, unverified, exhausted, cooling down or
    #: recently all-failing is excluded from assignment rather than used as a
    #: surprise.  Setting this false is the rollback path and pins every paper to
    #: ``model_primary``.
    scheduler_enabled: bool = True
    #: The blind-transcription checker: reads the page without the criteria or
    #: the primary model's marks.  ``None`` disables that check.
    transcription_checker_model: str | None = "gemini-3.1-flash-lite"
    #: The evidence checker: independently inspects criteria and evidence.
    evidence_checker_model: str | None = "gemini-3.5-flash-lite"
    #: Fraction of questions that must be verified even when no risk rule fires.
    verification_sample_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    #: A question whose award exceeds this fraction of its maximum is treated as
    #: a high-mark risk candidate for verification.
    verification_high_mark_fraction: float = Field(default=0.8, gt=0.0, le=1.0)
    #: The most checking requests one paper may spend, across both checkers.
    verification_request_budget: int = Field(default=12, ge=0, le=200)
    #: The review role is the second examiner and the blind reader.  It is not a
    #: marking model; the double check records disagreement instead of replacing
    #: an award.
    model_review: str = "gemini-3.5-flash-lite"
    model_lightweight: str = "gemini-3.1-flash-lite"
    #: The model each specialist role *would* use, and whether that role may run.
    #: Neither role is implemented or active in this build: no code path reads
    #: these values to make a call, so they cannot activate a pipeline.  They
    #: exist so a validated model can be named per role without editing engine
    #: code, under the per-role permissions in ``app.core.model_permissions``.
    #: A reserved model may be named here; enabling its role is refused until
    #: its permission is ENABLED.
    transcription_model: str | None = None
    transcription_role_enabled: bool = False
    independent_review_model: str | None = None
    independent_review_role_enabled: bool = False
    #: Ordered fallback chains, per correction role.  A role's chain is the
    #: models an operator's saved selection is prepended to; the chain itself is
    #: what the provider service walks when a model fails.
    model_chains: dict[str, list[ModelChainEntry]] = Field(
        default_factory=_default_model_chains
    )
    #: How long a project's models.list result is reused before it is fetched
    #: again. Discovery is cached per project and key fingerprint.
    model_catalogue_ttl_seconds: int = Field(default=3600, ge=60, le=86400)
    #: Explicit credential selection for this deployment.  When set, every
    #: provider call is leased from exactly that credential pool, and no other
    #: key is substituted — not for a failure, and never to get around a quota.
    #: Set it in ``AETRIX_PROVIDER__PINNED_CREDENTIAL_ID`` to run a pilot on one
    #: authorised key while the rest of the fleet stays registered.  ``None``
    #: lets the lease choose among enabled pools, one request at a time.
    pinned_credential_id: UUID | None = None
    request_timeout_seconds: int = Field(default=300, ge=10, le=900)
    max_attempts: int = Field(default=4, ge=1, le=8)
    thinking_budget: int = Field(default=0, ge=0)
    retry_backoff_seconds: float = Field(default=1.0, ge=0.0, le=30.0)
    #: Transient retries allowed across one logical operation -- not per model.
    #: One, and it cannot be raised past one: a second retry of an overloaded
    #: model is the same request against the same project allowance, and every
    #: model behind it would go untried while the retry is spent.
    transient_retries: int = Field(default=1, ge=0, le=1)
    #: Ceiling for one backoff wait, including an honoured ``Retry-After``.
    retry_max_backoff_seconds: float = Field(default=8.0, ge=0.0, le=60.0)
    #: Fractional jitter on a computed backoff, so a fleet does not retry in step.
    retry_jitter: float = Field(default=0.5, ge=0.0, le=1.0)
    #: The hard ceiling on real HTTP requests one logical operation may send,
    #: across every model in its chain.  Attempt budgets multiply inside a chain;
    #: this is the number that does not.  Six is the declared ceiling: one
    #: request for each of the three primary models, one transient retry, and
    #: headroom for a future primary.  A lower value cannot silently truncate a
    #: chain -- ``_marking_route_capacity`` warns at boot and the fleet overview
    #: reports the deployment as degraded.
    max_requests_per_operation: int = Field(default=6, ge=1, le=8)
    #: Consecutive transient failures for one (provider, model) that open the
    #: breaker.  A 5xx is a property of the model, not of one key.
    circuit_breaker_threshold: int = Field(default=3, ge=1, le=20)
    #: How long the breaker stays open.  While it is open no credential is leased
    #: and no request is sent, so an outage costs no quota.
    circuit_breaker_seconds: float = Field(default=300.0, ge=0.0, le=3600.0)
    prompt_root: Path = Field(
        default_factory=lambda: resolve_prompt_root(Path(__file__), Path.cwd())
    )
    #: Per-million-token list prices.  ``None`` means the price is unknown and
    #: the ledger records no cost rather than inventing one.
    model_rates: dict[str, dict[str, float]] = Field(
        default_factory=lambda: {
            # Google's Gemini API pricing page, standard tier, read 2026-11-29:
            # $1.50 input and $7.50 output (thinking tokens bill as output) per
            # million tokens, flat across Hydrogen's 1M context, with implicit
            # cached input at $0.075.  Aetrix sends standard-tier requests only.
            "gemini-4-hydrogen": {"input": 1.50, "output": 7.50, "cached": 0.075},
            "gemini-3.6-flash": {"input": 0.75, "output": 3.75, "cached": 0.075},
            "gemini-3.8-flash": {"input": 0.75, "output": 3.75, "cached": 0.075},
            "gemini-3.5-flash-lite": {"input": 0.30, "output": 2.50, "cached": 0.03},
            "gemini-3.1-flash-lite": {"input": 0.25, "output": 1.50, "cached": 0.025},
            "gemini-3.1-pro-preview": {"input": 2.00, "output": 12.00, "cached": 0.20},
        }
    )

    @model_validator(mode="after")
    def _production_marking_policy(self) -> ProviderSettings:
        """Refuse a marking configuration that is not the declared route.

        Four facts are checked at boot rather than discovered during a paid run:

        * the assigned model is an assignable primary;
        * every enabled chain entry is a **primary** model — the secondary group
          is a separate examination role and may never be configured here;
        * the enabled entries follow the primary order, with no duplicate;
        * the assignment is present in the chain, so a job can always walk it;
        * no non-marking chain names a primary model, so a primary can never be
          selected as the secondary examiner.

        Ordering is enforced rather than assumed because the order *is* the
        architecture: 4 Hydrogen, 3.8 Flash, 3.6 Flash.  Fallback stays inside
        this group; when it is exhausted the operation fails and is recorded as
        unavailable rather than crossing into the secondary models.
        """

        problem = assignment_problem(self.model_primary)
        if problem is not None:
            raise ValueError(
                f"AETRIX_PROVIDER__MODEL_PRIMARY is not usable for marking. {problem}"
            )

        primary = self.model_chains.get("primary") or []
        enabled = [entry for entry in primary if entry.enabled]
        if not enabled:
            raise ValueError(
                "The primary (marking) model chain has no enabled entry. Configure "
                f"the primary models: {', '.join(PRIMARY_MARKING_MODELS)}."
            )

        route = [entry.model for entry in enabled]
        for model in route:
            if marking_group(model) != "PRIMARY":
                raise ValueError(
                    f"The primary (marking) model chain names {model!r}, which is a "
                    "secondary examiner model. The two groups are permanently "
                    "separate: a secondary model never performs primary "
                    "examination, initial marking or a primary fallback. Primary "
                    f"models: {', '.join(PRIMARY_MARKING_MODELS)}."
                )
            problem = marking_model_problem(model)
            if problem is not None:
                raise ValueError(
                    f"The primary (marking) model chain names {model!r}, "
                    f"which may not mark a production paper. {problem}"
                )
            if route.count(model) > 1:
                raise ValueError(
                    f"The primary (marking) model chain names {model!r} more than "
                    "once; a marking operation visits each model at most once."
                )

        positions = [PRIMARY_MARKING_MODELS.index(model) for model in route]
        if positions != sorted(positions):
            raise ValueError(
                "The primary (marking) model chain is out of order. The declared "
                f"order is {', '.join(PRIMARY_MARKING_MODELS)}; a fallback may "
                "only move forward through it."
            )

        if not any(model in PRIMARY_MARKING_MODELS for model in route):
            raise ValueError(
                "The primary (marking) model chain names no primary model. A paper "
                "is assigned to a primary; the secondary tier is only a fallback. "
                f"Assignable models: {', '.join(PRIMARY_MARKING_MODELS)}."
            )

        if self.model_primary not in route:
            raise ValueError(
                f"AETRIX_PROVIDER__MODEL_PRIMARY is {self.model_primary!r}, but the "
                "marking route does not include it, so a job assigned to it could "
                f"never fall back. Route: {', '.join(route)}."
            )

        # A non-marking chain is not judged by the marking rule: the two
        # independent checkers are Lite models by design, and refusing them here
        # would make the checker roles unconfigurable.  A chain also mixes
        # purposes on purpose -- the ``review`` chain holds both the evidence
        # checker and the blind-transcription reader, because the transcription
        # prompt is filed under that role.  Each entry is therefore filtered by
        # the permission for the capability of the *call*, at the routing
        # boundary, which refuses with an actionable message when nothing in the
        # chain is permitted.  Enforcing one role's capability on the whole chain
        # here would make that mix impossible to configure.
        for role, entries in self.model_chains.items():
            if role == "primary":
                continue
            if not any(entry.enabled for entry in entries):
                raise ValueError(
                    f"Model chain {role!r} has no enabled entry, so its role could "
                    "never run. Enable the model the role should use."
                )
            for entry in entries:
                if marking_group(entry.model) == "PRIMARY":
                    raise ValueError(
                        f"Model chain {role!r} names {entry.model!r}, a primary "
                        "examiner model. Primary models may never perform "
                        "secondary examination or checking work; the secondary "
                        f"group is {', '.join(SECONDARY_MARKING_MODELS)}."
                    )

        # The per-role environment fallbacks are read when no database selection
        # exists, so they are policy-checked too.  A disabled value here could
        # otherwise become the review role's first attempt through the back door.
        for field_name, check in (
            ("model_review", AICapability.INDEPENDENT_REVIEW),
            ("model_lightweight", AICapability.TRANSCRIPTION),
        ):
            value = getattr(self, field_name)
            if permission_for(value, check) is PermissionStatus.DISABLED:
                raise ValueError(
                    f"{field_name} is {value!r}, which is not permitted for "
                    f"{check.value}. {permission_problem(value, check)}"
                )
        return self

    @model_validator(mode="after")
    def _marking_route_capacity(self) -> ProviderSettings:
        """Say out loud when the request ceiling can only run part of the route.

        Each primary model gets one opportunity and the operation gets one
        further transient retry, so the declared ceiling covers the whole primary
        group.  A deployment configured lower than the number of enabled primary
        chain entries would stop mid-route with an eligible model never tried.
        That is a real reduction in capability, so it is logged at boot and
        reported to administrators as degraded -- it must not masquerade as a
        fully available primary chain.
        """

        capacity = len(
            [
                entry
                for entry in (self.model_chains.get("primary") or [])
                if entry.enabled
            ]
        )
        budget = self.max_requests_per_operation
        if capacity and budget < capacity:
            logging.getLogger(__name__).warning(
                "DEGRADED ROUTING: AETRIX_PROVIDER__MAX_REQUESTS_PER_OPERATION=%s "
                "is below the %s models enabled on the marking route, so a "
                "fallback can stop with an eligible model unreached. The "
                "declared ceiling is %s (one request per model plus one retry).",
                budget,
                capacity,
                capacity + 1,
            )
        return self

    @field_validator("transcription_model", "independent_review_model", mode="before")
    @classmethod
    def _blank_role_model_is_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _specialist_role_permissions(self) -> ProviderSettings:
        """Refuse a specialist role that names a model its permission forbids.

        A reserved model may be named — that is what the reservation records —
        but its role cannot be enabled, because a reserved permission never
        executes.  Only a validated change of the model's permission to ENABLED
        can switch the role on.  A disabled model cannot be named at all.
        """

        role_fields = (
            (
                "transcription_model",
                "transcription_role_enabled",
                AICapability.TRANSCRIPTION,
            ),
            (
                "independent_review_model",
                "independent_review_role_enabled",
                AICapability.INDEPENDENT_REVIEW,
            ),
        )
        for model_field, enabled_field, capability in role_fields:
            problem = role_configuration_problem(
                getattr(self, model_field),
                capability,
                enabled=getattr(self, enabled_field),
            )
            if problem is not None:
                raise ValueError(
                    f"AETRIX_PROVIDER__{model_field.upper()}: {problem}"
                )
        return self

    @field_validator("model_chains")
    @classmethod
    def _chain_roles(
        cls, value: dict[str, list[ModelChainEntry]]
    ) -> dict[str, list[ModelChainEntry]]:
        """Reject a chain that names a role nothing reads, or has no enabled entry."""

        unknown = sorted(set(value) - set(MODEL_CHAIN_ROLES))
        if unknown:
            raise ValueError(
                f"unknown model-chain role(s) {unknown}; expected {list(MODEL_CHAIN_ROLES)}"
            )
        for role, entries in value.items():
            if not entries:
                raise ValueError(f"model chain {role!r} is empty")
            if not any(entry.enabled for entry in entries):
                raise ValueError(
                    f"model chain {role!r} has no enabled entry, so it could never "
                    "make a call"
                )
            models = [entry.model for entry in entries]
            repeated = next(
                (model for model in models if models.count(model) > 1), None
            )
            if repeated is not None:
                raise ValueError(
                    f"model chain {role!r} repeats a model: {repeated!r} is named "
                    "more than once. A marking operation visits each model at most "
                    "once."
                )
            # A thinking level is a documented per-model fact, not a free string:
            # sending a level the model does not list is a 400 on every request.
            for entry in entries:
                if entry.thinking_level is None:
                    continue
                documented = get_model(entry.model)
                levels = documented.thinking_levels if documented else ()
                if entry.thinking_level not in levels:
                    raise ValueError(
                        f"model chain {role!r} asks for thinking level "
                        f"{entry.thinking_level!r} on {entry.model!r}, which does "
                        "not document it. Documented levels: "
                        f"{', '.join(levels) or 'none'}."
                    )
        return value


class ModelQuota(BaseModel):
    """The limits an operator attributes to one model on one project.

    ``source`` is what makes an estimate honest: ``"google"`` means the numbers
    were read from an authoritative Google surface and may be reported as
    CONFIRMED; anything else is an operator-entered policy and can only ever be
    ESTIMATED.  No default here is presented as a Google-confirmed limit.
    """

    requests_per_minute: int | None = Field(default=None, ge=1)
    tokens_per_minute: int | None = Field(default=None, ge=1)
    requests_per_day: int | None = Field(default=None, ge=1)
    source: str = Field(default="operator", pattern="^(operator|google)$")


#: The operator's Google AI Studio snapshot for this deployment.
#:
#: These are *project* limits: every key in one Google Cloud project shares
#: them, which is why they are attached to the project/model pair and never
#: multiplied by the number of credentials.  ``source="operator"`` keeps the
#: quota report honest: only a value read from a Google surface may be
#: reported as CONFIRMED.  Gemma is deliberately absent, because its 16K TPM
#: cannot carry a whole-paper request and it has not passed a compatibility
#: test, so it must not be given an allowance that invites a failed run.
def _default_model_limits() -> dict[str, ModelQuota]:
    def limit(requests_per_minute: int, requests_per_day: int) -> ModelQuota:
        return ModelQuota(
            requests_per_minute=requests_per_minute,
            tokens_per_minute=250_000,
            requests_per_day=requests_per_day,
            source="operator",
        )

    return {
        "gemini-3.1-flash-lite": limit(15, 500),
        "gemini-3.5-flash-lite": limit(15, 500),
        "gemini-2.5-flash": limit(5, 20),
        "gemini-3-flash-preview": limit(5, 20),
        "gemini-3.6-flash": limit(5, 20),
        # The other two verified primary marking models.  These are Aetrix's own
        # conservative ceilings, deliberately the same as the model this engine
        # has actually marked with: they bound spending until an operator
        # establishes the real project allowance, and they are never presented
        # as Google capacity.
        "gemini-4-hydrogen": limit(5, 20),
        "gemini-3.8-flash": limit(5, 20),
    }


class QuotaSettings(BaseModel):
    #: Platform defaults applied to a model with no explicit entry in
    #: ``model_limits``.  They are Aetrix policy, never a Google figure.
    requests_per_minute: int = Field(default=10, ge=1)
    requests_per_day: int = Field(default=200, ge=1)
    review_budget_share: float = Field(default=0.25, ge=0.0, le=1.0)
    cooldown_seconds: int = Field(default=60, ge=1, le=3600)
    reservation_ttl_seconds: int = Field(default=300, ge=30, le=1800)
    #: Tokens-per-minute policy, per project and model.  ``None`` means unknown:
    #: the estimate reports UNKNOWN rather than dividing by a made-up number.
    tokens_per_minute: int | None = Field(default=None, ge=1)
    model_limits: dict[str, ModelQuota] = Field(
        default_factory=_default_model_limits
    )
    #: Gemini's daily free-tier window resets at midnight Pacific time.
    daily_reset_timezone: str = "America/Los_Angeles"
    #: Usage above this share of a limit raises an "approaching quota" alert.
    alert_threshold: float = Field(default=0.8, ge=0.1, le=1.0)
    #: How often the background monitor samples project health.  It never
    #: validates the whole fleet inline with a correction request.
    monitoring_interval_seconds: int = Field(default=300, ge=30, le=3600)


class GoogleCloudSettings(BaseModel):
    """Read-only Google Cloud quota/usage synchronisation.

    Credentials are deliberately *not* Gemini API keys.  A service-account JSON
    file outside the repository is the supported production mechanism; inline
    JSON exists for secret managers and the metadata server for GCE/Cloud Run.
    The OAuth scope is broad because Cloud Quotas only accepts ``cloud-platform``;
    least privilege is enforced by the IAM roles granted to the account, not by
    the scope string.
    """

    enabled: bool = True
    service_account_file: Path | None = None
    #: Inline service-account JSON.  Prefer a mounted file; this exists so a
    #: secret manager can inject the document without writing it to disk.
    service_account_json: SecretStr | None = None
    use_metadata: bool = False
    service: str = "generativelanguage.googleapis.com"
    sync_interval_seconds: int = Field(default=900, ge=60, le=86400)
    stale_after_seconds: int = Field(default=3600, ge=60, le=604800)
    request_timeout_seconds: float = Field(default=20.0, ge=1.0, le=120.0)
    max_attempts: int = Field(default=3, ge=1, le=6)
    backoff_seconds: float = Field(default=1.0, ge=0.0, le=30.0)
    max_quota_infos: int = Field(default=2000, ge=1, le=10000)
    usage_window_minutes: int = Field(default=15, ge=1, le=1440)

    @field_validator("service_account_file", mode="before")
    @classmethod
    def _blank_file_is_unset(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("service_account_json", mode="before")
    @classmethod
    def _blank_json_is_unset(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("service")
    @classmethod
    def _service_shape(cls, value: str) -> str:
        candidate = value.strip()
        if not candidate.endswith(".googleapis.com") or "/" in candidate:
            raise ValueError("service must be a Google API service name")
        return candidate

    @property
    def configured(self) -> bool:
        return self.use_metadata or bool(
            self.service_account_file or self.service_account_json
        )


class MarkingSettings(BaseModel):
    review_mode: ReviewMode = ReviewMode.BALANCED
    #: Additional transient retries one *verification* operation may spend on top
    #: of its manifest-derived allowance.  Five is deliberately small: the
    #: manifest already pays for every planned check, so this only absorbs a
    #: handful of provider 5xx responses.  It is separate from the marking
    #: ceiling and is never counted against it.
    verification_retry_allowance: int = Field(default=5, ge=0, le=20)
    blueprint_approval_required: bool = True
    #: How one paper is marked.  ``WHOLE_PAPER`` is the product: one request for
    #: the complete script against the complete scheme, so the model reads the
    #: paper as a whole, and the per-question engine answers only the leaves that
    #: reply did not decide.  ``PER_QUESTION`` remains selectable for a controlled
    #: comparison, but it is not the default and must not be presented as
    #: evidence that whole-paper marking works.  ``PARALLEL`` sends the same
    #: per-question request as ``PER_QUESTION`` but corrects independent questions
    #: concurrently, bounded by ``parallel_max_concurrency``.
    marking_mode: Literal["PER_QUESTION", "WHOLE_PAPER", "PARALLEL"] = "WHOLE_PAPER"
    #: How many question requests one parallel pass may have in flight.  Every
    #: request still goes through the same credential pool, project cooldown and
    #: append-only usage ledger, so raising this cannot buy quota the provider
    #: does not have; it only shortens the wall clock while capacity remains.  The
    #: ceiling is deliberately small: a paper is a few dozen questions and the
    #: pool's per-minute allowance, not the CPU, is the real limit.
    parallel_max_concurrency: int = Field(default=3, ge=1, le=8)
    #: How many rendered pages one paper request may carry.  A script with more
    #: pages is marked per question, which can still send a question only the
    #: pages mapped to it; dropping pages from a paper request would turn a
    #: present answer into an apparent blank.
    whole_paper_max_pages: int = Field(default=12, ge=1, le=40)
    #: The output budget for the paper reply.  32,768 covers 39 leaves at the
    #: bounded supporting-text sizes with headroom; the model's own ceiling is
    #: 65,536 and is enforced here rather than assumed.
    whole_paper_max_output_tokens: int = Field(default=32768, ge=4096, le=65536)
    max_escalations_per_job: int = Field(default=6, ge=0, le=50)
    min_confidence: float = Field(default=0.6, ge=0.0, le=1.0)
    max_marks_per_question: int = Field(default=50, ge=1, le=200)
    #: Pin the marking prompt to one manifest version for a controlled experiment.
    #: ``None`` uses the newest version, which is the production default.  This
    #: exists so a validation run can compare prompt v1 and v2 on the same papers
    #: without editing a file between runs.
    marking_prompt_version: int | None = Field(default=None, ge=1)
    #: Independent second marking of low-confidence questions.  It never
    #: overwrites the first award: a disagreement goes to a teacher.
    double_check_enabled: bool = False
    double_check_min_confidence: float = Field(default=0.85, ge=0.0, le=1.0)
    double_check_max_questions: int = Field(default=8, ge=0, le=50)
    #: The deterministic examination stage: reconcile the approved paper with its
    #: approved scheme, solve each question from its own statement, audit the
    #: scheme's answer against that solution and apply the accuracy rules the
    #: scheme states.  It calls no provider, so it is on by default; an operator
    #: can turn it off to reproduce a run without the stage, and the run then
    #: records that it was skipped rather than looking as though it passed.
    independent_examination_enabled: bool = True
    #: A blind second reading of a question's answer, compared with the answer the
    #: marking pass extracted.  Off by default because it costs a request per
    #: selected question; a difference goes to a person and never rewrites anything.
    #: A blind second reading of selected answers.  On by default: a zero that
    #: rests on an unverified reading is not a confirmed zero, and the mission
    #: that added material transcription comparison exists because a confident
    #: zero stood without one.  An operator can still turn it off, and the mode
    #: budget bounds what it can spend.
    transcription_enabled: bool = True
    transcription_max_questions: int = Field(default=4, ge=0, le=20)
    #: How many page images one transcription request may carry.  A question that
    #: needs more pages than this is reported as unavailable rather than sent a
    #: silently thinned script: a missing page reads as a missing answer.  The
    #: upper bound is the request builder's own ceiling, not a separate promise:
    #: a larger value could only be honoured by dropping pages.
    transcription_max_pages: int = Field(
        default=3, ge=1, le=TRANSCRIPTION_REQUEST_MAX_PAGES
    )
    #: The image budget of one transcription request, in bytes before base64
    #: encoding.  The provider's inline request ceiling is around 20 MB encoded,
    #: so the raw ceiling is deliberately well below it.
    transcription_max_image_bytes: int = Field(default=8_388_608, ge=1_048_576)
    #: How many questions one blind reading request may carry, when they were all
    #: answered on the same pages.  ``1`` is the per-question request this engine
    #: has always made; a larger value shares one request between questions that
    #: read the same page set, which removes the repeated page image and the
    #: repeated instructions without changing what any question is asked.  A
    #: question the shared reply does not cover is bought its own request, so
    #: batching can never make one question's outcome depend on another's.
    transcription_batch_max_questions: int = Field(default=1, ge=1, le=8)
    #: Whether a mark that no evidence check has examined sends its question to a
    #: person.  On by default, and the reason is a real paper: a full-marks award
    #: for an answer that was never written was presented as a finished result
    #: because the evidence check had simply not been bought for that question.
    #: The comparison is bought for a few questions per paper, so this makes an
    #: unverified award a review item rather than a decided mark — raise
    #: ``transcription_max_questions`` to verify more of a paper automatically.
    #: An operator who turns this off is choosing to present unverified awards;
    #: the paper's verification state still records that they were unverified.
    require_evidence_for_award: bool = True
    #: How many awarded questions one paper may have their quotations checked
    #: against the script for.  The check is not a sample: it is the reading that
    #: grounds an award, one request per awarded question, and it is what makes
    #: ``require_evidence_for_award`` achievable on a paper larger than a handful
    #: of questions.  It is separate from ``transcription_max_questions`` on
    #: purpose: that one bounds the extra *risk* readings a review mode buys,
    #: while this one bounds the readings the award promise itself requires.  An
    #: award beyond the budget stays unverified and reaches a person; it is never
    #: presented as checked.
    evidence_check_max_questions: int = Field(default=60, ge=0, le=200)
    #: Whether an award's criterion is verified against the **original page** by
    #: a separate, rubric-aware stage.  Off by default: it costs one request per
    #: awarded question and its accuracy on this deployment's pages has not been
    #: measured, and an unvalidated verification stage must not silently become
    #: the thing that decides what is accepted.  When it is on, the gate is hard:
    #: ``PASS`` may stand, ``FAIL`` and ``UNVERIFIABLE`` send the question to a
    #: person, and ``NOT_RUN`` or a missing record is never treated as a pass.
    criterion_adjudication_enabled: bool = False
    #: How many awarded questions one paper may have their criteria adjudicated
    #: for.  It bounds real requests, not a sample: one request carries all of a
    #: question's awarded mark points, each judged separately.  An award beyond
    #: the budget gets an explicit ``NOT_RUN`` record and reaches a person; it is
    #: never skipped silently and never assumed satisfied.
    criterion_adjudication_max_questions: int = Field(default=12, ge=0, le=60)
    #: Whether a cited evidence region is sent as an extra zoom beside the whole
    #: page.  The whole page is always sent, so a wrong region cannot hide the
    #: writing under test; the zoom only helps a small scan.
    criterion_adjudication_region_zoom: bool = True


class WorkerSettings(BaseModel):
    concurrency: int = Field(default=2, ge=1, le=32)
    poll_interval_seconds: float = Field(default=1.0, ge=0.1, le=60.0)
    lease_seconds: int = Field(default=60, ge=10, le=3600)
    heartbeat_seconds: int = Field(default=20, ge=5, le=1800)
    max_attempts: int = Field(default=3, ge=1, le=10)

    #: How long the marking loop may go without publishing a poll before it is
    #: no longer trusted.  The loop polls once a second when idle and holds a
    #: live lease while marking, so this window only has to tolerate a slow
    #: database — a heartbeat thread is never enough on its own.
    loop_grace_seconds: int = Field(default=180, ge=30, le=3600)
    #: How often the queue is swept for expired leases and backlog.
    watchdog_interval_seconds: float = Field(default=30.0, ge=5.0, le=600.0)
    #: How long an unclaimed job may wait before the queue is called stalled.
    #: A whole-paper correction legitimately runs for many minutes, so this is
    #: measured on *unclaimed* work only.
    queue_stale_seconds: int = Field(default=900, ge=120, le=86_400)
    #: Age at which a job that is still renewing its lease is reported as long
    #: running (visible, not treated as stuck).
    stuck_job_seconds: int = Field(default=3600, ge=300, le=86_400)
    #: Restarts allowed for a marking thread inside ``restart_window_seconds``
    #: before the process exits and systemd restarts it cleanly.
    max_loop_restarts: int = Field(default=5, ge=1, le=50)
    restart_window_seconds: int = Field(default=300, ge=30, le=3600)

    @model_validator(mode="after")
    def _heartbeat_fits_inside_lease(self) -> WorkerSettings:
        if self.heartbeat_seconds >= self.lease_seconds:
            raise ValueError("heartbeat_seconds must be smaller than lease_seconds")
        return self


class StorageSettings(BaseModel):
    backend: str = "local"
    root: Path = Path("./data/documents")
    bucket: str = ""


class IngestionSettings(BaseModel):
    render_dpi: int = Field(default=144, ge=72, le=300)
    max_pages: int = Field(default=80, ge=1, le=500)
    max_image_pixels: int = Field(default=40_000_000, ge=1_000_000)
    min_page_width_px: int = Field(default=800, ge=200)
    unreadable_width_px: int = Field(default=300, ge=50)
    blank_ink_ratio: float = Field(default=0.001, ge=0.0, le=1.0)
    low_ink_ratio: float = Field(default=0.012, ge=0.0, le=1.0)
    low_contrast_std: float = Field(default=18.0, ge=0.0)
    low_edge_energy: float = Field(default=1.5, ge=0.0)
    duplicate_hash_distance: int = Field(default=2, ge=0, le=64)


class FeatureFlags(BaseModel):
    live_provider: bool = False
    #: Selective review is not implemented; the flag must not imply otherwise.
    selective_review: bool = False
    cohort_intelligence: bool = False
    automatic_second_pass: bool = False


class ExtractionSettings(BaseModel):
    """How a long mark scheme is planned and read.

    ``max_parallel_batches`` bounds one extraction; ``max_parallel_extractions``
    bounds the whole process, so two teachers submitting at once cannot multiply
    the first one's concurrency.  Neither is a provider allowance: the per-key
    reservation remains the only accounting that spans processes.
    """

    #: Batches of one extraction that may be in flight together.  Two is the
    #: conservative default: it halves a long scheme's wall clock without
    #: assuming spare provider capacity for an entire fleet.
    max_parallel_batches: int = Field(default=2, ge=1, le=8)
    #: Batch requests this process may make at once, across every extraction.
    max_parallel_extractions: int = Field(default=4, ge=1, le=16)
    #: Attempts one batch gets.  Only a provider failure is retried; a malformed
    #: reply is deterministic and fails immediately.
    batch_max_attempts: int = Field(default=2, ge=1, le=4)
    #: The per-request image budget.  Below the provider's inline limit, because
    #: the prompt, the schema and the reply share the same request.
    image_budget_bytes: int = Field(
        default=18 * 1024 * 1024, ge=1_000_000, le=20 * 1024 * 1024
    )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AETRIX_",
        env_file=ENV_FILES,
        env_nested_delimiter="__",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    env: Environment = Environment.DEVELOPMENT
    debug: bool = False
    api_prefix: str = "/api/v1"
    cors_origins: str = ""
    database: DatabaseSettings
    auth: AuthSettings = Field(default_factory=AuthSettings)
    platform_admin: PlatformAdminSettings = Field(default_factory=PlatformAdminSettings)
    classroom: ClassroomSettings = Field(default_factory=ClassroomSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    provider: ProviderSettings = Field(default_factory=ProviderSettings)
    quota: QuotaSettings = Field(default_factory=QuotaSettings)
    google_cloud: GoogleCloudSettings = Field(default_factory=GoogleCloudSettings)
    marking: MarkingSettings = Field(default_factory=MarkingSettings)
    worker: WorkerSettings = Field(default_factory=WorkerSettings)
    storage: StorageSettings = Field(default_factory=StorageSettings)
    ingestion: IngestionSettings = Field(default_factory=IngestionSettings)
    extraction: ExtractionSettings = Field(default_factory=ExtractionSettings)
    features: FeatureFlags = Field(default_factory=FeatureFlags)

    @field_validator("api_prefix")
    @classmethod
    def _prefix_shape(cls, value: str) -> str:
        if not value.startswith("/") or value.endswith("/"):
            raise ValueError("api_prefix must start with '/' and not end with '/'")
        return value

    @model_validator(mode="after")
    def _refuse_obsolete_engine_selection(self) -> Settings:
        """Fail at boot when a deployment still selects a correction engine.

        ``aetrix_v5_5`` is the only engine and there is no fallback.  The old
        variable is no longer a field, so accepting another value would mark
        papers with an engine the operator did not choose.
        """

        configured = _obsolete_engine_setting()
        if configured is None or configured.strip() == CORRECTION_ENGINE_NAME:
            return self
        raise ValueError(
            f"{OBSOLETE_CORRECTION_ENGINE_ENV}={configured!r} is not supported. "
            f"{CORRECTION_ENGINE_NAME!r} is the only correction engine in this "
            "build, and this build never falls back to another. Remove the "
            f"variable or set it to {CORRECTION_ENGINE_NAME!r}."
        )

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @model_validator(mode="after")
    def _validate_environment(self) -> Settings:
        if not self.database.dsn().startswith("postgresql"):
            raise ValueError(
                "AETRIX_DATABASE__URL must be a PostgreSQL URL; SQLite is not supported"
            )

        if self.env is Environment.PRODUCTION:
            if self.debug:
                raise ValueError("debug must be false in production")
            if self.auth.dev_mode:
                raise ValueError("development authentication must be disabled in production")
            if not (self.auth.jwks_url or self.auth.jwt_secret):
                raise ValueError("production requires AETRIX_AUTH__JWKS_URL or JWT_SECRET")
            if not self.security.encryption_key:
                raise ValueError(
                    "production requires AETRIX_SECURITY__ENCRYPTION_KEY to encrypt credentials"
                )
            if self.security.encryption_key.get_secret_value() == DEV_ENCRYPTION_KEY:
                raise ValueError("the development encryption key is refused in production")
            if "*" in self.cors_origin_list:
                raise ValueError("wildcard CORS is refused in production")
        elif self.auth.dev_mode:
            if not self.auth.dev_tenant_id or not self.auth.dev_user_id:
                raise ValueError(
                    "development authentication requires AETRIX_AUTH__DEV_TENANT_ID "
                    "and AETRIX_AUTH__DEV_USER_ID"
                )
        elif not (self.auth.jwks_url or self.auth.jwt_secret):
            raise ValueError("authentication requires AETRIX_AUTH__JWKS_URL or JWT_SECRET")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    """Test helper: force the next ``get_settings`` call to re-read the environment."""
    get_settings.cache_clear()


def generate_encryption_key() -> str:
    """Generate a Fernet key without importing the application at module import time."""
    from cryptography.fernet import Fernet

    return Fernet.generate_key().decode("ascii")


def generate_dev_jwt_secret() -> str:
    return secrets.token_urlsafe(32)
