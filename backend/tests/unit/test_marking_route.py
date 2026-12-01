"""The primary marking chain, driven through the real provider call path.

Every test here calls ``ProviderCallService.call`` -- the method the correction
worker's marking stage uses -- with the real primary chain configured and a
scripted provider.  The assertions read the requests the provider actually
received and the usage rows the service actually wrote, so a fallback that did
not happen cannot pass, and a run that kept calling models after a success cannot
pass either.

Scenarios: first primary succeeds, second, third, and every primary failing.
The last case is the group boundary: primary exhaustion must fail safely and
must never call a secondary model.  The simulated failures are provider
responses; they prove the routing, not Google's availability.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from app.core.config import ModelChainEntry, ProviderSettings, get_settings
from app.core.errors import AppError, ErrorCode
from app.core.marking_policy import (
    MARKING_MODELS,
    PRIMARY_MARKING_MODELS,
    SECONDARY_MARKING_MODELS,
)
from app.providers.base import LLMResponse, TokenUsage
from app.providers.circuit_breaker import CircuitBreaker
from app.providers.errors import (
    ProviderNetworkError,
    ProviderQuotaError,
    ProviderServerError,
)
from app.services.provider_calls import ProviderCallService
from app.services.provider_fleet import request_policy_report

TENANT = uuid.uuid4()

HYDROGEN = "gemini-4-hydrogen"
FLASH_38 = "gemini-3.8-flash"
FLASH_36 = "gemini-3.6-flash"
LITE_35 = "gemini-3.5-flash-lite"
LITE_31 = "gemini-3.1-flash-lite"
#: The primary group.  This is the only chain a marking call may walk.
ROUTE = [HYDROGEN, FLASH_38, FLASH_36]
#: The secondary group.  It reviews and checks; it never marks and is never a
#: primary fallback.
SECONDARY = [LITE_35, LITE_31]


class ScriptedProvider:
    """A provider whose reply per model is written by the test."""

    name = "scripted"

    def __init__(self, script: dict[str, list[object]]) -> None:
        self.script = {model: list(replies) for model, replies in script.items()}
        self.calls: list[str] = []
        self.keys_seen: list[str] = []

    def generate(self, request, api_key):
        self.calls.append(request.model)
        self.keys_seen.append(api_key.get_secret_value())
        replies = self.script.get(request.model) or []
        reply = replies.pop(0) if replies else "{}"
        if isinstance(reply, BaseException):
            raise reply
        return LLMResponse(
            text=str(reply),
            model=request.model,
            usage=TokenUsage(input_tokens=120, output_tokens=60, cached_tokens=0),
            finish_reason="STOP",
            provider_request_id=f"req-{request.model}-{len(self.calls)}",
            latency_ms=9,
        )


class FakeRegistry:
    model_role = "primary"

    def load(self, prompt_id: str, version: int | None = None) -> SimpleNamespace:
        return SimpleNamespace(
            prompt_id=prompt_id,
            version=version or 1,
            content="marking prompt",
            content_hash="0" * 64,
            path=f"{prompt_id}/v1.md",
            model_role="primary",
        )


class FakePromptVersions:
    def get_or_create(self, **kwargs) -> SimpleNamespace:
        return SimpleNamespace(id=uuid.uuid4())


class FakeUsage:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def record(self, **kwargs) -> SimpleNamespace:
        self.rows.append(kwargs)
        return SimpleNamespace(id=uuid.uuid4())


class FakePool:
    """One Aetrix pool per credential, each with a recorded project label."""

    def __init__(self, projects: list[str] | None = None) -> None:
        self.keys = [(uuid.uuid4(), project) for project in (projects or ["project-a"])]
        self.leases: list[str] = []
        self.failures: list[dict] = []
        self.successes: list[uuid.UUID] = []
        self.allowance_checked: list[str] = []

    def acquire(self, *, tenant_id, model, purpose, excluded=None):
        excluded = excluded or set()
        available = [item for item in self.keys if item[0] not in excluded]
        if not available:
            raise AppError(ErrorCode.PROVIDER_UNAVAILABLE, "no credential available")
        credential_id, project_id = available[0]
        self.leases.append(model)
        return SimpleNamespace(
            credential_id=credential_id,
            reservation_id=uuid.uuid4(),
            api_key=SimpleNamespace(get_secret_value=lambda: "test-key"),
            health="HEALTHY",
            project_id=project_id,
            contributor_id=None,
            pool_id=f"pool-{credential_id}",
        )

    def another_credential(self, *, tenant_id, model, excluded):
        return any(item[0] not in excluded for item in self.keys)

    def allowance_problem(self, model: str) -> str | None:
        # The real settings declare an allowance for all five models; this fake
        # records the check rather than repeating the policy.
        self.allowance_checked.append(model)
        return None

    def failure(self, lease, **kwargs):
        self.failures.append({"credential_id": lease.credential_id, **kwargs})

    def success(self, lease):
        self.successes.append(lease.credential_id)


def _settings(*, budget: int | None = None, attempts: int = 1):
    """The declared route, one attempt per model, the production ceiling."""

    base = get_settings()
    provider = base.provider.model_copy(
        update={
            "model_chains": {
                "primary": [ModelChainEntry(model=model) for model in ROUTE],
                "review": [ModelChainEntry(model=LITE_35)],
                "lightweight": [ModelChainEntry(model=LITE_31)],
            },
            "model_primary": HYDROGEN,
            # One attempt per model by default.  A test that exercises the
            # transient retry raises it, because a retry needs an attempt to
            # spend; production declares more and caps retries per operation.
            "max_attempts": attempts,
            # The production value is used unless a test deliberately lowers it,
            # so the route cannot be tested against a ceiling production lacks.
            "max_requests_per_operation": (
                budget if budget is not None else get_settings().provider.max_requests_per_operation
            ),
            "retry_backoff_seconds": 0.0,
        }
    )
    return base.model_copy(update={"provider": provider})


def _service(provider, usage=None, pool=None, budget: int | None = None, attempts: int = 1):
    return ProviderCallService(
        None,
        _settings(budget=budget, attempts=attempts),
        provider,
        FakeRegistry(),
        pool=pool or FakePool(["project-a", "project-b"]),
        usage=usage or FakeUsage(),
        prompt_versions=FakePromptVersions(),
        breaker=CircuitBreaker(threshold=3, open_seconds=300.0),
    )


def _mark(service, model=HYDROGEN):
    return service.call(
        tenant_id=TENANT,
        purpose="marking",
        prompt_id="aetrix_v5_5_marking",
        model=model,
    )


def test_the_two_groups_are_separate_and_ordered() -> None:
    assert list(MARKING_MODELS) == [*ROUTE, *SECONDARY]
    assert list(PRIMARY_MARKING_MODELS) == ROUTE
    assert list(SECONDARY_MARKING_MODELS) == SECONDARY


def test_scenario_a_the_first_primary_succeeds_and_nothing_else_is_called() -> None:
    provider = ScriptedProvider({HYDROGEN: ["{}"]})
    usage = FakeUsage()
    service = _service(provider, usage=usage)

    result = _mark(service)

    assert provider.calls == [HYDROGEN]
    assert result.response.model == HYDROGEN
    assert result.model_group == "PRIMARY"
    assert result.models_attempted == (HYDROGEN,)
    assert result.route == tuple(ROUTE)
    assert len(usage.rows) == 1
    assert usage.rows[0]["model"] == HYDROGEN
    assert usage.rows[0]["routing_decision"] == "SUCCESS"


def test_scenario_b_the_second_primary_answers_and_the_rest_is_not_called() -> None:
    provider = ScriptedProvider(
        {HYDROGEN: [ProviderServerError("down", status_code=503)], FLASH_38: ["{}"]}
    )
    usage = FakeUsage()
    service = _service(provider, usage=usage)

    result = _mark(service)

    assert provider.calls == [HYDROGEN, FLASH_38]
    assert result.response.model == FLASH_38
    assert result.model_group == "PRIMARY"
    assert result.models_attempted == (HYDROGEN, FLASH_38)
    # The third primary and both secondaries were never reached.
    assert FLASH_36 not in provider.calls
    assert LITE_35 not in provider.calls
    assert LITE_31 not in provider.calls
    assert len(usage.rows) == 2
    assert [row["success"] for row in usage.rows] == [False, True]


def test_scenario_c_the_third_primary_answers() -> None:
    provider = ScriptedProvider(
        {
            HYDROGEN: [ProviderServerError("down", status_code=503)],
            FLASH_38: [ProviderServerError("overloaded", status_code=502)],
            FLASH_36: ["{}"],
        }
    )
    service = _service(provider)

    result = _mark(service)

    assert provider.calls == [HYDROGEN, FLASH_38, FLASH_36]
    assert result.response.model == FLASH_36
    assert result.model_group == "PRIMARY"
    assert LITE_35 not in provider.calls


def test_scenario_d_primary_exhaustion_never_falls_into_the_secondary_group() -> None:
    """Rule B: even with every primary down, no secondary model is called."""

    provider = ScriptedProvider(
        {
            HYDROGEN: [ProviderServerError("down", status_code=503)],
            FLASH_38: [ProviderServerError("down", status_code=503)],
            FLASH_36: [ProviderServerError("down", status_code=504)],
            LITE_35: ["{}"],
            LITE_31: ["{}"],
        }
    )
    usage = FakeUsage()
    service = _service(provider, usage=usage)

    with pytest.raises(AppError) as error:
        _mark(service)

    # The secondary group is untouched, even though both models could answer.
    assert provider.calls == ROUTE
    assert LITE_35 not in provider.calls
    assert LITE_31 not in provider.calls
    assert error.value.code is ErrorCode.PROVIDER_UNAVAILABLE
    assert error.value.details["attempted"] == ROUTE
    assert error.value.details["attempted_groups"] == {
        HYDROGEN: "PRIMARY",
        FLASH_38: "PRIMARY",
        FLASH_36: "PRIMARY",
    }
    assert len(usage.rows) == 3


def test_scenario_e_all_primaries_failing_fails_safely() -> None:
    provider = ScriptedProvider(
        {model: [ProviderServerError("down", status_code=503)] for model in ROUTE}
    )
    usage = FakeUsage()
    service = _service(provider, usage=usage)

    with pytest.raises(AppError) as error:
        _mark(service)

    # Three primary attempts, and no fourth of any kind.
    assert provider.calls == ROUTE
    assert len(usage.rows) == 3
    assert all(row["success"] is False for row in usage.rows)

    assert error.value.code is ErrorCode.PROVIDER_UNAVAILABLE
    assert error.value.details["attempted"] == ROUTE
    assert error.value.details["attempted_groups"] == {
        HYDROGEN: "PRIMARY",
        FLASH_38: "PRIMARY",
        FLASH_36: "PRIMARY",
    }
    # The refusal is explicit that nothing was marked.
    assert "Nothing was marked" in error.value.message
    assert "no award was invented" in error.value.message


def test_scenario_f_a_usable_reply_is_returned_and_never_re_asked() -> None:
    """A returned reply is not a prompt to try another model.

    Whether the reply survives the evidence and mathematical checks is decided
    downstream.  The router's obligation is that it does not spend another paid
    request looking for a more favourable answer, so exactly one model is called
    and the reply is handed on unchanged.
    """

    provider = ScriptedProvider({HYDROGEN: ["{}"]})
    service = _service(provider)

    result = _mark(service)

    assert provider.calls == [HYDROGEN]
    assert result.response.text == "{}"
    assert result.models_attempted == (HYDROGEN,)


def test_a_project_scoped_quota_refusal_stops_the_route() -> None:
    """A shared allowance is not bypassed by changing model.

    The provider said the exhausted allowance is project-wide, so every model on
    that project shares it.  Walking the route would be quota evasion dressed as
    recovery, and it stops after the one request.
    """

    provider = ScriptedProvider(
        {
            HYDROGEN: [
                ProviderQuotaError(
                    "quota",
                    status_code=429,
                    provider_message=(
                        "Quota exceeded for quota metric 'Generate requests' "
                        "and limit 'Generate requests per project per minute'."
                    ),
                )
            ]
        }
    )
    usage = FakeUsage()
    service = _service(provider, usage=usage)

    with pytest.raises(AppError):
        _mark(service)

    assert provider.calls == [HYDROGEN]
    assert len(usage.rows) == 1
    assert usage.rows[0]["routing_decision"] == "STOP"


def test_a_model_scoped_quota_refusal_moves_to_the_next_model() -> None:
    """A per-model allowance is the model's own, so another model may answer."""

    provider = ScriptedProvider(
        {
            HYDROGEN: [
                ProviderQuotaError(
                    "quota",
                    status_code=429,
                    provider_message=(
                        "You exceeded your current quota for model "
                        "'gemini-4-hydrogen'."
                    ),
                )
            ],
            FLASH_38: ["{}"],
        }
    )
    usage = FakeUsage()
    service = _service(provider, usage=usage)

    result = _mark(service)

    assert provider.calls == [HYDROGEN, FLASH_38]
    assert result.response.model == FLASH_38


def test_each_attempt_is_attributed_to_the_pool_that_issued_it() -> None:
    """Fallback attempts are charged to the pool that made each request."""

    provider = ScriptedProvider(
        {HYDROGEN: [ProviderServerError("down", status_code=503)], FLASH_38: ["{}"]}
    )
    pool = FakePool(["project-a", "project-b"])
    service = _service(provider, pool=pool)

    result = _mark(service)

    # Both attempts came from the same pool in this fake, and the result names it.
    assert pool.leases == [HYDROGEN, FLASH_38]
    assert result.pool_id.startswith("pool-")
    assert result.credential_id is not None


def test_an_assigned_model_earlier_than_the_route_start_is_refused() -> None:
    """An unregistered marking model is refused before a request is sent."""

    provider = ScriptedProvider({})
    service = _service(provider)

    with pytest.raises(AppError) as error:
        _mark(service, model="gemini-9-imaginary")

    assert error.value.code is ErrorCode.CONFIGURATION_ERROR
    assert provider.calls == []


@pytest.mark.parametrize("model", SECONDARY)
def test_an_arbitrary_secondary_id_cannot_start_primary_examination(
    model: str,
) -> None:
    """Rule B at the request boundary: naming a secondary cannot bypass it.

    ``call(model=...)`` is how the pipeline names a paper's assigned model.  A
    secondary id passed here must be refused before any credential or request,
    even though the caller supplied it explicitly.
    """

    provider = ScriptedProvider({model: ["{}"]})
    usage = FakeUsage()
    service = _service(provider, usage=usage)

    with pytest.raises(AppError) as error:
        _mark(service, model=model)

    assert error.value.code is ErrorCode.CONFIGURATION_ERROR
    assert "permanently separate" in error.value.message
    assert provider.calls == []
    assert usage.rows == []


# -- the request ceiling -----------------------------------------------------


def test_the_declared_ceiling_covers_every_primary_and_the_one_retry() -> None:
    """Six requests: three primary opportunities, one retry and headroom."""

    assert ProviderSettings.model_fields["max_requests_per_operation"].default == 6
    report = request_policy_report(_settings())

    assert report["max_requests_per_operation"] >= 6
    assert report["route_models"] == ROUTE
    assert report["route_length"] == 3
    assert report["transient_retries_per_operation"] == 1
    # Three model opportunities plus the single retry: four requests at most.
    assert report["maximum_requests_per_operation"] == 4
    assert report["degraded"] is False


def test_a_ceiling_below_the_route_is_reported_as_degraded() -> None:
    """Two requests cannot run three primary models, and the page is told so."""

    report = request_policy_report(_settings(budget=2))

    assert report["degraded"] is True
    assert "below the 3 models" in report["degraded_reason"]
    assert report["maximum_requests_per_operation"] == 2


def test_the_secondary_chain_is_never_reached_by_a_marking_call() -> None:
    """Both Lite models are reachable and both stay unused by marking."""

    provider = ScriptedProvider(
        {
            HYDROGEN: [ProviderServerError("down", status_code=503)],
            FLASH_38: [ProviderServerError("down", status_code=503)],
            FLASH_36: [ProviderServerError("down", status_code=503)],
            LITE_35: ["{}"],
            LITE_31: ["{}"],
        }
    )
    usage = FakeUsage()
    service = _service(provider, usage=usage)

    with pytest.raises(AppError):
        _mark(service)

    assert provider.calls == ROUTE
    assert all(row["success"] is False for row in usage.rows)


def test_the_last_primary_retries_then_stops_within_the_primary_group() -> None:
    """Three primaries, one retry on the last, and then an honest failure.

    A 5xx on a model with somewhere to go advances the chain immediately, so the
    first two models cost one request each.  The third has nowhere to go inside
    its group, so it uses the operation's single transient retry.  Four requests,
    four ledger rows, and the group ends there -- no secondary model is tried.
    """

    script: dict[str, list[object]] = {
        model: [ProviderServerError("down", status_code=503)] for model in ROUTE
    }
    script[FLASH_36] = [ProviderServerError("down", status_code=503)] * 2
    provider = ScriptedProvider(script)
    usage = FakeUsage()
    service = _service(provider, usage=usage, attempts=2)

    with pytest.raises(AppError) as error:
        _mark(service)

    assert provider.calls == [HYDROGEN, FLASH_38, FLASH_36, FLASH_36]
    assert len(provider.calls) == 4
    assert len(usage.rows) == 4
    assert [row["routing_decision"] for row in usage.rows] == [
        "NEXT_MODEL",
        "NEXT_MODEL",
        "RETRY_SAME_MODEL",
        "STOP",
    ]
    assert LITE_35 not in provider.calls
    assert error.value.details["max_requests_per_operation"] == 6
    assert error.value.details["unreached"] == []


def test_the_retry_does_not_consume_a_model_opportunity() -> None:
    """A broken connection buys one retry, and the route still moves on."""

    provider = ScriptedProvider(
        {
            HYDROGEN: [
                ProviderNetworkError("connection reset"),
                ProviderNetworkError("connection reset"),
            ],
            FLASH_38: ["{}"],
        }
    )
    usage = FakeUsage()
    service = _service(provider, usage=usage, attempts=2)

    result = _mark(service)

    assert provider.calls == [HYDROGEN, HYDROGEN, FLASH_38]
    assert result.response.model == FLASH_38
    assert [row["routing_decision"] for row in usage.rows] == [
        "RETRY_SAME_MODEL",
        "NEXT_MODEL",
        "SUCCESS",
    ]


def test_a_retry_may_not_spend_a_request_a_remaining_model_needs() -> None:
    """At a ceiling of three the retry is refused, so the chain can finish.

    This is the defect the mission found: a retry taken before the models behind
    it had been tried is what left a later primary unreached.
    """

    provider = ScriptedProvider(
        {
            HYDROGEN: [
                ProviderNetworkError("connection reset"),
                ProviderNetworkError("connection reset"),
            ],
            FLASH_38: ["{}"],
        }
    )
    usage = FakeUsage()
    service = _service(provider, usage=usage, budget=3, attempts=2)

    result = _mark(service)

    assert provider.calls == [HYDROGEN, FLASH_38]
    assert result.response.model == FLASH_38
    assert usage.rows[0]["routing_decision"] == "NEXT_MODEL"


def test_a_spent_ceiling_reports_unreached_models_without_claiming_attempts() -> None:
    """Models the ceiling never let through are named as unreached, not attempted."""

    provider = ScriptedProvider(
        {model: [ProviderServerError("down", status_code=503)] for model in ROUTE}
    )
    usage = FakeUsage()
    service = _service(provider, usage=usage, budget=2)

    with pytest.raises(AppError) as error:
        _mark(service)

    assert provider.calls == [HYDROGEN, FLASH_38]
    assert error.value.details["attempted"] == [HYDROGEN, FLASH_38]
    assert error.value.details["unreached"] == [FLASH_36]
    assert "Not reached" in error.value.message
    assert FLASH_36 in error.value.message


@pytest.mark.parametrize("assigned", [FLASH_38, FLASH_36])
def test_a_later_assignment_starts_at_its_own_position(assigned: str) -> None:
    """A job assigned to P2 or P3 starts there and never calls an earlier model."""

    provider = ScriptedProvider({assigned: ["{}"]})
    usage = FakeUsage()
    service = _service(provider, usage=usage)

    result = _mark(service, model=assigned)

    assert provider.calls == [assigned]
    assert result.response.model == assigned
    assert HYDROGEN not in provider.calls
    assert result.model_chain_position == 0


def test_each_attempt_is_charged_to_the_pool_that_served_it() -> None:
    """The ledger row and the pool that took the request name the same lease."""

    provider = ScriptedProvider(
        {HYDROGEN: [ProviderServerError("down", status_code=503)], FLASH_38: ["{}"]}
    )
    pool = FakePool(["project-a"])
    usage = FakeUsage()
    service = _service(provider, usage=usage, pool=pool)

    _mark(service)

    assert [row["credential_id"] for row in usage.rows] == [
        pool.keys[0][0],
        pool.keys[0][0],
    ]
    # The failure belongs to the key that received the 503, not to the fleet.
    assert pool.failures[0]["credential_id"] == pool.keys[0][0]
