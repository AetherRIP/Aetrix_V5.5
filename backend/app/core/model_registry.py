"""The verified Gemini model registry.

Every model Aetrix may send a request to is recorded here with the evidence that
it exists and can do the job: the exact API model code, the capabilities the
pipeline depends on (PDF/image input, structured output, thinking), its token
limits, its lifecycle status and where that was verified.

Three rules follow, and they are the reason this module exists:

* A model id is never guessed.  ``is_registered`` is authoritative, and an id
  that is not here is refused everywhere rather than passed to the provider.
* A capability is never assumed.  A model that cannot accept a PDF cannot mark a
  scanned paper, whatever its marketing page says.
* A model's lifecycle is recorded.  A model with an announced shutdown date is
  still selectable today but is reported as retiring, so a replacement can be
  configured without editing the correction engine.

The registry is the model dimension only.  Which *credential* pays for a request
is a separate decision owned by the credential pools in
``app.services.provider_calls``; a model is not a key, and a key is not a
project.

Verification source and date are recorded per model.  They were read from
Google's own pages on the date given; they are evidence, not a guarantee.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

#: A model's role in the correction architecture.
ROLE_PRIMARY = "primary"
ROLE_TRANSCRIPTION_CHECKER = "transcription_checker"
ROLE_EVIDENCE_CHECKER = "evidence_checker"


class ModelRegistryError(ValueError):
    """A model id or capability that the verified registry does not allow."""


@dataclass(frozen=True, slots=True)
class RegisteredModel:
    """One verified model, with the capabilities the engine relies on."""

    model_id: str
    display_name: str
    role: str
    priority: int
    #: ``stable`` or ``preview``.  A preview model may never mark a real paper.
    stability: str
    context_limit: int
    max_output: int
    pdf_input: bool
    image_input: bool
    structured_outputs: bool
    thinking: bool
    #: Whether Google's free tier serves this model at all.
    free_tier: bool
    #: Whether free-tier content may be used to improve Google's products.  This
    #: is a student-data fact, not a cost fact: an unapproved tier may not
    #: receive an identifiable submission.
    free_tier_used_for_product_improvement: bool
    #: ``YYYY-MM-DD`` or ``None`` when Google has announced no shutdown date.
    retirement_date: date | None
    source_url: str
    verified_on: date
    notes: str = ""
    #: Thinking levels the API accepts, as documented.  Empty when thinking is
    #: unsupported, so a caller never sends an unsupported level.
    thinking_levels: tuple[str, ...] = field(default_factory=tuple)
    #: ``PRIMARY``, ``SECONDARY`` or empty for a model that is not in the marking
    #: architecture at all.  The group is a property of the *marking* route, which
    #: is why it is recorded separately from ``role``: the two Lite models are
    #: evidence/transcription checkers *and* the second tier of the marking route.
    marking_group: str = ""
    #: Priority within the model's own group, ascending.  ``None`` for a model
    #: outside the marking architecture.
    marking_priority: int | None = None

    @property
    def retiring(self) -> bool:
        return self.retirement_date is not None

    @property
    def can_mark(self) -> bool:
        """Whether this model may mark a scanned paper.

        Marking needs a stable model that accepts page images and PDFs and can
        return the structured result the pipeline parses.  A preview model or one
        without structured output is never a marking model.

        Membership of the marking architecture is the ``marking_group``, not the
        specialist ``role``.  A SECONDARY model may mark only as the last resort
        of a recoverable provider failure, never as a paper's assignment; the
        assignment rule lives in :mod:`app.core.marking_policy`, which is the only
        place that can narrow this property.
        """

        return (
            self.marking_group in ("PRIMARY", "SECONDARY")
            and self.stability == "stable"
            and self.pdf_input
            and self.image_input
            and self.structured_outputs
        )

    def as_report(self) -> dict[str, object]:
        return {
            "model_id": self.model_id,
            "display_name": self.display_name,
            "role": self.role,
            "priority": self.priority,
            "stability": self.stability,
            "context_limit": self.context_limit,
            "max_output": self.max_output,
            "pdf_input": self.pdf_input,
            "image_input": self.image_input,
            "structured_outputs": self.structured_outputs,
            "thinking": self.thinking,
            "thinking_levels": list(self.thinking_levels),
            "free_tier": self.free_tier,
            "free_tier_used_for_product_improvement": (
                self.free_tier_used_for_product_improvement
            ),
            "marking_group": self.marking_group or None,
            "marking_priority": self.marking_priority,
            "can_mark": self.can_mark,
            "retirement_date": (
                self.retirement_date.isoformat() if self.retirement_date else None
            ),
            "source_url": self.source_url,
            "verified_on": self.verified_on.isoformat(),
            "notes": self.notes,
        }


_VERIFIED_ON = date(2026, 11, 25)
_MODELS_URL = "https://ai.google.dev/gemini-api/docs/models"
_DEPRECATIONS_URL = "https://ai.google.dev/gemini-api/docs/deprecations"

#: The three primary marking models, in declared priority order.  All three can
#: correct a complete paper; a paper is still marked by exactly one of them.
PRIMARY_MODELS: tuple[RegisteredModel, ...] = (
    RegisteredModel(
        model_id="gemini-4-hydrogen",
        display_name="Gemini 4 Hydrogen",
        role=ROLE_PRIMARY,
        priority=1,
        marking_group="PRIMARY",
        marking_priority=1,
        stability="stable",
        context_limit=1_048_576,
        max_output=65_536,
        pdf_input=True,
        image_input=True,
        structured_outputs=True,
        thinking=True,
        thinking_levels=("low", "medium", "high", "xhigh"),
        free_tier=True,
        free_tier_used_for_product_improvement=True,
        retirement_date=None,
        source_url="https://ai.google.dev/gemini-api/docs/models/gemini-4-hydrogen",
        verified_on=_VERIFIED_ON,
        notes=(
            "Stable, released November 2026, no shutdown date announced. Unified "
            "1M context; max output 65,536 default. Takes a thinking *level* "
            "(LOW/MEDIUM/HIGH default/XHIGH): setting thinking_budget, or "
            "thinking_level='MINIMAL', returns HTTP 400, and custom temperature, "
            "top_p and top_k are ignored. Free tier is served but is identified "
            "as used to improve Google's products."
        ),
    ),
    RegisteredModel(
        model_id="gemini-3.8-flash",
        display_name="Gemini 3.8 Flash",
        role=ROLE_PRIMARY,
        priority=2,
        marking_group="PRIMARY",
        marking_priority=2,
        stability="stable",
        context_limit=1_048_576,
        max_output=65_536,
        pdf_input=True,
        image_input=True,
        structured_outputs=True,
        thinking=True,
        thinking_levels=("low", "medium", "high"),
        free_tier=True,
        free_tier_used_for_product_improvement=True,
        retirement_date=date(2027, 9, 2),
        source_url="https://ai.google.dev/gemini-api/docs/models/gemini-3.8-flash",
        verified_on=_VERIFIED_ON,
        notes=(
            "Stable, released 2026-09-02. Thinking rejects the 'minimal' level. "
            "Retirement 2027-09-02 or later."
        ),
    ),
    RegisteredModel(
        model_id="gemini-3.6-flash",
        display_name="Gemini 3.6 Flash",
        role=ROLE_PRIMARY,
        priority=3,
        marking_group="PRIMARY",
        marking_priority=3,
        stability="stable",
        context_limit=1_048_576,
        max_output=65_536,
        pdf_input=True,
        image_input=True,
        structured_outputs=True,
        thinking=True,
        thinking_levels=("low", "medium", "high"),
        free_tier=True,
        free_tier_used_for_product_improvement=True,
        retirement_date=None,
        source_url="https://ai.google.dev/gemini-api/docs/models/gemini-3.6-flash",
        verified_on=_VERIFIED_ON,
        notes=(
            "Previous-generation Flash, still available for production use. The "
            "model this engine has actually marked papers with."
        ),
    ),
)

#: The two independent checking models.
CHECKER_MODELS: tuple[RegisteredModel, ...] = (
    RegisteredModel(
        model_id="gemini-3.1-flash-lite",
        display_name="Gemini 3.1 Flash-Lite",
        role=ROLE_TRANSCRIPTION_CHECKER,
        priority=1,
        marking_group="SECONDARY",
        marking_priority=2,
        stability="stable",
        context_limit=1_048_576,
        max_output=65_536,
        pdf_input=True,
        image_input=True,
        structured_outputs=True,
        thinking=True,
        thinking_levels=("low", "medium", "high"),
        free_tier=True,
        free_tier_used_for_product_improvement=True,
        retirement_date=date(2027, 5, 7),
        source_url=_DEPRECATIONS_URL,
        verified_on=_VERIFIED_ON,
        notes=(
            "Blind transcription checker. Stable, released 2026-05-07, with an "
            "announced shutdown on 2027-05-07; the documented replacement is "
            "gemini-3.5-flash-lite. Selected for transcription because a blind "
            "reading needs no marking judgement."
        ),
    ),
    RegisteredModel(
        model_id="gemini-3.5-flash-lite",
        display_name="Gemini 3.5 Flash-Lite",
        role=ROLE_EVIDENCE_CHECKER,
        priority=1,
        marking_group="SECONDARY",
        marking_priority=1,
        stability="stable",
        context_limit=1_048_576,
        max_output=65_536,
        pdf_input=True,
        image_input=True,
        structured_outputs=True,
        thinking=True,
        thinking_levels=("low", "medium", "high"),
        free_tier=True,
        free_tier_used_for_product_improvement=True,
        retirement_date=date(2027, 7, 21),
        source_url="https://ai.google.dev/gemini-api/docs/models",
        verified_on=_VERIFIED_ON,
        notes=(
            "Evidence and criterion checker. Stable, released 2026-07-21; "
            "retirement 2027-07-21 or later."
        ),
    ),
)

REGISTRY: dict[str, RegisteredModel] = {
    model.model_id: model for model in (*PRIMARY_MODELS, *CHECKER_MODELS)
}

#: The primary marking models in declared priority order (highest first).
#: These are the models a paper may be *assigned* to.
PRIMARY_ORDER: tuple[str, ...] = tuple(model.model_id for model in PRIMARY_MODELS)

#: The secondary marking models in declared priority order.  They are a
#: separate group, not a lower tier of the primary route: a secondary model
#: performs independent review, checking and disagreement resolution, and may
#: never perform primary examination, initial marking or a primary fallback.
SECONDARY_ORDER: tuple[str, ...] = tuple(
    model.model_id
    for model in sorted(
        (item for item in CHECKER_MODELS if item.marking_group == "SECONDARY"),
        key=lambda item: (item.marking_priority or 0, item.model_id),
    )
)

#: Every model in the marking architecture, grouped, primary first.  This is a
#: *menu* of both groups, not one walkable route: a fallback may never cross
#: from one group into the other.
MARKING_ROUTE_ORDER: tuple[str, ...] = (*PRIMARY_ORDER, *SECONDARY_ORDER)

#: The two permanently separate groups.
MARKING_GROUPS: tuple[str, ...] = ("PRIMARY", "SECONDARY")

#: The ordered models of each group.  This is the only structure a fallback may
#: walk: primary exhaustion ends primary examination, and secondary exhaustion
#: ends secondary examination.
GROUP_ORDER: dict[str, tuple[str, ...]] = {
    "PRIMARY": PRIMARY_ORDER,
    "SECONDARY": SECONDARY_ORDER,
}


def marking_group_of(model_id: str | None) -> str | None:
    """``PRIMARY``/``SECONDARY`` for a marking model, ``None`` otherwise."""

    model = get_model(model_id)
    return model.marking_group if model and model.can_mark else None


def marking_priority_of(model_id: str | None) -> int | None:
    """The model's position within its own marking group, or ``None``."""

    model = get_model(model_id)
    return model.marking_priority if model else None


def route_after(model_id: str | None) -> tuple[str, ...]:
    """Every model after ``model_id`` **inside its own group**, in order.

    This is the enforcement point for Rule C: primary fallback stays among the
    primaries, secondary fallback stays among the secondaries, and neither walk
    can reach the other group.  An id outside the registry returns the primary
    group, never the combined list: an unknown model must not widen a walk.

    The route is *not* truncated to a single entry.  A recoverable 503 on the
    assigned model still moves to the next model of the same group.
    """

    candidate = normalise(model_id)
    group = marking_group_of(candidate)
    if group is None:
        return PRIMARY_ORDER
    order = GROUP_ORDER[group]
    position = order.index(candidate)
    return order[position + 1 :]


def normalise(model_id: str | None) -> str:
    return str(model_id or "").strip()


def is_registered(model_id: str | None) -> bool:
    return normalise(model_id) in REGISTRY


def get_model(model_id: str | None) -> RegisteredModel | None:
    return REGISTRY.get(normalise(model_id))


def require_model(model_id: str | None) -> RegisteredModel:
    """The verified entry, or a refusal naming the id that was asked for."""

    candidate = normalise(model_id)
    model = REGISTRY.get(candidate)
    if model is None:
        raise ModelRegistryError(
            f"{candidate or 'no model'} is not in the verified model registry. "
            "Add it with its documented capabilities and verification source "
            "before it can be configured or called."
        )
    return model


def can_mark(model_id: str | None) -> bool:
    """Whether the verified registry allows this model to mark a paper."""

    model = get_model(model_id)
    return bool(model and model.can_mark)


def can_be_assigned(model_id: str | None) -> bool:
    """Whether a paper may be *assigned* to this model.

    Assignment is the primary group only, and the two groups are separate: a
    secondary model neither marks a paper nor stands behind a primary failure.
    """

    return marking_group_of(model_id) == "PRIMARY"


def marking_model_problem(model_id: str | None) -> str | None:
    """Why this model may not mark, in an operator's terms, or ``None``."""

    candidate = normalise(model_id)
    model = get_model(candidate)
    if model is None:
        return (
            f"{candidate or 'No model'} is not a verified marking model. "
            f"Verified marking models: {', '.join(MARKING_ROUTE_ORDER)}."
        )
    if model.marking_group not in ("PRIMARY", "SECONDARY"):
        return (
            f"{model.model_id} is not part of the marking architecture. The "
            f"marking route is {', '.join(MARKING_ROUTE_ORDER)}."
        )
    if model.stability != "stable":
        return (
            f"{model.model_id} is {model.stability}; only a stable model may mark "
            "a production paper."
        )
    missing = [
        name
        for name, ok in (
            ("PDF input", model.pdf_input),
            ("image input", model.image_input),
            ("structured output", model.structured_outputs),
        )
        if not ok
    ]
    if missing:
        return (
            f"{model.model_id} cannot mark a paper: it lacks {', '.join(missing)}, "
            "which a scanned script requires."
        )
    return None


def assignment_problem(model_id: str | None) -> str | None:
    """Why a paper may not be *assigned* to this model, or ``None``.

    Every primary is assignable.  A secondary is not: it is reached only as a
    fallback attempt, so recording it as the job's assignment would claim the
    paper was marked by a model nobody chose.
    """

    problem = marking_model_problem(model_id)
    if problem is not None:
        return problem
    if not can_be_assigned(model_id):
        return (
            f"{normalise(model_id)} is a secondary examiner model; primary "
            "examination is performed only by the primary group, and a secondary "
            "model is never an assignment or a primary fallback. Primary models: "
            f"{', '.join(PRIMARY_ORDER)}."
        )
    return None


def models_for_role(role: str) -> list[RegisteredModel]:
    """Every registered model holding ``role``, in priority order."""

    return sorted(
        (model for model in REGISTRY.values() if model.role == role),
        key=lambda model: (model.priority, model.model_id),
    )


def registry_report() -> dict[str, object]:
    """The registry as data, for an admin surface or an operations report."""

    return {
        "verified_on": _VERIFIED_ON.isoformat(),
        "primary_models": [model.as_report() for model in models_for_role(ROLE_PRIMARY)],
        "secondary_models": [
            get_model(model_id).as_report() for model_id in SECONDARY_ORDER
        ],
        "checker_models": [
            model.as_report()
            for model in (
                *models_for_role(ROLE_TRANSCRIPTION_CHECKER),
                *models_for_role(ROLE_EVIDENCE_CHECKER),
            )
        ],
        "marking_route": list(MARKING_ROUTE_ORDER),
        "retiring": sorted(
            model.model_id
            for model in REGISTRY.values()
            if model.retiring
        ),
        "sources": {
            "catalogue": _MODELS_URL,
            "deprecations": _DEPRECATIONS_URL,
        },
    }


__all__ = [
    "CHECKER_MODELS",
    "GROUP_ORDER",
    "MARKING_GROUPS",
    "MARKING_ROUTE_ORDER",
    "PRIMARY_MODELS",
    "PRIMARY_ORDER",
    "REGISTRY",
    "ROLE_EVIDENCE_CHECKER",
    "ROLE_PRIMARY",
    "ROLE_TRANSCRIPTION_CHECKER",
    "SECONDARY_ORDER",
    "ModelRegistryError",
    "RegisteredModel",
    "assignment_problem",
    "can_be_assigned",
    "can_mark",
    "get_model",
    "is_registered",
    "marking_group_of",
    "marking_model_problem",
    "marking_priority_of",
    "models_for_role",
    "normalise",
    "registry_report",
    "require_model",
    "route_after",
]
