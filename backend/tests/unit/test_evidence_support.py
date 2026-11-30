"""The eight disputed questions, replayed from their stored readings.

Every string in this module is copied from the stored records of the run that
produced the disputed verdicts (job ``6d87e832``): the marking pass's recorded
answer, the blind reading's transcript, and the scheme's printed answer.  Nothing
is invented: the tests exist to pin the verdicts this repository now produces for
the evidence it actually holds.

Two of those cases cannot be decided from text at all, and the tests say so
rather than pretending otherwise:

* Q26 and Q30 — the marking pass and the blind reader both wrote the answer the
  scheme prints where the page holds the student's own, wrong, digits.  Existence
  in a reading that silently repaired arithmetic cannot be established from the
  reading; that is what the rubric-aware criterion step and a person are for.
* Q37b — the part is blank on the page (the benchmark records only crossed-out
  marks), yet the reader returned a full derivation.  The deterministic layers
  see consistent mathematics; the contested-reading record already sends the
  question to review.

The tests therefore pin both the fixed verdicts and the known limits, so a later
change cannot quietly claim to have solved what it has not.
"""

from __future__ import annotations

from app.correction import evidence_support as es

# -- Q23: correct award, misread digits ------------------------------------
# The marking pass withheld A1 and quoted the student's wrong final answer as its
# reason.  Only the two awarded quotations are evidence for the award.
Q23_QUOTES = [
    ("2x^2-14x+3x-21", "M1"),
    ("2x^3-14x^2+3x^2-21x+4x^2-28+6x", "M1dep"),
]
Q23_WITHHELD_QUOTE = ("2x^3-7x^2-19x-42", "A1")
Q23_TRANSCRIPT = (
    "(x + 2)(2x^2 - 14x + 3x - 21) 2x^3 - 14x^2 + 3x^2 - 21x + 4x^2 - 28 + 6x"
    " = 2x^3 - 7x^2 - 15x - 42"
)
Q23_EXPECTED = {"A1": "2x^3 - 7x^2 - 43x - 42"}

# -- Q27: the quoted bracket is on the page as an equivalent product --------
Q27_QUOTES = [
    ("(2x^2-10x)(x-3)", "M1"),
    ("2x^3-10x^2-6x^2-30x", "M1"),
]
Q27_WITHHELD_QUOTE = ("2x^3-16x^2-30x", "A1")
Q27_TRANSCRIPT = "2x(x - 5)(x - 3) = 2x^3 - 10x^2 - 6x^2 - 30x = 2x^3 - 16x^2 - 30x"
Q27_EXPECTED = {"A1": "2x^3 - 16x^2 + 30x"}

# -- Q30: the reader stopped mid-number ------------------------------------
Q30_QUOTES = [
    ("(12x^2+4x)(2x-3)", "M1"),
    ("24x^3+8x^2-36x^2-12x", "M1"),
    ("24x^3-28x^2-12x", "A1"),
]
Q30_TRANSCRIPT = (
    "(12x^2 + 4x)(2x - 3) 24 x^3 + 8x^2 - 36x^2 - 12x = 24x^3 - 28x -"
)
Q30_EXPECTED = {"A1": "24x^3 - 28x^2 - 12x"}

# -- Q36: two digits read differently by the two readers -------------------
Q36_QUOTES = [
    ("3x^2+16x-12", "M1"),
    ("3x^3+16x^2-12x+18x^2+96x-72", "M1ft"),
    ("3x^3+34x^2+84x-72", "A1"),
]
Q36_TRANSCRIPT = (
    "(x + 6)(3x^2 + 18x - 12) 3x^3 + 18x^2 - 12x + 18x^2 + 36x - 72"
    " = 3x^3 + 34x^2 + 84x - 72"
)
Q36_EXPECTED = {"A1": "3x^3 + 34x^2 + 84x - 72"}

# -- Q29: the quote exists and contradicts the scheme ----------------------
# M1 was awarded; A1 was withheld and its quotation is the marker's reason.
Q29_QUOTES = [("8x^2+20x-6x^2-9x", "M1")]
Q29_WITHHELD_QUOTE = ("2x^2-11x", "A1")
Q29_TRANSCRIPT = "8x^2 + 20x - 6x^2 - 9x = 2x^2 - 11x"
Q29_EXPECTED = {"A1": "2x^2 + 29x"}

# -- Q26: both readings repaired the arithmetic ----------------------------
Q26_QUOTES = [
    ("5x^2+6x-15x-18", "M1"),
    ("20x^3-36x^2-72x+5x^2-9x-18", "M1"),
    ("20x^3-31x^2-81x-18", "A1"),
]
Q26_TRANSCRIPT = (
    "(4x + 1)(x - 3)(5x + 6) = (4x + 1)(5x^2 + 6x - 15x - 18)"
    " = 20x^3 - 36x^2 - 72x + 5x^2 - 9x - 18 = 20x^3 - 31x^2 - 81x - 18"
)
Q26_EXPECTED = {"A1": "20x^3 - 31x^2 - 81x - 18"}

# -- Q37b: a blank part, returned as a full derivation ---------------------
Q37B_QUOTES = [("a^-1.5 b^-0.5", "M1"), ("a^1/3 b^0.2", "M1"), ("a^3 b^2", "A1")]
Q37B_TRANSCRIPT = "a^-1.5 b^-0.5 / a^-0.5 b^-2.5 = a^1/3 b^0.2 a^3 b^2"
Q37B_EXPECTED = {"A1": "a^3 b^2"}

# -- Q8: a zero against a reading that shows the working -------------------
Q8_TRANSCRIPT = "8y^2 - 2y + 12y - 3"
Q8_EXPECTED = {"A1": "8y^2 + 10y - 3"}


def _layers(assessment: es.EvidenceAssessment, layer: str) -> list[es.LayerVerdict]:
    return [item for item in assessment.layers if item.layer == layer]


def test_q23_awarded_evidence_passes_and_the_withheld_quote_is_ignored():
    """The false failure: both awarded quotations are in the contested reading."""

    assessment = es.assess_question(
        Q23_QUOTES,
        transcript=Q23_TRANSCRIPT,
        reading_status="DIFFERS",
        expected_answers=Q23_EXPECTED,
    )
    assert assessment.status == es.STATUS_PASS
    assert not any(item.status == es.FAILED for item in assessment.layers)


def test_q27_equivalent_bracket_form_is_supported():
    """``(2x^2-10x)(x-3)`` and ``2x(x-5)(x-3)`` are the same mathematics."""

    assessment = es.assess_question(
        Q27_QUOTES,
        transcript=Q27_TRANSCRIPT,
        reading_status="DIFFERS",
        expected_answers=Q27_EXPECTED,
    )
    existence = _layers(assessment, es.LAYER_EXISTENCE)
    assert any(item.reason == es.REASON_EQUIVALENT_FORM for item in existence)
    assert assessment.status == es.STATUS_PASS
    assert not any(item.status == es.FAILED for item in assessment.layers)


def test_withheld_mark_quotation_is_not_evidence_for_the_award():
    """A quotation explaining a withheld mark cannot fail the marks that were paid.

    Both false failures this change removes were of this shape: the marking pass
    was right, quoted the student's wrong answer as the reason it withheld A1,
    and the evidence check failed the whole question on that quotation.
    """

    withheld = es.assess_question(
        [Q23_WITHHELD_QUOTE],
        transcript=Q23_TRANSCRIPT,
        reading_status="AGREES",
        expected_answers=Q23_EXPECTED,
    )
    assert withheld.status == es.STATUS_FAIL  # why it must not be assessed at all

    awarded = es.assess_question(
        Q23_QUOTES,
        transcript=Q23_TRANSCRIPT,
        reading_status="AGREES",
        expected_answers=Q23_EXPECTED,
    )
    assert awarded.status == es.STATUS_PASS


def test_q30_truncated_reading_cannot_prove_absence():
    assessment = es.assess_question(
        Q30_QUOTES,
        transcript=Q30_TRANSCRIPT,
        reading_status="DIFFERS",
        expected_answers=Q30_EXPECTED,
    )
    assert assessment.status == es.STATUS_UNVERIFIABLE
    assert assessment.failed_layer is None


def test_q36_digits_read_differently_leave_the_quote_unverified():
    assessment = es.assess_question(
        Q36_QUOTES,
        transcript=Q36_TRANSCRIPT,
        reading_status="DIFFERS",
        expected_answers=Q36_EXPECTED,
    )
    assert assessment.status == es.STATUS_UNVERIFIABLE
    assert not any(item.status == es.FAILED for item in assessment.layers)


def test_q29_awarded_evidence_passes_but_the_zero_is_contested():
    """Q29 was an under-award, not a false pass: M1's quotation is on the page.

    The missed mark is caught by the zero rule below, not by the evidence check.
    """

    assessment = es.assess_question(
        Q29_QUOTES,
        transcript=Q29_TRANSCRIPT,
        reading_status="AGREES",
        expected_answers=Q29_EXPECTED,
    )
    assert assessment.status == es.STATUS_PASS

    missed = es.missing_final_answer(
        Q29_TRANSCRIPT, expected_answers=("2x^2 + 29x",), awarded=1
    )
    assert missed.status == es.NOT_APPLICABLE  # one mark awarded: not a zero

    zero = es.missing_final_answer(
        Q29_TRANSCRIPT, expected_answers=("2x^2 + 29x",), awarded=0
    )
    assert zero.status == es.UNVERIFIABLE
    assert zero.reason == "EXPECTED_ANSWER_MAY_BE_PRESENT"


def test_support_contradiction_is_a_definite_failure():
    """If a quotation for an awarded final-answer mark contradicts the scheme."""

    assessment = es.assess_question(
        [("2x^2-11x", "A1")],
        transcript=Q29_TRANSCRIPT,
        reading_status="AGREES",
        expected_answers=Q29_EXPECTED,
    )
    assert assessment.status == es.STATUS_FAIL
    assert assessment.failed_layer == es.LAYER_SUPPORT
    assert _layers(assessment, es.LAYER_SUPPORT)[-1].reason == (
        es.REASON_CONTRADICTS_EXPECTED
    )


def test_q26_known_limit_both_readings_repaired_the_arithmetic():
    """Documented limitation, not a pass: text alone cannot detect a repaired read.

    The page (``benchmark/anonymized_samples/student_p05.png``) shows
    ``20x^3 - 32x^2 + 63x - 18``; both the marking pass and the blind reader
    returned the scheme's ``-81x``.  Every deterministic layer therefore agrees,
    which is why the rubric-aware criterion step exists and why this test records
    the limitation instead of asserting success.
    """

    assessment = es.assess_question(
        Q26_QUOTES,
        transcript=Q26_TRANSCRIPT,
        reading_status="AGREES",
        expected_answers=Q26_EXPECTED,
    )
    assert assessment.status == es.STATUS_PASS
    assert "LOW" not in assessment.status


def test_q37b_blank_part_returns_consistent_mathematics():
    """The reader fabricated a derivation for a blank part; layers see no defect."""

    assessment = es.assess_question(
        Q37B_QUOTES,
        transcript=Q37B_TRANSCRIPT,
        reading_status="DIFFERS",
        expected_answers=Q37B_EXPECTED,
    )
    # The quotation is present in the reading, so existence is satisfied even
    # though the readings differ elsewhere; the contested reading is recorded by
    # the TRANSCRIPTION verdict, which already sends this question to a person.
    assert assessment.status == es.STATUS_PASS


def test_quote_from_another_question_fails_attribution():
    assessment = es.assess_question(
        [("a^3 b^2", "A1")],
        transcript="a^3 b^2",
        reading_status="AGREES",
        other_question_texts=("answer to 37a: a^3 b^2",),
        expected_answers={"A1": "a^3 b^2"},
    )
    assert assessment.status == es.STATUS_FAIL
    assert assessment.failed_layer == es.LAYER_ATTRIBUTION


def test_quote_of_this_question_is_not_failed_by_a_neighbour():
    assessment = es.assess_question(
        [("2x^2 + 29x", "A1")],
        transcript="8x^2 + 20x - 6x^2 + 9x = 2x^2 + 29x",
        reading_status="AGREES",
        other_question_texts=("2x^2 + 11x",),
        expected_answers={"A1": "2x^2 + 29x"},
    )
    assert assessment.status == es.STATUS_PASS


def test_method_mark_is_not_applicable_to_the_support_layer():
    """An expansion is not supposed to equal the final answer."""

    assessment = es.assess_question(
        [("2x^2-14x+3x-21", "M1")],
        transcript="2x^2 - 14x + 3x - 21",
        reading_status="AGREES",
        expected_answers={"A1": "2x^3 - 7x^2 - 43x - 42"},
    )
    assert assessment.status == es.STATUS_PASS
    assert _layers(assessment, es.LAYER_SUPPORT)[0].status == es.NOT_APPLICABLE


def test_award_with_no_quotation_is_unverified_not_passed():
    assessment = es.assess_question(
        (), transcript="8y^2 + 10y - 3", reading_status="AGREES"
    )
    assert assessment.status == es.STATUS_UNVERIFIABLE
    assert assessment.layers[0].reason == es.REASON_NO_QUOTES


def test_failure_outranks_unverifiable():
    assessment = es.assess_question(
        [("2x^2-11x", "A1"), ("not on the page at all", "M1")],
        transcript="8x^2 + 20x - 6x^2 - 9x = 2x^2 - 11x",
        reading_status="AGREES",
        expected_answers={"A1": "2x^2 + 29x"},
    )
    assert assessment.status == es.STATUS_FAIL


def test_missing_answer_detected_when_reading_contains_the_scheme_answer():
    verdict = es.missing_final_answer(
        "8x^2 + 20x - 6x^2 + 9x = 2x^2 + 29x",
        expected_answers=("2x^2 + 29x",),
        awarded=0,
    )
    assert verdict.status == es.FAILED
    assert verdict.reason == es.REASON_MATCHES_EXPECTED


def test_q8_zero_is_contradicted_by_the_reading():
    """The reading's unsimplified expansion *is* the scheme's answer.

    ``8y^2 - 2y + 12y - 3`` is ``8y^2 + 10y - 3``, so a zero for A1 contradicts
    the independent reading and must reach a person as a definite concern.
    """

    verdict = es.missing_final_answer(
        Q8_TRANSCRIPT, expected_answers=tuple(Q8_EXPECTED.values()), awarded=1
    )
    assert verdict.status == es.NOT_APPLICABLE  # awarded marks: not a zero

    zero = es.missing_final_answer(
        Q8_TRANSCRIPT, expected_answers=tuple(Q8_EXPECTED.values()), awarded=0
    )
    assert zero.status == es.FAILED
    assert zero.reason == es.REASON_MATCHES_EXPECTED


def test_criterion_layer_is_never_inferred_from_the_other_layers():
    """Existence and support say nothing about whether the work earns the mark."""

    assessment = es.assess_question(
        Q29_QUOTES,
        transcript=Q29_TRANSCRIPT,
        reading_status="AGREES",
        expected_answers=Q29_EXPECTED,
    )
    assert assessment.status == es.STATUS_PASS
    assert assessment.criterion.status == es.CRITERION_NOT_RUN
    assert assessment.describe()["criterion"]["layer"] == es.LAYER_CRITERION


def test_an_evidence_pass_cannot_approve_without_criterion_adjudication():
    """The gate: a policy that requires the criterion step is not met by text."""

    assessment = es.assess_question(
        Q29_QUOTES,
        transcript=Q29_TRANSCRIPT,
        reading_status="AGREES",
        expected_answers=Q29_EXPECTED,
    )
    assert es.may_present(assessment) is True
    assert es.may_present(assessment, criterion_required=True) is False

    supported = es.assess_question(
        Q29_QUOTES,
        transcript=Q29_TRANSCRIPT,
        reading_status="AGREES",
        expected_answers=Q29_EXPECTED,
        criterion=es.criterion_layer("SUPPORTED", detail={"model": "x"}),
    )
    assert es.may_present(supported, criterion_required=True) is True

    refused = es.assess_question(
        Q29_QUOTES,
        transcript=Q29_TRANSCRIPT,
        reading_status="AGREES",
        expected_answers=Q29_EXPECTED,
        criterion=es.criterion_layer("NOT_SUPPORTED"),
    )
    assert refused.criterion.status == es.FAILED
    assert es.may_present(refused, criterion_required=True) is False


def test_absent_reading_does_not_claim_a_missed_answer():
    verdict = es.missing_final_answer(
        None, expected_answers=("8y^2 + 10y - 3",), awarded=0
    )
    assert verdict.status == es.UNVERIFIABLE
    assert verdict.reason == es.REASON_NO_READING


def test_a_method_mark_is_not_compared_with_the_final_answer():
    """A scheme row can carry the question's answer on a method mark.

    This is the shape that sent correct, fully supported answers to a person: the
    scheme's transcription attaches ``x = 4`` to ``M1`` as well as ``A1``, so the
    student's ``2x = 8`` was compared with ``4``, declared a contradiction, and a
    two-mark answer at 0.95 confidence was queued for human review.
    """

    assessment = es.assess_question(
        [("2x = 8", "M1"), ("x = 4", "A1")],
        transcript="2x = 8\nx = 4",
        reading_status="AGREES",
        expected_answers={"M1": "x = 4", "A1": "x = 4"},
    )

    assert assessment.status == es.STATUS_PASS
    support = _layers(assessment, es.LAYER_SUPPORT)
    assert support[0].status == es.NOT_APPLICABLE
    assert support[0].reason == es.REASON_METHOD_MARK
    assert support[1].status == es.SUPPORTED


def test_an_answer_mark_that_contradicts_the_scheme_is_still_a_failure():
    """Skipping method marks must not weaken the final-answer check."""

    assessment = es.assess_question(
        [("x = 7", "A1")],
        transcript="x = 7",
        reading_status="AGREES",
        expected_answers={"A1": "x = 4"},
    )

    assert assessment.status == es.STATUS_FAIL
    assert assessment.failed_layer == es.LAYER_SUPPORT


def test_an_uncoded_quotation_is_still_compared():
    """Without a code the layer cannot tell what was awarded: it stays strict."""

    assert es.is_answer_bearing(None) is True
    assert es.is_answer_bearing("A1") is True
    assert es.is_answer_bearing("B2") is True
    assert es.is_answer_bearing("M1") is False
    assert es.is_answer_bearing("M1FT") is False
    assert es.is_answer_bearing("m2") is False
