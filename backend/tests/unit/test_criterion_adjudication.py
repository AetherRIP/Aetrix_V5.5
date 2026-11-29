"""The page-anchored criterion stage, its rules and its gate.

The cases are the ones this stage exists for: a hand-written sign error that
both an AI marking pass and an AI blind reader "corrected", and a blank part that
both readers filled in.  The module under test never sees ink in these tests — it
sees the reply an image-reading model returned about the ink — so what is proven
here is the *acceptance logic*: no reply can turn an observation into a pass it
does not support, and no verdict can accept an award the page contradicts.

Live re-reading of the benchmark images is a separate, provider-backed
validation; it is not simulated here and is reported as not run.
"""

from __future__ import annotations

import io
import json
from types import SimpleNamespace

import pytest
from app.core.config import get_settings
from app.correction import criterion_adjudication as ca
from app.correction import verification_status
from app.correction.findings import SEVERITY_DEFINITE
from PIL import Image

PAGE = 5


def reply(
    *criteria: dict,
    question_id: str = "26",
    reading: str | None = None,
    ambiguities: list[str] | None = None,
    pages: list[int] | None = None,
) -> str:
    return json.dumps(
        {
            "question_id": question_id,
            "reading": {
                "observed_writing": reading or "",
                "ambiguities": ambiguities or [],
                "pages_inspected": pages or [PAGE],
            },
            "criteria": list(criteria),
        }
    )


def entry(
    reference: str = "A1#1",
    *,
    verdict: str = "PASS",
    observed: str = "",
    blank: bool = False,
    satisfied: bool | None = True,
    page: int | None = PAGE,
    ambiguities: list[str] | None = None,
    explanation: str = "because",
) -> dict:
    payload = {
        "reference": reference,
        "page": page,
        "observed_writing": observed,
        "blank": blank,
        "ambiguities": ambiguities or [],
        "verdict": verdict,
        "explanation": explanation,
    }
    if satisfied is not None:
        payload["satisfied"] = satisfied
    return payload


def parse(text: str, **kwargs):
    return ca.parse_reply(
        text,
        question_id=kwargs.pop("question_id", "26"),
        references=kwargs.pop("references", ["A1#1"]),
        supplied_pages=kwargs.pop("supplied_pages", [PAGE]),
        expected_by_reference=kwargs.pop("expected_by_reference", None),
    )


class TestObservationRules:
    """A verdict is only usable when its own observation supports it."""

    def test_a_pass_with_no_observed_writing_is_unverifiable(self) -> None:
        result = parse(reply(entry(verdict="PASS", observed="")))

        assert result.status == ca.VERDICT_UNVERIFIABLE
        assert result.verdicts[0].reason == ca.REASON_NO_OBSERVATION

    def test_a_pass_on_a_blank_region_is_not_a_pass(self) -> None:
        result = parse(reply(entry(verdict="PASS", blank=True, satisfied=True)))

        assert result.status == ca.VERDICT_UNVERIFIABLE
        assert result.verdicts[0].reason == ca.REASON_CONTRADICTORY
        # It is also not recorded as a failure of the candidate: the model's two
        # statements conflict, and this stage does not pick one.
        assert result.status != ca.VERDICT_FAIL

    @pytest.mark.parametrize("verdict", ["PASS", "FAIL"])
    def test_one_ambiguity_makes_either_verdict_unverifiable(self, verdict: str) -> None:
        result = parse(
            reply(
                entry(
                    verdict=verdict,
                    observed="2x^2 + 29x",
                    ambiguities=["the coefficient of x could be 29 or 20"],
                )
            )
        )

        assert result.status == ca.VERDICT_UNVERIFIABLE
        assert result.verdicts[0].reason == ca.REASON_AMBIGUOUS

    def test_a_verdict_about_a_page_that_was_not_supplied_is_unverifiable(self) -> None:
        result = parse(reply(entry(verdict="PASS", observed="x + 1", page=9)))

        assert result.status == ca.VERDICT_UNVERIFIABLE
        assert result.verdicts[0].reason == ca.REASON_PAGE_NOT_SUPPLIED

    def test_a_missing_page_is_not_read_as_the_supplied_one(self) -> None:
        payload = entry(verdict="PASS", observed="x + 1")
        payload.pop("page")

        result = parse(reply(payload))

        assert result.verdicts[0].reason == ca.REASON_PAGE_NOT_SUPPLIED

    def test_a_pass_and_a_failed_judgement_cannot_both_stand(self) -> None:
        result = parse(reply(entry(verdict="PASS", observed="x + 1", satisfied=False)))

        assert result.verdicts[0].reason == ca.REASON_CONTRADICTORY

    def test_a_failure_and_a_satisfied_judgement_cannot_both_stand(self) -> None:
        result = parse(reply(entry(verdict="FAIL", observed="x + 1", satisfied=True)))

        assert result.verdicts[0].reason == ca.REASON_CONTRADICTORY

    def test_a_failure_on_a_blank_region_is_an_observation_not_a_guess(self) -> None:
        result = parse(reply(entry(verdict="FAIL", blank=True, satisfied=False)))

        assert result.status == ca.VERDICT_FAIL
        assert result.verdicts[0].blank is True
        assert result.verdicts[0].observed_writing == ""

    def test_a_failure_with_no_writing_and_no_blank_claim_is_unverifiable(self) -> None:
        result = parse(reply(entry(verdict="FAIL", observed="", blank=False)))

        assert result.status == ca.VERDICT_UNVERIFIABLE
        assert result.verdicts[0].reason == ca.REASON_NO_OBSERVATION

    def test_an_unknown_verdict_word_is_unverifiable(self) -> None:
        result = parse(reply(entry(verdict="PROBABLY")))

        assert result.verdicts[0].reason == ca.REASON_UNKNOWN_VERDICT

    def test_the_model_may_say_it_cannot_decide(self) -> None:
        result = parse(
            reply(
                entry(
                    verdict="UNVERIFIABLE",
                    observed="x + 1",
                    ambiguities=["the sign is unclear"],
                )
            )
        )

        assert result.status == ca.VERDICT_UNVERIFIABLE


class TestSchemeComparison:
    """Text is never proof of ink, and scheme equivalence never awards."""

    def test_a_pass_whose_observation_contradicts_the_scheme_answer_is_unverifiable(self) -> None:
        # The scheme prints 2x^2 + 29x; the model says it observed 2x^2 - 29x and
        # nevertheless passed the mark.  One half of the reply is wrong and this
        # stage sends it to a person rather than choosing.
        result = parse(
            reply(entry(verdict="PASS", observed="2x^2 - 29x", satisfied=True)),
            expected_by_reference={"A1#1": "2x^2 + 29x"},
        )

        assert result.status == ca.VERDICT_UNVERIFIABLE
        assert result.verdicts[0].reason == ca.REASON_SCHEME_CONTRADICTS

    def test_a_failure_of_the_scheme_answer_is_unverifiable(self) -> None:
        result = parse(
            reply(entry(verdict="FAIL", observed="2x^2 + 29x", satisfied=False)),
            expected_by_reference={"A1#1": "2x^2 + 29x"},
        )

        assert result.verdicts[0].reason == ca.REASON_SCHEME_CONTRADICTS

    def test_a_method_mark_is_not_compared_with_the_final_answer(self) -> None:
        # The criterion states no expected answer, which is what a method mark
        # looks like in an approved scheme.  The intermediate is not the final
        # answer, and the verdict stands.
        payload = entry(verdict="PASS", observed="2x(x + 5)", satisfied=True)
        payload.pop("satisfied")

        result = parse(reply(payload), expected_by_reference={"A1#1": ""})

        assert result.status == ca.VERDICT_PASS
        assert result.verdicts[0].observed_writing == "2x(x + 5)"

    def test_an_unparseable_expression_does_not_trigger_the_comparison(self) -> None:
        result = parse(
            reply(entry(verdict="PASS", observed="?? + scribble")),
            expected_by_reference={"A1#1": "2x^2 + 29x"},
        )

        # SymPy cannot decide, so it does not accuse the model of contradiction.
        assert result.status == ca.VERDICT_PASS


class TestReplyShape:
    """What the reply covers decides what it can be trusted to have decided."""

    def test_a_criterion_the_reply_omits_is_not_run(self) -> None:
        result = parse(
            reply(entry(reference="A1#1", verdict="PASS", observed="x")),
            references=["A1#1", "M1#1"],
        )

        assert result.verdict("M1#1").status == ca.VERDICT_NOT_RUN
        assert result.verdict("M1#1").reason == ca.REASON_NOT_REPORTED
        # One unadjudicated criterion keeps the question from being a pass.
        assert result.status == ca.VERDICT_NOT_RUN

    def test_a_duplicated_criterion_is_unverifiable(self) -> None:
        result = parse(
            reply(
                entry(verdict="PASS", observed="x"),
                entry(verdict="FAIL", observed="y", satisfied=False),
            )
        )

        assert result.verdicts[0].status == ca.VERDICT_UNVERIFIABLE
        assert result.verdicts[0].reason == ca.REASON_DUPLICATE

    def test_an_unreadable_reply_leaves_every_criterion_unverifiable(self) -> None:
        result = parse("not json at all")

        assert result.status == ca.VERDICT_UNVERIFIABLE
        assert result.reason == ca.REASON_REPLY_UNREADABLE
        assert result.verdicts[0].status == ca.VERDICT_UNVERIFIABLE

    def test_a_reply_about_another_question_is_unverifiable(self) -> None:
        result = parse(reply(entry(observed="x"), question_id="25"), question_id="26")

        assert result.reason == ca.REASON_QUESTION_MISMATCH
        assert result.verdicts[0].status == ca.VERDICT_UNVERIFIABLE

    def test_unexpected_references_are_recorded_not_dropped(self) -> None:
        result = parse(
            reply(
                entry(reference="A1#1", verdict="PASS", observed="x"),
                entry(reference="B9#9", verdict="PASS", observed="y"),
            )
        )

        assert result.unexpected_references == ("B9#9",)

    def test_aggregation_lets_one_failure_beat_a_pass(self) -> None:
        result = parse(
            reply(
                entry(reference="M1#1", verdict="PASS", observed="method"),
                entry(reference="A1#1", verdict="FAIL", observed="wrong", satisfied=False),
            ),
            references=["M1#1", "A1#1"],
        )

        assert result.verdict("M1#1").status == ca.VERDICT_PASS
        assert result.status == ca.VERDICT_FAIL

    def test_aggregation_never_turns_not_run_into_pass(self) -> None:
        assert (
            ca.aggregate_status(
                [
                    ca.CriterionVerdict("M1#1", ca.VERDICT_PASS, "ok"),
                    ca.CriterionVerdict("A1#1", ca.VERDICT_NOT_RUN, ca.REASON_NOT_REPORTED),
                ]
            )
            == ca.VERDICT_NOT_RUN
        )


class TestGate:
    """The gate a stored verdict produces for an award."""

    def test_a_pass_allows_the_award_to_stand(self) -> None:
        decision = ca.gate(3, ca.VERDICT_PASS, required=True)

        assert decision.requires_review is False
        assert decision.blocks_approval is False

    def test_a_failure_requires_review_and_blocks_approval(self) -> None:
        decision = ca.gate(3, ca.VERDICT_FAIL, required=True)

        assert decision.requires_review is True
        assert decision.blocks_approval is True
        assert decision.code == ca.CODE_CONTRADICTED

    def test_an_unverifiable_verdict_requires_review(self) -> None:
        decision = ca.gate(3, ca.VERDICT_UNVERIFIABLE, required=True)

        assert decision.requires_review is True
        assert decision.code == ca.CODE_UNVERIFIED

    def test_not_run_is_never_treated_as_a_pass(self) -> None:
        decision = ca.gate(3, ca.VERDICT_NOT_RUN, required=True)

        assert decision.requires_review is True
        assert decision.blocks_approval is True
        assert decision.code == ca.CODE_NOT_RUN

    def test_a_missing_record_is_never_treated_as_a_pass(self) -> None:
        decision = ca.gate(3, None, required=True)

        assert decision.requires_review is True
        assert decision.code == ca.CODE_MISSING

    def test_an_unknown_status_fails_closed(self) -> None:
        decision = ca.gate(3, "PROBABLY", required=True)

        assert decision.requires_review is True

    def test_five_judgements_are_distinct_in_the_record(self) -> None:
        codes = {
            ca.gate(3, None, required=True).code,
            ca.gate(3, ca.VERDICT_NOT_RUN, required=True).code,
            ca.gate(3, ca.VERDICT_UNVERIFIABLE, required=True).code,
            ca.gate(3, ca.VERDICT_FAIL, required=True).code,
            ca.gate(3, ca.VERDICT_PASS, required=True).code,
        }

        assert len(codes) == 5

    def test_a_zero_is_not_gated_as_an_award(self) -> None:
        assert ca.gate(0, None, required=True).requires_review is False

    def test_requirement_off_is_not_a_failed_check(self) -> None:
        decision = ca.gate(3, None, required=False)

        assert decision.requires_review is False
        assert decision.status == ca.CODE_NOT_REQUIRED


class TestApprovalGate:
    """Approval reads stored records, per question, and fails closed."""

    def _rows(self, *pairs):
        return [
            SimpleNamespace(question_id=question_id, awarded_marks=awarded)
            for question_id, awarded in pairs
        ]

    def _records(self, **by_question):
        return {
            question_id: {ca.KIND: (status, {})}
            for question_id, status in by_question.items()
        }

    def test_one_unverified_award_blocks_the_paper(self) -> None:
        block = ca.approval_block(
            self._rows(("1a", 2), ("1b", 3)),
            self._records(**{"1a": ca.VERDICT_PASS}),
            required=True,
        )

        assert block.blocked is True
        assert block.questions == ("1b",)

    def test_a_successful_question_cannot_compensate_for_an_unverified_one(self) -> None:
        block = ca.approval_block(
            self._rows(("1a", 2), ("1b", 3)),
            self._records(**{"1a": ca.VERDICT_PASS, "1b": ca.VERDICT_UNVERIFIABLE}),
            required=True,
        )

        assert block.blocked is True
        assert block.questions == ("1b",)

    def test_every_pass_lets_approval_proceed(self) -> None:
        block = ca.approval_block(
            self._rows(("1a", 2), ("1b", 3)),
            self._records(**{"1a": ca.VERDICT_PASS, "1b": ca.VERDICT_PASS}),
            required=True,
        )

        assert block.blocked is False

    def test_a_zero_needs_no_criterion_verdict(self) -> None:
        block = ca.approval_block(
            self._rows(("1a", 0)),
            self._records(),
            required=True,
        )

        assert block.blocked is False

    def test_a_paper_that_did_not_require_adjudication_is_not_blocked(self) -> None:
        block = ca.approval_block(
            self._rows(("1a", 2)), self._records(), required=False
        )

        assert block.blocked is False


class TestAnswerPresence:
    """A page-anchored reading decides a missed-answer investigation."""

    def test_writing_that_meets_the_answer_point_is_not_an_award(self) -> None:
        code, _severity, message = ca.answer_presence_signal(ca.VERDICT_PASS)

        assert code == "ANSWER_CONFIRMED_ON_PAGE"
        assert "not changed" in message

    def test_the_answer_absent_from_the_page_exposes_a_fabricated_reading(self) -> None:
        code, severity, _message = ca.answer_presence_signal(ca.VERDICT_FAIL)

        assert code == "ANSWER_NOT_ON_PAGE"
        assert severity == SEVERITY_DEFINITE

    @pytest.mark.parametrize("status", [ca.VERDICT_UNVERIFIABLE, ca.VERDICT_NOT_RUN, None])
    def test_an_undecided_page_keeps_the_zero_under_review(self, status) -> None:
        code, _severity, _message = ca.answer_presence_signal(status)

        assert code == "ANSWER_PRESENCE_UNVERIFIED"


class TestRecordedCases:
    """The four cases that motivated this stage, replayed as reply fixtures.

    The page facts and the stored fabricated readings are the ones recorded for
    job 6d87e832.  What is exercised here is the acceptance logic, not a live
    image reading: no provider was called, so these do not claim that the stage
    has been validated on the images.
    """

    #: What the page shows, as established for these scripts.
    PAGE_Q26 = "20x^3 - 32x^2 + 63x - 18"
    PAGE_Q30 = "22x^3 - 28x^2 - 12x"
    PAGE_Q36 = "3x^3 + 34x^2 + 86x - 72"
    #: The A-mark answer the scheme prints; both readers wrote this instead of
    #: the page's own value.
    SCHEME_Q26 = "20x^3 - 32x^2 - 23x + 6"

    def test_q26_a_contradicted_award_is_sent_to_a_person(self) -> None:
        result = parse(
            reply(
                entry(
                    verdict="FAIL",
                    observed=self.PAGE_Q26,
                    satisfied=False,
                    explanation="the x-term and constant differ from the scheme",
                )
            ),
            question_id="26",
            expected_by_reference={"A1#1": self.SCHEME_Q26},
        )

        assert result.status == ca.VERDICT_FAIL
        decision = ca.gate(4, result.status, required=True)
        assert decision.blocks_approval is True

    @pytest.mark.parametrize(
        ("question_id", "observed"),
        [("30", PAGE_Q30), ("36", PAGE_Q36)],
    )
    def test_the_same_rule_holds_for_q30_and_q36(self, question_id, observed) -> None:
        result = parse(
            reply(
                entry(verdict="FAIL", observed=observed, satisfied=False),
                question_id=question_id,
            ),
            question_id=question_id,
        )

        assert result.status == ca.VERDICT_FAIL
        assert ca.gate(4, result.status, required=True).requires_review is True

    def test_q37b_a_blank_part_cannot_be_passed_by_a_fabricated_derivation(self) -> None:
        # The stored reading contains a derivation for part (b); the page is
        # blank.  A page-anchored reply that says so is a failure, and the three
        # fabricated marks go to a person rather than being accepted.
        result = parse(
            reply(
                entry(
                    verdict="FAIL",
                    blank=True,
                    satisfied=False,
                    explanation="the space for part (b) is empty",
                ),
                question_id="37b",
            ),
            question_id="37b",
        )

        assert result.status == ca.VERDICT_FAIL
        assert result.verdicts[0].blank is True
        assert ca.gate(3, result.status, required=True).blocks_approval is True

    def test_q37b_a_pass_over_a_blank_region_is_refused(self) -> None:
        # The failure mode this stage must never have: a reply that fills in the
        # expected answer for a blank part and calls it satisfied.
        result = parse(
            reply(
                entry(verdict="PASS", blank=True, satisfied=True),
                question_id="37b",
            ),
            question_id="37b",
        )

        assert result.status == ca.VERDICT_UNVERIFIABLE
        assert ca.gate(3, result.status, required=True).requires_review is True

    def test_a_reply_that_repeats_the_scheme_answer_is_still_only_a_claim(self) -> None:
        """The residual risk, stated rather than hidden.

        A model that reads the page and writes the scheme's answer while saying
        it observed writing it produces a ``PASS`` this module cannot distinguish
        from a true one.  The record keeps the observation, the page and the
        model, so a person can check it — and that is why the stage is off by
        default until it has been validated against the images.
        """

        result = parse(
            reply(
                entry(verdict="PASS", observed=self.SCHEME_Q26, satisfied=True),
                question_id="26",
            ),
            question_id="26",
            expected_by_reference={"A1#1": self.SCHEME_Q26},
        )

        assert result.status == ca.VERDICT_PASS
        assert result.verdicts[0].observed_writing == self.SCHEME_Q26


class TestCrop:
    """The zoom is an aid and never the only view."""

    def _png(self) -> bytes:
        image = Image.new("RGB", (600, 900), "white")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()

    def test_a_valid_region_is_cropped(self) -> None:
        data = ca.crop_region(
            self._png(), {"x0": 0.1, "y0": 0.1, "x1": 0.5, "y1": 0.4}
        )

        assert data is not None
        assert data[:2] == b"\xff\xd8"

    @pytest.mark.parametrize(
        "bbox",
        [
            None,
            {"x0": 0.5, "y0": 0.4, "x1": 0.1, "y1": 0.1},
            {"x0": -1, "y0": 0, "x1": 1, "y1": 1},
            {"x0": "a"},
        ],
    )
    def test_an_unusable_region_produces_no_crop(self, bbox) -> None:
        assert ca.crop_region(self._png(), bbox) is None


class TestVerificationStatus:
    """The paper's derived verification state includes the criterion check."""

    def _row(self, *, awarded: int = 3, review_required: bool = False):
        return SimpleNamespace(
            question_id="26",
            awarded_marks=awarded,
            processing_state="MARKED",
            review_required=review_required,
        )

    def test_a_passed_criterion_counts_as_verified(self) -> None:
        result = verification_status.question_verification(
            self._row(),
            {
                "INTEGRITY": ("PASS", {}),
                "EVIDENCE": ("PASS", {}),
                ca.KIND: (ca.VERDICT_PASS, {}),
            },
            criterion_required=True,
        )

        assert ca.KIND in result.verified
        assert result.status == verification_status.STATUS_FULLY_VERIFIED

    def test_a_not_run_criterion_requires_review(self) -> None:
        result = verification_status.question_verification(
            self._row(),
            {
                "INTEGRITY": ("PASS", {}),
                "EVIDENCE": ("PASS", {}),
                ca.KIND: (ca.VERDICT_NOT_RUN, {}),
            },
            criterion_required=True,
        )

        assert ca.KIND in result.unverifiable
        assert result.status == verification_status.STATUS_REVIEW_REQUIRED

    def test_a_contradicted_criterion_fails_verification(self) -> None:
        result = verification_status.question_verification(
            self._row(),
            {
                "INTEGRITY": ("PASS", {}),
                "EVIDENCE": ("PASS", {}),
                ca.KIND: (ca.VERDICT_FAIL, {}),
            },
            criterion_required=True,
        )

        assert ca.KIND in result.contradicted
        assert result.status == verification_status.STATUS_VERIFICATION_FAILED

    def test_a_required_criterion_with_no_record_is_a_gap(self) -> None:
        result = verification_status.question_verification(
            self._row(),
            {"INTEGRITY": ("PASS", {}), "EVIDENCE": ("PASS", {})},
            criterion_required=True,
        )

        assert ca.KIND in result.missing
        assert result.status == verification_status.STATUS_PARTIALLY_VERIFIED

    def test_a_zero_keeps_its_page_reading_out_of_the_paper_state(self) -> None:
        # A missed-answer investigation stores a CRITERION record against a row
        # with no award.  It says something about the page, not about a mark, so
        # it cannot make the paper's verification fail.
        row = SimpleNamespace(
            question_id="37b",
            awarded_marks=0,
            processing_state="CONFIRMED_ZERO",
            review_required=True,
        )

        result = verification_status.question_verification(
            row,
            {"INTEGRITY": ("PASS", {}), ca.KIND: (ca.VERDICT_FAIL, {})},
            criterion_required=True,
        )

        assert ca.KIND not in result.contradicted
        assert result.status == verification_status.STATUS_REVIEW_REQUIRED

    def test_the_paper_state_is_never_full_while_a_criterion_is_missing(self) -> None:
        paper = verification_status.summarise(
            [self._row()],
            {"26": {"INTEGRITY": ("PASS", {}), "EVIDENCE": ("PASS", {})}},
            criterion_required=True,
        )

        assert paper.status != verification_status.STATUS_FULLY_VERIFIED


class TestMethodMarksAndAwkwardScripts:
    """The cases that are not a final answer in a tidy box."""

    def test_a_correct_method_with_a_wrong_result_fails_only_the_result(self) -> None:
        # M1 has no scheme answer (it is a method point); A1 states the result.
        result = parse(
            reply(
                entry(
                    reference="M1#1",
                    verdict="PASS",
                    observed="(x + 3)(x - 5)",
                    satisfied=True,
                ),
                entry(
                    reference="A1#2",
                    verdict="FAIL",
                    observed="x^2 - 2x + 15",
                    satisfied=False,
                ),
            ),
            references=["M1#1", "A1#2"],
            expected_by_reference={"A1#2": "x^2 - 2x - 15"},
        )

        assert result.verdict("M1#1").status == ca.VERDICT_PASS
        assert result.verdict("A1#2").status == ca.VERDICT_FAIL
        assert result.status == ca.VERDICT_FAIL

    def test_an_illegible_page_is_unverifiable_not_blank(self) -> None:
        result = parse(
            reply(
                entry(
                    verdict="UNVERIFIABLE",
                    observed="2x^2 + 2?x",
                    ambiguities=["the tens digit is unclear"],
                )
            )
        )

        assert result.verdicts[0].status == ca.VERDICT_UNVERIFIABLE
        assert result.verdicts[0].blank is False

    def test_an_answer_written_outside_the_cited_region_is_still_read(self) -> None:
        # The region is the marking pass's claim; the page is authoritative.  The
        # parser requires only that the page was supplied, never that the writing
        # is inside the box.
        result = parse(
            reply(entry(verdict="PASS", observed="x = 3", page=1)),
            supplied_pages=[1],
        )

        assert result.status == ca.VERDICT_PASS
        note = ca.region_note(1, {"x0": 0.0, "y0": 0.9, "x1": 0.2, "y1": 0.99})
        assert "authoritative" in note or "if the writing is elsewhere" in note

    def test_a_crossed_out_first_attempt_does_not_make_the_replacement_blank(self) -> None:
        payload = entry(verdict="PASS", observed="x = 3", satisfied=True)
        payload["explanation"] = "the first attempt is crossed out; x = 3 is written below it"

        result = parse(reply(payload))

        assert result.status == ca.VERDICT_PASS
        assert result.verdicts[0].blank is False

    def test_a_region_with_only_crossed_out_working_is_a_failure(self) -> None:
        result = parse(
            reply(
                entry(
                    verdict="FAIL",
                    blank=True,
                    satisfied=False,
                    explanation="only crossed-out printed marks, no answer",
                )
            )
        )

        assert result.status == ca.VERDICT_FAIL
        assert result.verdicts[0].blank is True

    def test_no_verdict_carries_a_mark(self) -> None:
        payload = entry(verdict="PASS", observed="x = 3")
        payload["awarded_marks"] = 5

        result = parse(reply(payload))
        described = result.describe()

        # A reply cannot pay itself: the stored verdict has no award field, and
        # the gate is the only thing that reads it.
        assert "awarded_marks" not in described["criteria"][0]


class TestStageConfiguration:
    """The stage is implemented, recorded, and off until validated."""

    def test_it_is_disabled_by_default(self) -> None:
        assert get_settings().marking.criterion_adjudication_enabled is False

    def test_the_prompt_is_a_separate_asset_from_the_blind_reader(self) -> None:
        assert ca.PROMPT_ID != "aetrix_v5_5_transcription"
        assert ca.PURPOSE != "transcription"

    def test_the_instructions_forbid_repairing_the_working(self) -> None:
        text = ca.instructions().lower()

        assert "never solve" in text
        assert "claim to test" in text
        assert "ambiguities" in text

    def test_the_task_states_the_claim_and_its_quote(self) -> None:
        claim = ca.CriterionClaim(
            reference="A1#1",
            code="A1",
            marks=1,
            description="A1 for the correct expression",
            awarded_marks=1,
            expected_answer="2x^2 + 29x",
            justification=("2x^2 - 29x",),
        )

        text = ca.task_text(
            question_id="26", answer_type="working", claims=[claim]
        )

        assert "A1#1" in text
        assert "2x^2 - 29x" in text
        assert "claims, not as facts" in text
