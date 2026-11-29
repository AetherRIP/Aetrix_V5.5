"""The five-model marking route, driven through the real provider call path.

Every test here calls ``ProviderCallService.call`` -- the method the correction
worker's marking stage uses -- with the real five-model route configured and a
scripted provider.  The assertions read the requests the provider actually
received and the usage rows the service actually wrote, so a fallback that did
not happen cannot pass, and a run that kept calling models after a success cannot
pass either.

Scenarios follow the mission's Phase 8.2: first primary succeeds, second, third,
secondary, and all five failing.  The simulated failures are provider responses;
they prove the routing, not Google's availability.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from app.core.config import ModelChainEntry, get_settings
from app.core.errors import AppError, ErrorCode
from app.core.marking_policy import MARKING_MODELS
from app.providers.base import LLMResponse, TokenUsage
from app.providers.circuit_breaker import CircuitBreaker
from app.providers.errors import ProviderQuotaError, ProviderServerError
from app.services.provider_calls import ProviderCallService

TENANT = uuid.uuid4()

HYDROGEN = "gemini-4-hydrogen"
FLASH_38 = "gemini-3.8-flash"
FLASH_36 = "gemini-3.6-flash"
LITE_35 = "gemini-3.5-flash-lite"
LITE_31 = "gemini-3.1-flash-lite"
ROUTE = [HYDROGEN, FLASH_38, FLASH_36, LITE_35, LITE_31]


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


def _settings():
    """The declared route, with one attempt per model and room for five."""

    base = get_settings()
    provider = base.provider.model_copy(
        update={
            "model_chains": {
                "primary": [ModelChainEntry(model=model) for model in ROUTE],
                "review": [ModelChainEntry(model=LITE_35)],
                "lightweight": [ModelChainEntry(model=LITE_31)],
            },
            "model_primary": HYDROGEN,
            "max_attempts": 1,
            "max_requests_per_operation": 8,
            "retry_backoff_seconds": 0.0,
        }
    )
    return base.model_copy(update={"provider": provider})


def _service(provider, usage=None, pool=None):
    return ProviderCallService(
        None,
        _settings(),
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


def test_the_route_is_the_five_models_in_declared_order() -> None:
    assert list(MARKING_MODELS) == ROUTE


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


def test_scenario_d_the_secondary_tier_answers_after_every_primary_failed() -> None:
    provider = ScriptedProvider(
        {
            HYDROGEN: [ProviderServerError("down", status_code=503)],
            FLASH_38: [ProviderServerError("down", status_code=503)],
            FLASH_36: [ProviderServerError("down", status_code=504)],
            LITE_35: ["{}"],
        }
    )
    usage = FakeUsage()
    service = _service(provider, usage=usage)

    result = _mark(service)

    assert provider.calls == [HYDROGEN, FLASH_38, FLASH_36, LITE_35]
    assert result.response.model == LITE_35
    # The tier that answered is recorded, not merely the model id.
    assert result.model_group == "SECONDARY"
    assert result.models_attempted == (HYDROGEN, FLASH_38, FLASH_36, LITE_35)
    # 3.1 Flash Lite was never needed.
    assert LITE_31 not in provider.calls
    assert len(usage.rows) == 4


def test_scenario_e_all_five_failing_fails_safely_with_five_attempts() -> None:
    provider = ScriptedProvider(
        {
            HYDROGEN: [ProviderServerError("down", status_code=503)],
            FLASH_38: [ProviderServerError("down", status_code=503)],
            FLASH_36: [ProviderServerError("down", status_code=503)],
            LITE_35: [ProviderServerError("down", status_code=503)],
            LITE_31: [ProviderServerError("down", status_code=503)],
        }
    )
    usage = FakeUsage()
    service = _service(provider, usage=usage)

    with pytest.raises(AppError) as error:
        _mark(service)

    # Five model attempts, and no sixth.
    assert provider.calls == ROUTE
    assert len(usage.rows) == 5
    assert all(row["success"] is False for row in usage.rows)

    assert error.value.code is ErrorCode.PROVIDER_UNAVAILABLE
    assert error.value.details["attempted"] == ROUTE
    assert error.value.details["attempted_groups"] == {
        HYDROGEN: "PRIMARY",
        FLASH_38: "PRIMARY",
        FLASH_36: "PRIMARY",
        LITE_35: "SECONDARY",
        LITE_31: "SECONDARY",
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
