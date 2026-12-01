"""The status registry must report OCR from the process, not from the source tree.

A deployment either has a local OCR engine installed or it does not; the status
screen is the one place an operator can see which. These tests pin both answers
so the feature can never be reported ``available`` merely because the code
exists, and so a missing engine names what installing it takes.
"""

from __future__ import annotations

from types import SimpleNamespace

from app.correction import ocr
from app.schemas.status import SubsystemStatus
from app.services import status as status_service

OK = SubsystemStatus(state="ok", summary="observed working")
DOWN = SubsystemStatus(state="unavailable", summary="not observed")


def _local_ocr(features):
    return next(feature for feature in features if feature.name == "Local OCR")


def test_an_installed_engine_is_reported_available_with_its_version(monkeypatch) -> None:
    monkeypatch.setattr(
        ocr,
        "engine_status",
        lambda: SimpleNamespace(
            available=True, engine="rapidocr", version="1.4.4", reason=None, requirement=None
        ),
    )

    feature = _local_ocr(status_service._features(OK, OK))

    assert feature.state == "available"
    assert "rapidocr 1.4.4" in feature.reason
    # Confidence provenance is stated wherever the capability is claimed.
    assert "separate from marking confidence" in feature.reason


def test_a_missing_engine_is_unavailable_and_states_the_requirement(monkeypatch) -> None:
    monkeypatch.setattr(
        ocr,
        "engine_status",
        lambda: SimpleNamespace(
            available=False,
            engine=None,
            version=None,
            reason="no engine",
            requirement="install rapidocr-onnxruntime",
        ),
    )

    feature = _local_ocr(status_service._features(OK, OK))

    assert feature.state == "unavailable"
    assert "install rapidocr-onnxruntime" in feature.reason
    assert "unverifiable" in feature.reason


def test_ocr_availability_does_not_follow_the_worker(monkeypatch) -> None:
    """OCR runs in the reading process; a stopped worker must not hide it."""

    monkeypatch.setattr(
        ocr,
        "engine_status",
        lambda: SimpleNamespace(
            available=True, engine="rapidocr", version="1.4.4", reason=None, requirement=None
        ),
    )

    assert _local_ocr(status_service._features(DOWN, DOWN)).state == "available"
