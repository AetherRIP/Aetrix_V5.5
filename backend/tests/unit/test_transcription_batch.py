"""Sharing one blind reading request between questions on the same pages.

The production cost this covers: a 40-question paper bought 40 transcription
requests over 7 distinct pages, transmitting the same page image six times and
repeating the same instructions behind it.  Grouping is only safe if a shared
reply cannot let one question's reading stand in for another's, so these tests
pin both halves of the contract:

* the planner only ever groups questions whose page sets are identical;
* the parser accepts a reply one question at a time, and names every question it
  could not read so the caller can buy that question its own request.
"""

from __future__ import annotations

from app.correction import transcription_batch as batch


def test_questions_on_the_same_pages_share_one_request() -> None:
    targets = [
        ("7", ("p2",), (2,)),
        ("8", ("p2",), (2,)),
        ("9", ("p2",), (2,)),
    ]

    batches = batch.plan_batches(targets, max_questions=8)

    assert len(batches) == 1
    assert batches[0].question_ids == ("7", "8", "9")
    assert batches[0].page_indices == (2,)
    assert batches[0].shared


def test_questions_on_different_pages_never_share_a_request() -> None:
    """Sharing across page sets would send a page the reader was not asked about."""

    targets = [("1a", ("p1",), (1,)), ("7", ("p2",), (2,))]

    batches = batch.plan_batches(targets, max_questions=8)

    assert [item.question_ids for item in batches] == [("1a",), ("7",)]
    assert all(not item.shared for item in batches)


def test_the_batch_order_is_the_selection_order() -> None:
    """The riskiest award is read first, so an interrupted run spent its requests
    on the questions that mattered most."""

    targets = [
        ("13", ("p3",), (3,)),
        ("1a", ("p1",), (1,)),
        ("14", ("p3",), (3,)),
    ]

    batches = batch.plan_batches(targets, max_questions=8)

    assert [item.question_ids for item in batches] == [("13", "14"), ("1a",)]


def test_a_group_larger_than_the_limit_is_split_not_thinned() -> None:
    targets = [(str(index), ("p1",), (1,)) for index in range(1, 8)]

    batches = batch.plan_batches(targets, max_questions=3)

    assert [item.question_ids for item in batches] == [
        ("1", "2", "3"),
        ("4", "5", "6"),
        ("7",),
    ]
    assert sum(len(item.question_ids) for item in batches) == 7


def test_one_question_is_a_single_request_not_a_shared_one() -> None:
    """The reference implementation of this stage, unchanged."""

    batches = batch.plan_batches([("1a", ("p1",), (1,))], max_questions=8)

    assert len(batches) == 1
    assert not batches[0].shared


def test_a_duplicate_question_is_planned_once() -> None:
    targets = [("1a", ("p1",), (1,)), ("1a", ("p1",), (1,))]

    batches = batch.plan_batches(targets, max_questions=8)

    assert [item.question_ids for item in batches] == [("1a",)]


def test_a_question_with_no_pages_is_left_to_the_caller() -> None:
    """It is recorded as unavailable; no request is spent on it."""

    targets = [("1a", (), ()), ("7", ("p2",), (2,))]

    batches = batch.plan_batches(targets, max_questions=8)

    assert [item.question_ids for item in batches] == [("7",)]


def test_a_complete_reply_gives_every_reading_and_retries_nothing() -> None:
    payload = {
        "readings": [
            {
                "question_id": "7",
                "evidence_status": "WRITTEN",
                "transcript": "x = 4",
                "confidence": 0.9,
            },
            {
                "question_id": "8",
                "evidence_status": "ABSENT",
                "transcript": None,
                "confidence": 0.9,
            },
        ]
    }

    reply = batch.parse_batch_reply(payload, expected=["7", "8"])

    assert reply.retry == ()
    assert reply.problem is None
    assert reply.readings["7"].transcript == "x = 4"
    assert reply.readings["8"].evidence_status == "ABSENT"


def test_a_question_the_reply_left_out_is_retried_on_its_own() -> None:
    """One unusable entry costs one request, never the group."""

    payload = {"readings": [{"question_id": "7", "transcript": "x = 4"}]}

    reply = batch.parse_batch_reply(payload, expected=["7", "8"])

    assert "8" in reply.retry
    assert "7" not in reply.retry


def test_a_duplicated_question_is_ambiguous_and_retried() -> None:
    payload = {
        "readings": [
            {"question_id": "7", "transcript": "x = 4"},
            {"question_id": "7", "transcript": "x = 5"},
        ]
    }

    reply = batch.parse_batch_reply(payload, expected=["7"])

    assert reply.retry == ("7",)
    assert "7" not in reply.readings


def test_a_question_that_was_not_asked_is_used_for_nothing() -> None:
    payload = {
        "readings": [
            {"question_id": "7", "transcript": "x = 4"},
            {"question_id": "99", "transcript": "not asked for"},
        ]
    }

    reply = batch.parse_batch_reply(payload, expected=["7"])

    assert "99" not in reply.readings
    assert reply.unexpected == ("99",)
    assert reply.retry == ()


def test_an_unreadable_envelope_retries_every_question() -> None:
    """A malformed batch degrades the request shape, never the verification."""

    not_an_object = batch.parse_batch_reply(["x"], expected=["7", "8"])
    no_readings = batch.parse_batch_reply({"answers": []}, expected=["7", "8"])

    assert not_an_object.retry == ("7", "8")
    assert not_an_object.problem == "NOT_AN_OBJECT"
    assert no_readings.retry == ("7", "8")
    assert no_readings.problem == "NO_READINGS"


def test_a_contradictory_entry_is_illegible_not_absent() -> None:
    """The same rule the single-question reply has always been held to."""

    payload = {
        "readings": [
            {"question_id": "7", "evidence_status": "ABSENT", "transcript": "2x + 1"},
            {"question_id": "8", "evidence_status": "WRITTEN", "transcript": "   "},
        ]
    }

    reply = batch.parse_batch_reply(payload, expected=["7", "8"])

    assert reply.readings["7"].evidence_status == "ILLEGIBLE"
    assert reply.readings["8"].evidence_status == "ILLEGIBLE"


def test_an_unknown_status_and_a_bad_confidence_are_not_trusted() -> None:
    payload = {
        "readings": [
            {
                "question_id": "7",
                "evidence_status": "PROBABLY",
                "transcript": "x = 4",
                "confidence": "very sure",
            }
        ]
    }

    reading = batch.parse_batch_reply(payload, expected=["7"]).readings["7"]

    assert reading.evidence_status == "ILLEGIBLE"
    assert reading.confidence is None
