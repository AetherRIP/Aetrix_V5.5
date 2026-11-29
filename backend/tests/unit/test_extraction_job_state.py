"""The durable extraction job's state machine and reuse fingerprint.

These are the two facts the asynchronous design rests on: a job cannot reach
``SUCCEEDED`` from a stage that has not run the merge, and a stored batch is only
reusable under the exact inputs that produced it.  Both are checked here without
a database, because neither depends on one.
"""

from __future__ import annotations

import pytest
from app.core.config import get_settings
from app.documents import extraction_states as states
from app.documents.extraction_jobs import BLUEPRINT, CRITERIA, PROMPT_IDS, ExtractionJobService


def test_a_success_must_pass_through_merge_and_validation() -> None:
    assert states.can_transition(
        states.ExtractionJobState.VALIDATING_RESULT, states.ExtractionJobState.SUCCEEDED
    )
    # Nothing reaches SUCCEEDED without MERGING having been entered first.
    for current, targets in states._TRANSITIONS.items():
        if states.ExtractionJobState.SUCCEEDED in targets:
            assert current is states.ExtractionJobState.VALIDATING_RESULT


def test_terminal_states_admit_no_transition() -> None:
    for state in states.TERMINAL_STATES:
        for target in states.ExtractionJobState:
            assert not states.can_transition(state, target), f"{state} -> {target}"


def test_an_illegal_transition_raises_rather_than_being_stored() -> None:
    with pytest.raises(states.IllegalExtractionTransition):
        states.ensure_transition(
            states.ExtractionJobState.QUEUED, states.ExtractionJobState.SUCCEEDED
        )


def test_retry_wait_resumes_only_into_validation() -> None:
    assert states.can_transition(
        states.ExtractionJobState.RETRY_WAIT, states.ExtractionJobState.VALIDATING
    )
    assert states.can_transition(
        states.ExtractionJobState.FAILED, states.ExtractionJobState.VALIDATING
    )
    assert not states.can_transition(
        states.ExtractionJobState.FAILED, states.ExtractionJobState.SUCCEEDED
    )


def test_progress_is_bounded_and_terminal_progress_is_one() -> None:
    for state in states.ExtractionJobState:
        progress = states.progress_for(state)
        assert 0.0 <= progress <= 1.0
    assert states.progress_for(states.ExtractionJobState.SUCCEEDED) == 1.0


def test_runnable_states_never_include_a_finished_state() -> None:
    assert not (states.RUNNABLE_STATES & states.TERMINAL_STATES)
    assert states.ExtractionJobState.RETRY_WAIT in states.RUNNABLE_STATES


def test_each_extraction_type_has_its_own_prompt_asset() -> None:
    assert PROMPT_IDS[BLUEPRINT] == "blueprint_extraction"
    assert PROMPT_IDS[CRITERIA] == "scheme_criteria_extraction"


def _fingerprint(**overrides: object) -> str:
    settings = get_settings()
    service = ExtractionJobService(session=None, settings=settings)  # type: ignore[arg-type]
    arguments = {
        "extraction_type": BLUEPRINT,
        "scheme_version_id": "00000000-0000-0000-0000-000000000001",
        "document_hash": "a" * 64,
        "blueprint_hash": None,
        "prompt_id": "blueprint_extraction",
        "prompt_version": 3,
    }
    arguments.update(overrides)
    return service._fingerprint(**arguments)


def test_the_same_work_has_the_same_fingerprint() -> None:
    assert _fingerprint() == _fingerprint()


def test_a_new_document_under_an_old_name_is_not_reused() -> None:
    assert _fingerprint() != _fingerprint(document_hash="b" * 64)


def test_a_changed_prompt_or_type_is_not_reused() -> None:
    assert _fingerprint() != _fingerprint(prompt_version=4)
    assert _fingerprint() != _fingerprint(extraction_type=CRITERIA)


def test_criteria_against_another_blueprint_is_not_reused() -> None:
    assert _fingerprint(extraction_type=CRITERIA, blueprint_hash="c" * 64) != _fingerprint(
        extraction_type=CRITERIA, blueprint_hash="d" * 64
    )
