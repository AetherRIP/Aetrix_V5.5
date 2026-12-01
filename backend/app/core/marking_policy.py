"""The production marking-model policy: five models, two tiers, one route.

The architecture this module encodes
------------------------------------
Marking has a bounded, ordered route of five verified models:

**Primary group** — the only models that perform primary examination::

    1. gemini-4-hydrogen    (Gemini 4 Hydrogen)
    2. gemini-3.8-flash     (Gemini 3.8 Flash)
    3. gemini-3.6-flash     (Gemini 3.6 Flash)

**Secondary group** — the only models that perform secondary examination::

    4. gemini-3.5-flash-lite  (Gemini 3.5 Flash Lite)
    5. gemini-3.1-flash-lite  (Gemini 3.1 Flash Lite)

The two groups are permanently separate.  A paper is assigned to one primary
before its first paid request, and that assignment is recorded on the job.  When
a primary cannot answer a recoverable provider failure, the walk continues among
the *primaries only*; if the group is exhausted, primary examination fails and
is recorded as unavailable.  It never moves into the secondary group, and a
secondary model never performs initial marking, primary retries or a primary
fallback.  Secondary examination is its own operation, with its own chain.

Two facts that must never be conflated
--------------------------------------
* **Assignment** is the model a job was created for.  It is one of the three
  primaries.  ``is_primary_marking_model`` / ``assignment_problem`` answer this.
* **Group** is the permanent role split.  ``model_role_problem`` answers whether
  a model may perform PRIMARY or SECONDARY examination, and
  ``route_after`` walks only inside the model's own group.

What a fallback is *not*
------------------------
It is not a way to get a different mark.  A fallback happens only when a model
could not produce a usable response — a timeout, a 5xx, an empty or truncated
reply, output that will not satisfy the correction schema.  A valid response that
the engine's own evidence, mathematics or adjudication then rejects is a finding
about the marking, and it goes to a person through the existing review rules.  No
code path may re-ask another model for a more favourable number, and this module
does not provide one.

Independence
------------
The two secondary models are also the evidence and blind-transcription checkers.
A model that marked a paper is not an independent reading of it, and Aetrix
already decides that from the ledger rather than from configuration:
``app.correction.transcription.classify_independence`` is given every model that
answered a marking request for the job.  A secondary model that marked a paper
therefore cannot also be presented as its independent checker.
"""

from __future__ import annotations

from .model_registry import (
    MARKING_ROUTE_ORDER,
    PRIMARY_ORDER,
    SECONDARY_ORDER,
    can_be_assigned,
    can_mark,
    get_model,
    is_registered,
    marking_group_of,
    route_after,
)
from .model_registry import (
    assignment_problem as registry_assignment_problem,
)
from .model_registry import (
    marking_model_problem as registry_marking_problem,
)

#: The primary examiner models, highest priority first.  A paper is assigned to
#: exactly one of them, and only these may perform primary examination.
PRIMARY_MARKING_MODELS: tuple[str, ...] = PRIMARY_ORDER

#: The secondary examiner models, highest priority first.  They perform
#: independent review and checking, and never primary marking.
SECONDARY_MARKING_MODELS: tuple[str, ...] = SECONDARY_ORDER

#: Every model in the marking architecture, both groups.  The groups are walked
#: separately; this list is a menu, not one fallback route.
MARKING_MODELS: tuple[str, ...] = MARKING_ROUTE_ORDER

#: The role names an examination operation declares.
ROLE_PRIMARY = "PRIMARY"
ROLE_SECONDARY = "SECONDARY"

#: The ordered models of each role.  This is the only structure a fallback walks.
MODELS_BY_ROLE: dict[str, tuple[str, ...]] = {
    ROLE_PRIMARY: PRIMARY_ORDER,
    ROLE_SECONDARY: SECONDARY_ORDER,
}

#: The model used when no scheduler choice has been recorded.  It is the highest
#: priority primary, so an unconfigured deployment starts the route where the
#: owner's architecture starts it rather than at the third primary.
PRODUCTION_MARKING_MODEL = "gemini-4-hydrogen"

if PRODUCTION_MARKING_MODEL not in PRIMARY_MARKING_MODELS:  # pragma: no cover
    raise AssertionError("the default marking model must be a primary model")

#: V5's own naming distinction, kept descriptive only.  A ``*-lite`` id is a
#: lightweight model, which now means "secondary tier", not "forbidden": the two
#: secondaries are exactly the Lite models of this route.
UNTRUSTED_MARKING_SUFFIX = "-lite"


def normalise_model_id(model: str | None) -> str:
    """The bare model id, without surrounding whitespace."""

    return str(model or "").strip()


def is_lightweight_model(model: str | None) -> bool:
    """Whether the id names a lightweight model (``*-lite``)."""

    return normalise_model_id(model).lower().endswith(UNTRUSTED_MARKING_SUFFIX)


def is_marking_model(model: str | None) -> bool:
    """Whether this model is anywhere on the marking route.

    True for all five: three primaries and two secondaries.
    """

    return can_mark(normalise_model_id(model))


def is_disabled_marking_model(model: str | None) -> bool:
    """Whether this id cannot mark at all.

    The name is kept for the call sites that filter a configured chain, but its
    meaning is now the registry's: a model that is not registered, not in a
    marking group, not stable, or unable to accept a scanned script is refused.
    A Lite model is **not** refused by its suffix any more — the two secondaries
    are Lite models on purpose.
    """

    return not is_marking_model(model)


def is_secondary_marking_model(model: str | None) -> bool:
    """Whether this model belongs to the secondary tier."""

    return normalise_model_id(model) in SECONDARY_MARKING_MODELS


def is_primary_marking_model(model: str | None) -> bool:
    """Whether a production paper may be **assigned** to this model.

    Requires a registered primary that is stable and can accept the scanned
    evidence and return structured output.  A secondary model marks only as a
    fallback attempt, so this is deliberately narrower than
    :func:`is_marking_model`.
    """

    return can_be_assigned(normalise_model_id(model))


def is_production_marking_model(model: str | None) -> bool:
    """Whether this is the default marking model.

    Kept for the callers that need the *default*, not the whole tier; use
    :func:`is_primary_marking_model` to ask whether a model may be assigned.
    """

    return normalise_model_id(model) == PRODUCTION_MARKING_MODEL


def marking_group(model: str | None) -> str | None:
    """``PRIMARY``/``SECONDARY`` for a marking model, ``None`` otherwise."""

    return marking_group_of(normalise_model_id(model))


def models_for_role(role: str | None) -> tuple[str, ...]:
    """The ordered models of one examination role; empty for an unknown role."""

    return MODELS_BY_ROLE.get(str(role or "").strip().upper(), ())


def model_role_problem(model: str | None, role: str | None) -> str | None:
    """Why this model may not perform ``role``'s examination, or ``None``.

    This is the central role policy: it is checked before a request is built and
    before a configuration is accepted, so a caller cannot smuggle a model into
    the wrong group by naming it directly.  An unknown role is itself refused.
    """

    requested = str(role or "").strip().upper()
    members = MODELS_BY_ROLE.get(requested)
    candidate = normalise_model_id(model)
    if members is None:
        return (
            f"{requested or 'No'} examination role is unknown. The roles are "
            f"{ROLE_PRIMARY} and {ROLE_SECONDARY}."
        )
    if not candidate:
        return f"No model is configured for {requested} examination."
    if candidate not in members:
        other = ROLE_SECONDARY if requested == ROLE_PRIMARY else ROLE_PRIMARY
        return (
            f"{candidate} is not a {requested} examiner model. The two groups are "
            f"permanently separate and never fall back into each other. "
            f"{requested} models: {', '.join(members)}. {candidate} belongs to "
            f"{other} examination only."
        )
    return marking_model_problem(candidate)


def marking_model_problem(model: str | None) -> str | None:
    """Why this id cannot be used anywhere on the marking route, or ``None``.

    The sentence names the model that was asked for, the route that may mark, and
    what to change.
    """

    candidate = normalise_model_id(model)
    if not candidate:
        return (
            "No marking model is configured. The verified marking route is "
            f"{', '.join(MARKING_MODELS)}."
        )
    if is_lightweight_model(candidate) and not is_registered(candidate):
        return (
            f"{candidate} is a lightweight model that is not registered, so it is "
            f"on no marking tier. The verified marking route is "
            f"{', '.join(MARKING_MODELS)}."
        )
    return registry_marking_problem(candidate)


def assignment_problem(model: str | None) -> str | None:
    """Why a paper may not be assigned to this model, or ``None``.

    Used where an *assignment* is written (job creation, the scheduler, the saved
    primary selection).  A secondary model is refused here even though it may
    mark as a fallback: the assignment is what the job records, and it must name
    a model the architecture chose rather than one a failure surfaced.
    """

    return registry_assignment_problem(normalise_model_id(model))


def marking_assignment_problem(model: str | None) -> str | None:
    """Why a *recorded* assignment is unusable now, or ``None``.

    A job records the model it was assigned before its first paid request.  This
    separates "this model may never mark" from "this model is retiring", so a
    paper already in flight is not silently moved or re-marked.
    """

    problem = assignment_problem(model)
    if problem is not None:
        return problem
    entry = get_model(model)
    if entry is None:  # pragma: no cover - assignment_problem covers this
        return f"{model} is not a verified marking model."
    if entry.retiring:
        return (
            f"{entry.model_id} is retiring"
            + (f" on {entry.retirement_date.isoformat()}" if entry.retirement_date else "")
            + "; the paper can still be marked by it, but a replacement should be "
            "scheduled."
        )
    return None


__all__ = [
    "MARKING_MODELS",
    "MODELS_BY_ROLE",
    "PRIMARY_MARKING_MODELS",
    "PRODUCTION_MARKING_MODEL",
    "ROLE_PRIMARY",
    "ROLE_SECONDARY",
    "SECONDARY_MARKING_MODELS",
    "UNTRUSTED_MARKING_SUFFIX",
    "assignment_problem",
    "is_disabled_marking_model",
    "is_lightweight_model",
    "is_marking_model",
    "is_primary_marking_model",
    "is_production_marking_model",
    "is_secondary_marking_model",
    "marking_assignment_problem",
    "marking_group",
    "marking_model_problem",
    "model_role_problem",
    "models_for_role",
    "normalise_model_id",
    "route_after",
]
