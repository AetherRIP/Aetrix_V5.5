"""The verified model registry: ids, capabilities, tiers and lifecycle.

These tests exist because the model ids must never be accepted on trust.  A model
that is not in the registry cannot be configured or called, a model without PDF or
image input cannot mark a scanned paper, and the five-model architecture is two
explicit tiers: three primaries a paper may be assigned to, and two secondaries
that may only answer a recoverable fallback.
"""

from __future__ import annotations

import pytest
from app.core import model_registry
from app.core.marking_policy import (
    MARKING_MODELS,
    PRIMARY_MARKING_MODELS,
    PRODUCTION_MARKING_MODEL,
    SECONDARY_MARKING_MODELS,
    assignment_problem,
    is_disabled_marking_model,
    is_marking_model,
    is_primary_marking_model,
    marking_model_problem,
)
from app.core.model_registry import (
    MARKING_ROUTE_ORDER,
    PRIMARY_ORDER,
    REGISTRY,
    SECONDARY_ORDER,
    ModelRegistryError,
    can_be_assigned,
    can_mark,
    get_model,
    is_registered,
    models_for_role,
    registry_report,
    require_model,
    route_after,
)

PRIMARIES = ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash")
SECONDARIES = ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite")


def test_the_five_mission_models_are_registered():
    expected = {*PRIMARIES, *SECONDARIES}
    assert expected <= set(REGISTRY)


def test_three_primary_models_in_declared_priority_order():
    assert PRIMARY_MARKING_MODELS == PRIMARIES
    assert PRIMARY_ORDER == PRIMARIES
    # The route starts at the highest priority primary, not at the third.
    assert PRODUCTION_MARKING_MODEL == "gemini-4-hydrogen"
    assert PRODUCTION_MARKING_MODEL in PRIMARY_MARKING_MODELS
    assert [model.model_id for model in models_for_role(model_registry.ROLE_PRIMARY)] == (
        list(PRIMARIES)
    )


def test_two_secondary_models_in_declared_priority_order():
    assert SECONDARY_MARKING_MODELS == SECONDARIES
    assert SECONDARY_ORDER == SECONDARIES
    for model_id in SECONDARIES:
        entry = get_model(model_id)
        assert entry is not None
        assert entry.marking_group == "SECONDARY"


def test_the_route_is_the_primaries_then_the_secondaries():
    assert (*PRIMARIES, *SECONDARIES) == MARKING_ROUTE_ORDER
    assert MARKING_MODELS == MARKING_ROUTE_ORDER
    assert len(MARKING_ROUTE_ORDER) == 5
    # No sixth model.
    assert len(set(MARKING_ROUTE_ORDER)) == 5


def test_group_priorities_are_recorded_inside_each_tier():
    assert [get_model(m).marking_priority for m in PRIMARIES] == [1, 2, 3]
    assert [get_model(m).marking_priority for m in SECONDARIES] == [1, 2]
    for model_id in PRIMARIES:
        assert get_model(model_id).marking_group == "PRIMARY"


def test_route_after_stays_inside_the_models_own_group():
    """Rule C: a fallback may never cross the primary/secondary boundary.

    The walk is still not truncated to one entry -- a recoverable failure moves
    to the next model of the same group -- but the end of the primary group is
    the end of primary examination, and the secondary group has its own walk.
    """

    assert route_after("gemini-3.8-flash") == ("gemini-3.6-flash",)
    assert route_after("gemini-3.6-flash") == ()
    assert route_after("gemini-4-hydrogen") == PRIMARIES[1:]
    # The secondary group is a separate walk, never a continuation.
    assert route_after(SECONDARIES[0]) == SECONDARIES[1:]
    assert route_after(SECONDARIES[-1]) == ()
    # An unknown id must not widen a walk across groups.
    assert route_after("gemini-9-imaginary") == PRIMARIES


def test_all_five_may_mark_and_only_the_three_may_be_assigned():
    for model_id in PRIMARIES:
        assert can_mark(model_id), model_id
        assert can_be_assigned(model_id), model_id
        assert marking_model_problem(model_id) is None
        assert assignment_problem(model_id) is None
        assert is_primary_marking_model(model_id)
        assert not is_disabled_marking_model(model_id)

    for model_id in SECONDARIES:
        # A secondary is a real marking model...
        assert can_mark(model_id), model_id
        assert is_marking_model(model_id)
        assert marking_model_problem(model_id) is None
        # ...and can never be what a job is created for.
        assert not can_be_assigned(model_id)
        assert not is_primary_marking_model(model_id)
        problem = assignment_problem(model_id)
        assert problem is not None
        assert "secondary" in problem


def test_an_unregistered_model_is_refused_by_name():
    assert not is_registered("gemini-9-imaginary")
    assert get_model("gemini-9-imaginary") is None
    assert not can_mark("gemini-9-imaginary")
    problem = marking_model_problem("gemini-9-imaginary")
    assert "not a verified marking model" in problem
    assert "gemini-4-hydrogen" in problem
    with pytest.raises(ModelRegistryError):
        require_model("gemini-9-imaginary")


def test_a_lightweight_id_outside_the_registry_is_still_refused():
    """The suffix is no longer a blanket refusal, but registration still is."""

    assert is_disabled_marking_model("gemini-9.9-flash-lite")
    assert not is_primary_marking_model("gemini-9.9-flash-lite")
    problem = marking_model_problem("gemini-9.9-flash-lite")
    assert problem is not None
    assert "lightweight" in problem


def test_every_model_is_stable_and_accepts_a_scanned_paper():
    """A marking model must accept both page images and PDFs."""

    for model in REGISTRY.values():
        assert model.stability == "stable", model.model_id
        assert model.pdf_input and model.image_input, model.model_id
        assert model.structured_outputs, model.model_id
        assert model.context_limit >= 100_000
        assert model.source_url.startswith("https://ai.google.dev/")
        assert model.verified_on.isoformat()


def test_retirement_dates_are_recorded_rather_than_assumed():
    retiring = registry_report()["retiring"]
    # 3.1 Flash-Lite has an announced shutdown; Hydrogen has none.
    assert "gemini-3.1-flash-lite" in retiring
    assert get_model("gemini-3.1-flash-lite").retirement_date is not None
    assert "gemini-4-hydrogen" not in retiring
    assert get_model("gemini-4-hydrogen").retirement_date is None


def test_the_free_tier_data_use_flag_is_recorded_for_every_model():
    """Free-tier product-improvement use is a student-data fact, not a price."""

    for model in REGISTRY.values():
        assert model.free_tier is True
        assert model.free_tier_used_for_product_improvement is True


def test_the_report_names_both_tiers_routes_and_sources():
    report = registry_report()
    assert len(report["primary_models"]) == 3
    assert len(report["secondary_models"]) == 2
    assert report["marking_route"] == list(MARKING_ROUTE_ORDER)
    assert [row["model_id"] for row in report["secondary_models"]] == list(SECONDARIES)
    assert all(row["marking_group"] == "SECONDARY" for row in report["secondary_models"])
    assert all(row["can_mark"] for row in report["primary_models"])
    assert report["sources"]["catalogue"].startswith("https://ai.google.dev/")
    assert report["verified_on"] == "2026-11-25"
