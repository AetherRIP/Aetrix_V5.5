"""Strict separation of the primary and secondary examiner model groups.

These tests are the architectural rule in executable form:

* only the three primaries perform primary examination (initial marking,
  criterion evaluation, awards);
* only the two secondaries perform secondary examination (independent review,
  checking, disagreement resolution);
* a fallback never crosses the boundary in either direction;
* an unknown model or role is refused rather than guessed.

The functions under test are the same ones the request path and the settings
validator call, so a violation here is a violation of the runtime rule.
"""

from __future__ import annotations

import pytest
from app.core import marking_policy as policy
from app.core.model_permissions import AICapability, PermissionStatus, permission_for

PRIMARIES = ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash")
SECONDARIES = ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite")


def test_the_groups_are_exactly_the_declared_models() -> None:
    assert policy.PRIMARY_MARKING_MODELS == PRIMARIES
    assert policy.SECONDARY_MARKING_MODELS == SECONDARIES
    assert policy.models_for_role(policy.ROLE_PRIMARY) == PRIMARIES
    assert policy.models_for_role(policy.ROLE_SECONDARY) == SECONDARIES
    # The combined list is a menu of both groups, never one walkable chain.
    assert (*PRIMARIES, *SECONDARIES) == policy.MARKING_MODELS


@pytest.mark.parametrize("model", PRIMARIES)
def test_a_primary_model_may_perform_primary_examination(model: str) -> None:
    assert policy.model_role_problem(model, policy.ROLE_PRIMARY) is None
    assert permission_for(model, AICapability.MARKING) is PermissionStatus.ENABLED


@pytest.mark.parametrize("model", SECONDARIES)
def test_a_secondary_model_may_not_perform_primary_examination(model: str) -> None:
    problem = policy.model_role_problem(model, policy.ROLE_PRIMARY)
    assert problem is not None
    assert "permanently separate" in problem
    assert permission_for(model, AICapability.MARKING) is PermissionStatus.DISABLED


@pytest.mark.parametrize("model", SECONDARIES)
def test_a_secondary_model_may_perform_secondary_examination(model: str) -> None:
    assert policy.model_role_problem(model, policy.ROLE_SECONDARY) is None


@pytest.mark.parametrize("model", PRIMARIES)
def test_a_primary_model_may_not_perform_secondary_examination(model: str) -> None:
    """Rule A: a primary is never selected as a secondary examiner."""

    problem = policy.model_role_problem(model, policy.ROLE_SECONDARY)
    assert problem is not None
    assert "permanently separate" in problem


def test_an_unknown_model_is_refused_for_both_roles() -> None:
    for role in (policy.ROLE_PRIMARY, policy.ROLE_SECONDARY):
        assert policy.model_role_problem("gemini-9-imaginary", role) is not None


def test_an_unknown_role_is_refused_instead_of_defaulting() -> None:
    assert policy.model_role_problem(PRIMARIES[0], "tertiary") is not None
    assert policy.models_for_role("tertiary") == ()


@pytest.mark.parametrize("model", PRIMARIES)
def test_primary_fallback_stays_inside_the_primary_group(model: str) -> None:
    behind = policy.route_after(model)
    assert set(behind) <= set(PRIMARIES)
    assert not set(behind) & set(SECONDARIES)


@pytest.mark.parametrize("model", SECONDARIES)
def test_secondary_fallback_stays_inside_the_secondary_group(model: str) -> None:
    behind = policy.route_after(model)
    assert set(behind) <= set(SECONDARIES)
    assert not set(behind) & set(PRIMARIES)


def test_primary_exhaustion_produces_an_empty_walk() -> None:
    """The last primary has nothing behind it: exhaustion is not a hand-off."""

    assert policy.route_after(PRIMARIES[-1]) == ()
