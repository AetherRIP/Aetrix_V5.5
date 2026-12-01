"""The production marking policy: a five-model route, one assignment.

The policy is a property of the build, not a preference.  Configuration that
reorders the route, names a model outside it, drops the assigned model from it, or
assigns a paper to a secondary fails at boot; a legacy saved selection is refused
before a request is sent.  The route itself is what the call path walks.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.core.config import ModelChainEntry, ProviderSettings, get_settings
from app.core.errors import AppError, ErrorCode
from app.core.marking_policy import (
    MARKING_MODELS,
    PRIMARY_MARKING_MODELS,
    PRODUCTION_MARKING_MODEL,
    SECONDARY_MARKING_MODELS,
    assignment_problem,
    is_disabled_marking_model,
    is_marking_model,
    is_production_marking_model,
    marking_model_problem,
)
from app.providers.pricing import rate_for
from app.services.model_catalogue import (
    marking_policy_report,
    selected_model,
    set_selection,
)
from pydantic import ValidationError

PRIMARIES = ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash")
SECONDARIES = ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite")
ROUTE = [*PRIMARIES, *SECONDARIES]


def _chains(route: list[str]) -> dict[str, list[ModelChainEntry]]:
    return {
        "primary": [ModelChainEntry(model=model) for model in route],
        "review": [ModelChainEntry(model="gemini-3.5-flash-lite")],
        "lightweight": [ModelChainEntry(model="gemini-3.1-flash-lite")],
    }


def test_the_default_primary_chain_is_the_three_primaries() -> None:
    """The primary chain contains the primary group and nothing else."""

    settings = ProviderSettings()

    enabled = [entry.model for entry in settings.model_chains["primary"] if entry.enabled]
    assert enabled == list(PRIMARIES)
    assert list(MARKING_MODELS) == [*PRIMARIES, *SECONDARIES]
    assert list(PRIMARY_MARKING_MODELS) == list(PRIMARIES)
    assert list(SECONDARY_MARKING_MODELS) == list(SECONDARIES)
    # The secondary group has its own chain and is not a continuation.
    review = [entry.model for entry in settings.model_chains["review"] if entry.enabled]
    assert "gemini-4-hydrogen" not in review
    assert "gemini-3.8-flash" not in review
    assert "gemini-3.6-flash" not in review
    # The route starts at the highest priority primary, not at the third.
    assert settings.model_primary == "gemini-4-hydrogen"
    assert settings.model_primary == PRODUCTION_MARKING_MODEL


def test_every_model_the_chains_name_has_a_configured_rate() -> None:
    """An unpriced model hides its own spend.

    ``estimate_cost`` answers ``None`` for a model with no usable entry in
    ``provider.model_rates``, and the ledger stores that as ``COST_UNKNOWN`` with
    a ``NULL`` cost instead of refusing the call: the work succeeds and the money
    becomes invisible.  The marking route is not the only place a model is named
    — the review and lightweight roles name models in their own chains — so a
    chain change is enough to introduce an unpriced call.  Every enabled entry of
    every chain, and every model on the marking route, must therefore have a
    rate; dropping one must fail here rather than surface later as uncosted
    usage rows.
    """

    settings = get_settings()
    chains = settings.provider.model_chains
    for role in ("primary", "review", "lightweight"):
        assert chains.get(role), f"the {role} chain names no model"

    named = {entry.model for entries in chains.values() for entry in entries if entry.enabled}
    named |= set(MARKING_MODELS)

    missing = sorted(model for model in named if rate_for(settings, model) is None)
    assert not missing, (
        "models with no usable provider.model_rates entry, whose requests would "
        f"be recorded as COST_UNKNOWN: {missing}"
    )
    for model in sorted(named):
        rate = rate_for(settings, model)
        assert rate is not None
        assert rate.input_per_million > 0, model
        assert rate.output_per_million > 0, model


def test_all_five_are_marking_models_and_only_three_are_assignable() -> None:
    for model in ROUTE:
        assert is_marking_model(model)
        assert not is_disabled_marking_model(model)
        assert marking_model_problem(model) is None

    for model in SECONDARIES:
        assert not is_production_marking_model(model)
        problem = assignment_problem(model)
        assert problem is not None
        assert "secondary" in problem
        assert PRIMARIES[0] in problem

    for model in PRIMARIES:
        assert assignment_problem(model) is None


def test_a_lightweight_id_outside_the_route_is_still_refused() -> None:
    # The suffix is no longer a blanket refusal; registration is.
    assert is_disabled_marking_model("gemini-9.9-flash-lite")
    # Surrounding whitespace is not a different model.
    assert is_production_marking_model("  gemini-4-hydrogen  ")
    assert not is_production_marking_model("gemini-4-hydrogen-preview")


def test_configuration_accepts_the_declared_primary_chain() -> None:
    settings = ProviderSettings(model_chains=_chains(list(PRIMARIES)))

    enabled = [entry.model for entry in settings.model_chains["primary"] if entry.enabled]
    assert enabled == list(PRIMARIES)


def test_configuration_refuses_assigning_a_paper_to_a_secondary() -> None:
    with pytest.raises(ValidationError) as error:
        ProviderSettings(model_primary="gemini-3.5-flash-lite")

    message = str(error.value)
    assert "gemini-3.5-flash-lite" in message
    assert "secondary" in message


def test_configuration_refuses_a_reordered_route() -> None:
    """The order *is* the architecture: a fallback may only move forward."""

    with pytest.raises(ValidationError) as error:
        ProviderSettings(
            model_chains=_chains(["gemini-3.8-flash", "gemini-4-hydrogen"])
        )

    assert "out of order" in str(error.value)


def test_configuration_refuses_a_model_outside_the_route() -> None:
    with pytest.raises(ValidationError) as error:
        ProviderSettings(
            model_chains=_chains([*PRIMARIES, "gemini-3.1-pro-preview"])
        )

    message = str(error.value)
    assert "gemini-3.1-pro-preview" in message


def test_configuration_refuses_a_secondary_model_in_the_primary_chain() -> None:
    """Rule B: a secondary model may never be configured to mark."""

    with pytest.raises(ValidationError) as error:
        ProviderSettings(model_chains=_chains([*PRIMARIES, SECONDARIES[0]]))

    message = str(error.value)
    assert SECONDARIES[0] in message
    assert "secondary examiner" in message
    assert "permanently separate" in message


def test_configuration_refuses_the_same_model_twice() -> None:
    with pytest.raises(ValidationError) as error:
        ProviderSettings(
            model_chains=_chains(["gemini-4-hydrogen", "gemini-4-hydrogen"])
        )

    # The chain-shape validator refuses the repeat before the policy validator
    # runs; either refusal is correct, and the message names the model.
    assert "repeats a model" in str(error.value)
    assert "gemini-4-hydrogen" in str(error.value)


def test_configuration_refuses_a_route_that_drops_the_assigned_model() -> None:
    """A job assigned to 4 Hydrogen must be able to walk its own route."""

    with pytest.raises(ValidationError) as error:
        ProviderSettings(model_chains=_chains(["gemini-3.8-flash"]))

    message = str(error.value)
    assert "gemini-4-hydrogen" in message
    assert "does not include it" in message


def test_configuration_refuses_a_primary_chain_of_only_secondaries() -> None:
    with pytest.raises(ValidationError) as error:
        ProviderSettings(
            model_primary="gemini-3.6-flash",
            model_chains=_chains(list(SECONDARIES)),
        )

    message = str(error.value)
    assert "secondary examiner" in message
    assert SECONDARIES[0] in message


def test_a_legacy_saved_secondary_selection_is_refused_before_marking() -> None:
    class LegacySelection:
        def scalar(self, _statement: object) -> SimpleNamespace:
            return SimpleNamespace(model="gemini-3.1-flash-lite")

    with pytest.raises(AppError) as error:
        selected_model(LegacySelection(), get_settings(), "primary")

    assert error.value.code is ErrorCode.CONFIGURATION_ERROR
    assert "gemini-3.1-flash-lite" in error.value.message
    assert error.value.details["assignable_models"] == list(PRIMARIES)


def test_a_saved_secondary_is_refused_as_the_primary_selection() -> None:
    """The refusal happens before any project discovery or database write."""

    for model in SECONDARIES:
        with pytest.raises(AppError) as error:
            set_selection(None, get_settings(), "primary", model, actor="test")  # type: ignore[arg-type]

        assert error.value.code is ErrorCode.CONFLICT
        assert model in error.value.message
        assert "secondary" in error.value.message


def test_a_valid_model_id_is_not_refused_by_the_policy_gate() -> None:
    """The id shape is checked by the API, not by the marking policy.

    A malformed id is refused before any project discovery; the point here is
    that the policy gate is reached only by an id that could be a model.
    """

    with pytest.raises(AppError) as error:
        set_selection(None, get_settings(), "primary", "Not A Model", actor="test")  # type: ignore[arg-type]

    assert error.value.code is ErrorCode.CONFLICT
    assert "valid Gemini model id" in error.value.message


def test_the_admin_policy_report_names_both_tiers_and_the_route() -> None:
    report = marking_policy_report(get_settings())

    assert report["marking_model"] == PRODUCTION_MARKING_MODEL
    assert report["assignable_models"] == list(PRIMARIES)
    assert report["primary_models"] == list(PRIMARIES)
    assert report["secondary_models"] == list(SECONDARIES)
    # ``route`` is the primary walk, not a combined five-model list.
    assert report["route"] == list(PRIMARIES)
    assert report["primary_chain"] == list(PRIMARIES)
    assert report["enforced"] is True
    assert "secondary examiners" in report["note"]
    assert "never receives a primary fallback" in report["note"]
    assert report["note"].count("gemini-") >= 5
