"""Independent mathematical examination of an original question.

The marking scheme is a *reference to audit*, not an authority.  This module
solves the question from its own statement, before it is allowed to see the
scheme's expected answer, and only then compares the two.  The comparison is a
separate function (``audit_scheme_answer``) that takes the already-persisted
solution, so a caller cannot leak the expected answer into the solve step
without deliberately passing it — and the solve function's signature has no
parameter for it.

Nothing here calls a provider.  The engine is deterministic SymPy, so a
solution can be reproduced, audited and re-run without quota.  Where SymPy
cannot settle a problem the result is ``UNSUPPORTED`` or ``UNRESOLVED``, never a
guess: a manufactured answer would be worse than an honest escalation.

Two independence rules are enforced by construction:

* the solver receives a :class:`ProblemSpec` built from the question statement
  (operations, expressions, variables, interval) and nothing else;
* the scheme audit runs only on an :class:`IndependentSolution` that has already
  been produced and can be stored, and it never mutates that solution.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Any

import sympy

from .aetrix.verification import parse_expression

SOLVER_NAME = "aetrix.independent_math"
SOLVER_VERSION = "1.0.0"

STATUS_SOLVED = "SOLVED"
STATUS_UNSUPPORTED = "UNSUPPORTED"
STATUS_UNRESOLVED = "UNRESOLVED"
STATUS_FAILED = "FAILED"

VALIDATION_VALIDATED = "VALIDATED"
VALIDATION_UNVALIDATED = "UNVALIDATED"
VALIDATION_FAILED = "FAILED"

AUDIT_AGREES = "AGREES"
AUDIT_EQUIVALENT_FORM = "EQUIVALENT_FORM"
AUDIT_DISAGREES = "DISAGREES"
AUDIT_UNVERIFIABLE = "UNVERIFIABLE"

#: Differences below this are numerical noise, not a different answer.
TOLERANCE = 1e-9

#: Findings the scheme audit can raise.  A definite finding is evidence the
#: scheme's own answer is wrong; a possible one is a reason to look.
CODE_SCHEME_ANSWER_INCORRECT = "SCHEME_ANSWER_INCORRECT"
CODE_SCHEME_MISSING_ROOT = "SCHEME_MISSING_ROOT"
CODE_SCHEME_EXTRA_ROOT = "SCHEME_EXTRA_ROOT"
CODE_SCHEME_EQUIVALENT_FORM = "SCHEME_EQUIVALENT_FORM"
CODE_SCHEME_ANSWER_UNREADABLE = "SCHEME_ANSWER_UNREADABLE"
CODE_SCHEME_DOMAIN_MISSING = "SCHEME_DOMAIN_MISSING"


@dataclass(frozen=True, slots=True)
class ProblemSpec:
    """Everything the solver is given, and nothing about the scheme.

    A caller that extracts a structured problem from a question paper builds
    this.  The fields are explicit rather than parsed from prose because a
    mis-parsed question produces a confidently wrong independent solution, which
    is exactly the failure mode this module exists to prevent.
    """

    question_id: str
    operation: str
    expression: str = ""
    variable: str = "x"
    equations: tuple[str, ...] = ()
    variables: tuple[str, ...] = ()
    interval: tuple[str, float, float] | None = None
    substitutions: tuple[tuple[str, str], ...] = ()
    order: int = 1
    guess: float | None = None
    units: str | None = None
    source_pages: tuple[int, ...] = ()
    question_text: str = ""

    def assumptions(self) -> tuple[str, ...]:
        items: list[str] = [f"the variable is real: {self.variable}"]
        if self.expression and "/" in self.expression:
            items.append("the expression is defined wherever it is evaluated")
        if self.interval:
            items.append(
                f"the solution is sought on [{self.interval[1]}, {self.interval[2]}]"
            )
        return tuple(items)


@dataclass(frozen=True, slots=True)
class SolutionStep:
    description: str
    expression: str


@dataclass(frozen=True, slots=True)
class IndependentSolution:
    """A structured, auditable solution produced without the mark scheme."""

    question_id: str
    question_text: str
    operation: str
    topic: str | None
    status: str
    reason: str | None
    steps: tuple[SolutionStep, ...] = ()
    final_answer: str | None = None
    values: tuple[str, ...] = ()
    equivalent_forms: tuple[str, ...] = ()
    assumptions: tuple[str, ...] = ()
    domain_restrictions: tuple[str, ...] = ()
    units: str | None = None
    numeric_approximations: tuple[float, ...] = ()
    validation: str = VALIDATION_UNVALIDATED
    solver: str = SOLVER_NAME
    solver_version: str = SOLVER_VERSION
    uncertainties: tuple[str, ...] = ()
    source_pages: tuple[int, ...] = ()

    @property
    def solved(self) -> bool:
        return self.status == STATUS_SOLVED

    def record(self) -> dict[str, Any]:
        """The JSON-shaped record stored beside a correction for audit."""

        return {
            "question_id": self.question_id,
            "question_text": self.question_text,
            "operation": self.operation,
            "topic": self.topic,
            "status": self.status,
            "reason": self.reason,
            "steps": [
                {"description": step.description, "expression": step.expression}
                for step in self.steps
            ],
            "final_answer": self.final_answer,
            "values": list(self.values),
            "equivalent_forms": list(self.equivalent_forms),
            "assumptions": list(self.assumptions),
            "domain_restrictions": list(self.domain_restrictions),
            "units": self.units,
            "numeric_approximations": list(self.numeric_approximations),
            "validation": self.validation,
            "solver": self.solver,
            "solver_version": self.solver_version,
            "uncertainties": list(self.uncertainties),
            "source_pages": list(self.source_pages),
        }


@dataclass(frozen=True, slots=True)
class Discrepancy:
    code: str
    message: str
    severity: str


@dataclass(frozen=True, slots=True)
class SchemeAudit:
    status: str
    findings: tuple[Discrepancy, ...] = ()
    scheme_answer: str | None = None
    independent_answer: str | None = None

    @property
    def blocking(self) -> bool:
        return any(finding.severity == "DEFINITE_MISMATCH" for finding in self.findings)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def solution_from_record(payload: dict[str, Any] | None) -> IndependentSolution | None:
    """Rebuild a stored solution without solving anything.

    A cache is only as trustworthy as its identity check, and the identity lives
    in the examination layer.  This function adds the two checks that belong to
    the solver itself: the record must be structurally complete, and it must
    have been produced by *this* solver version.  A failure or an unsupported
    result is deliberately returned as a real solution object so the caller can
    reuse an honest "could not solve this" outcome for identical inputs; it is
    never turned into a pass.
    """

    if not payload:
        return None
    status = str(payload.get("status") or "").strip()
    if status not in {STATUS_SOLVED, STATUS_UNSUPPORTED, STATUS_UNRESOLVED}:
        # A technical failure is never reused: a crash is retried on the next
        # run instead of becoming permanent cached truth.
        return None
    if str(payload.get("solver_version") or "") != SOLVER_VERSION:
        return None
    if str(payload.get("operation") or "") == "":
        return None
    steps = tuple(
        SolutionStep(
            description=str(step.get("description") or ""),
            expression=str(step.get("expression") or ""),
        )
        for step in (payload.get("steps") or [])
        if isinstance(step, dict)
    )
    return IndependentSolution(
        question_id=str(payload.get("question_id") or ""),
        question_text=str(payload.get("question_text") or ""),
        operation=str(payload.get("operation") or ""),
        topic=payload.get("topic"),
        status=status,
        reason=payload.get("reason"),
        steps=steps,
        final_answer=payload.get("final_answer"),
        values=tuple(str(value) for value in (payload.get("values") or [])),
        equivalent_forms=tuple(
            str(value) for value in (payload.get("equivalent_forms") or [])
        ),
        assumptions=tuple(str(value) for value in (payload.get("assumptions") or [])),
        domain_restrictions=tuple(
            str(value) for value in (payload.get("domain_restrictions") or [])
        ),
        units=payload.get("units"),
        numeric_approximations=tuple(
            float(value)
            for value in (payload.get("numeric_approximations") or [])
            if isinstance(value, (int, float))
        ),
        validation=str(payload.get("validation") or VALIDATION_UNVALIDATED),
        solver=str(payload.get("solver") or SOLVER_NAME),
        solver_version=str(payload.get("solver_version") or SOLVER_VERSION),
        uncertainties=tuple(
            str(value) for value in (payload.get("uncertainties") or [])
        ),
        source_pages=tuple(
            int(page)
            for page in (payload.get("source_pages") or [])
            if isinstance(page, int)
        ),
    )


def _expression(text: str) -> sympy.Expr | None:
    value = (text or "").strip()
    if not value:
        return None
    return parse_expression(value)


def _symbol(name: str) -> sympy.Symbol | None:
    name = (name or "").strip()
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name or ""):
        return None
    # The parsed expressions use plain symbols, so the solver must name the same
    # object; a symbol carrying assumptions is a different symbol to SymPy and
    # would make ``solve`` report no roots for an equation full of unknowns.
    # ``real`` is an assumption of the examination, recorded on the solution.
    return sympy.Symbol(name)


def _equation(text: str) -> sympy.Eq | None:
    value = (text or "").strip()
    if not value:
        return None
    if "=" in value:
        left, right = value.split("=", 1)
        lhs, rhs = _expression(left), _expression(right)
        if lhs is None or rhs is None:
            return None
        return sympy.Eq(lhs, rhs)
    expression = _expression(value)
    return None if expression is None else sympy.Eq(expression, 0)


def _answer_parts(text: str) -> list[str]:
    """The individual answers in a scheme's answer cell.

    ``x = 2, x = -3``, ``2 or -3`` and ``±4`` are all ways a printed scheme
    states a solution set.  Splitting is deliberately conservative: only the
    separators a scheme actually prints are read, and a piece that does not
    parse makes the whole cell unreadable rather than silently smaller.
    """

    value = (text or "").strip()
    if not value:
        return []
    value = value.replace("\u00b1", "+").replace("\u2212", "-")
    pieces = re.split(r"\s*(?:,|;|\bor\b|\band\b)\s*", value)
    cleaned: list[str] = []
    for piece in pieces:
        item = piece.strip()
        if not item:
            continue
        if "=" in item:
            # ``x = 2`` and ``2 = x`` state the same answer.  Reading only the
            # right-hand side would turn the second form into a bare variable
            # and make a correct scheme look wrong.
            left, right = (part.strip() for part in item.split("=", 1))
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", left):
                item = right
            elif re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", right):
                item = left
            else:
                item = right
        # Only a value wrapped whole in brackets is padding; stripping every
        # bracket would turn ``sqrt(3)`` into ``sqrt(3``.
        if len(item) > 2 and item.startswith("(") and item.endswith(")"):
            item = item[1:-1].strip()
        cleaned.append(item)
    return cleaned


# ---------------------------------------------------------------------------
# Domain and validation helpers
# ---------------------------------------------------------------------------


def _domain_restrictions(expression: sympy.Expr, symbol: sympy.Symbol) -> tuple[str, ...]:
    """Values excluded by the expression's own structure."""

    restrictions: list[str] = []
    try:
        denominator = sympy.denom(sympy.together(expression))
        if denominator != 1:
            for root in sympy.solve(sympy.Eq(denominator, 0), symbol):
                restrictions.append(f"{symbol} \u2260 {sympy.sstr(root)}")
    except Exception:
        pass
    try:
        for log in expression.atoms(sympy.log):
            argument = log.args[0]
            for bound in sympy.solve(sympy.Eq(argument, 0), symbol):
                restrictions.append(f"the logarithm requires {symbol} > {sympy.sstr(bound)}")
    except Exception:
        pass
    return tuple(dict.fromkeys(restrictions))


def _residual(equation: sympy.Eq, symbol: sympy.Symbol, value: sympy.Expr) -> float | None:
    try:
        residual = sympy.simplify(
            equation.lhs.subs(symbol, value) - equation.rhs.subs(symbol, value)
        )
        if residual == 0:
            return 0.0
        return abs(float(complex(residual)))
    except Exception:
        return None


def _validate_roots(
    equation: sympy.Eq, symbol: sympy.Symbol, roots: Iterable[sympy.Expr]
) -> tuple[list[sympy.Expr], list[sympy.Expr], tuple[str, ...]]:
    """Split roots into valid and extraneous, with the reason for each removal."""

    valid: list[sympy.Expr] = []
    extraneous: list[sympy.Expr] = []
    reasons: list[str] = []
    for root in roots:
        try:
            if root.has(sympy.zoo, sympy.nan, sympy.oo, -sympy.oo):
                extraneous.append(root)
                reasons.append(f"{sympy.sstr(root)} is not a finite value")
                continue
        except Exception:
            pass
        residual = _residual(equation, symbol, root)
        if residual is None:
            # Cannot prove it wrong, so it is kept and the uncertainty recorded.
            valid.append(root)
            reasons.append(f"{sympy.sstr(root)} could not be checked by substitution")
            continue
        if residual <= TOLERANCE:
            valid.append(root)
        else:
            extraneous.append(root)
            reasons.append(f"{sympy.sstr(root)} does not satisfy the original equation")
    return valid, extraneous, tuple(reasons)


def _numeric(value: sympy.Expr) -> float | None:
    try:
        number = complex(sympy.N(value, 15))
    except Exception:
        return None
    if abs(number.imag) > 1e-12:
        return None
    if not math.isfinite(number.real):
        return None
    return float(number.real)


def _sort_key(value: sympy.Expr) -> tuple[float, str]:
    number = _numeric(value)
    return (number if number is not None else 0.0, sympy.sstr(value))


def _format_solutions(symbol: sympy.Symbol, values: list[sympy.Expr]) -> str:
    ordered = sorted(values, key=_sort_key)
    return ", ".join(f"{symbol} = {sympy.sstr(value)}" for value in ordered)


def _solution(
    spec: ProblemSpec,
    *,
    status: str,
    reason: str | None = None,
    steps: Iterable[SolutionStep] = (),
    values: Iterable[sympy.Expr] = (),
    final_answer: str | None = None,
    equivalents: Iterable[str] = (),
    topic: str | None = None,
    validation: str = VALIDATION_UNVALIDATED,
    uncertainties: Iterable[str] = (),
    domain: Iterable[str] = (),
) -> IndependentSolution:
    value_list = list(values)
    numbers = tuple(n for n in (_numeric(value) for value in value_list) if n is not None)
    return IndependentSolution(
        question_id=spec.question_id,
        question_text=spec.question_text,
        operation=spec.operation,
        topic=topic,
        status=status,
        reason=reason,
        steps=tuple(steps),
        final_answer=final_answer,
        values=tuple(sympy.sstr(value) for value in value_list),
        equivalent_forms=tuple(equivalents),
        assumptions=spec.assumptions(),
        domain_restrictions=tuple(domain),
        units=spec.units,
        numeric_approximations=numbers,
        validation=validation,
        uncertainties=tuple(uncertainties),
        source_pages=spec.source_pages,
    )


# ---------------------------------------------------------------------------
# Solvers
# ---------------------------------------------------------------------------


def _solve_single(spec: ProblemSpec) -> IndependentSolution:
    symbol = _symbol(spec.variable)
    if symbol is None:
        return _solution(spec, status=STATUS_UNSUPPORTED, reason="no variable to solve for")
    equation = _equation(spec.expression)
    if equation is None:
        return _solution(
            spec,
            status=STATUS_UNSUPPORTED,
            reason=f"{spec.expression!r} cannot be read as an equation",
            topic="algebra",
        )
    try:
        roots = sympy.solve(equation, symbol)
    except NotImplementedError:
        return _solution(
            spec,
            status=STATUS_UNSUPPORTED,
            reason="this equation is beyond the deterministic solver",
            topic="algebra",
        )
    except Exception as error:  # a solver crash is not an answer
        return _solution(
            spec,
            status=STATUS_UNRESOLVED,
            reason=f"the solver failed: {error}",
            topic="algebra",
        )
    roots = [root for root in roots if isinstance(root, sympy.Expr)]
    if not roots:
        return _solution(
            spec,
            status=STATUS_SOLVED,
            topic="algebra",
            reason="the equation has no real solution in this form",
            steps=[SolutionStep("Solve the equation for the variable", sympy.sstr(equation))],
            final_answer="no solution",
            validation=VALIDATION_VALIDATED,
        )
    valid, _extraneous, notes = _validate_roots(equation, symbol, roots)
    domain = _domain_restrictions(equation.lhs - equation.rhs, symbol)
    if not valid:
        return _solution(
            spec,
            status=STATUS_UNRESOLVED,
            topic="algebra",
            reason="every root failed substitution back into the equation",
            uncertainties=notes,
            domain=domain,
        )
    equivalents = [sympy.sstr(sympy.nsimplify(value)) for value in valid]
    return _solution(
        spec,
        status=STATUS_SOLVED,
        topic="algebra",
        steps=[
            SolutionStep("Read the equation from the question", sympy.sstr(equation)),
            SolutionStep("Solve for the variable", _format_solutions(symbol, valid)),
            SolutionStep("Substitute each root back to check it", "residual \u2264 tolerance"),
        ],
        values=valid,
        final_answer=_format_solutions(symbol, valid),
        equivalents=equivalents,
        validation=VALIDATION_VALIDATED,
        uncertainties=notes,
        domain=domain,
    )


def _solve_simultaneous(spec: ProblemSpec) -> IndependentSolution:
    names = spec.variables or (spec.variable,)
    symbols = [_symbol(name) for name in names]
    if any(symbol is None for symbol in symbols):
        return _solution(spec, status=STATUS_UNSUPPORTED, reason="a variable name is invalid")
    equations = [_equation(text) for text in spec.equations]
    if not equations or any(equation is None for equation in equations):
        return _solution(
            spec,
            status=STATUS_UNSUPPORTED,
            reason="the equations could not all be read",
            topic="algebra",
        )
    try:
        solutions = sympy.solve(equations, symbols, dict=True)
    except Exception as error:
        return _solution(
            spec, status=STATUS_UNRESOLVED, reason=f"the solver failed: {error}", topic="algebra"
        )
    if not solutions:
        return _solution(
            spec,
            status=STATUS_SOLVED,
            topic="algebra",
            reason="no simultaneous solution exists",
            final_answer="no solution",
            validation=VALIDATION_VALIDATED,
        )
    if len(solutions) > 1:
        return _solution(
            spec,
            status=STATUS_UNRESOLVED,
            topic="algebra",
            reason="the system has more than one solution set, which needs interpretation",
            uncertainties=("multiple solution sets",),
        )
    assignment = solutions[0]
    if any(symbol not in assignment for symbol in symbols):
        return _solution(
            spec,
            status=STATUS_UNRESOLVED,
            topic="algebra",
            reason="the solver did not determine every variable",
        )
    parts = [f"{symbol} = {sympy.sstr(assignment[symbol])}" for symbol in symbols]
    numbers = [assignment[symbol] for symbol in symbols]
    return _solution(
        spec,
        status=STATUS_SOLVED,
        topic="algebra",
        steps=[
            SolutionStep("Solve the system", "; ".join(sympy.sstr(eq) for eq in equations)),
            SolutionStep("State the simultaneous solution", ", ".join(parts)),
        ],
        values=numbers,
        final_answer=", ".join(parts),
        validation=VALIDATION_VALIDATED,
    )


def _differentiate(spec: ProblemSpec) -> IndependentSolution:
    symbol = _symbol(spec.variable)
    expression = _expression(spec.expression)
    if symbol is None or expression is None:
        return _solution(
            spec,
            status=STATUS_UNSUPPORTED,
            reason="the expression cannot be read",
            topic="calculus",
        )
    try:
        derivative = sympy.diff(expression, symbol, int(spec.order))
        simplified = sympy.simplify(derivative)
    except Exception as error:
        return _solution(
            spec, status=STATUS_UNRESOLVED, reason=f"the solver failed: {error}", topic="calculus"
        )
    return _solution(
        spec,
        status=STATUS_SOLVED,
        topic="calculus",
        steps=[
            SolutionStep("Differentiate the expression", sympy.sstr(expression)),
            SolutionStep("Simplify the derivative", sympy.sstr(simplified)),
        ],
        values=(simplified,),
        final_answer=sympy.sstr(simplified),
        equivalents=(sympy.sstr(derivative),),
        validation=VALIDATION_VALIDATED,
    )


def _integrate(spec: ProblemSpec) -> IndependentSolution:
    symbol = _symbol(spec.variable)
    expression = _expression(spec.expression)
    if symbol is None or expression is None:
        return _solution(
            spec,
            status=STATUS_UNSUPPORTED,
            reason="the expression cannot be read",
            topic="calculus",
        )
    try:
        if spec.interval is not None:
            _name, lower, upper = spec.interval
            value = sympy.integrate(expression, (symbol, lower, upper))
            steps = [
                SolutionStep("Integrate over the stated interval", sympy.sstr(expression)),
                SolutionStep(f"Evaluate between {lower} and {upper}", sympy.sstr(value)),
            ]
        else:
            value = sympy.integrate(expression, symbol)
            steps = [
                SolutionStep("Integrate the expression", sympy.sstr(expression)),
                SolutionStep("State the indefinite integral", sympy.sstr(value)),
            ]
    except Exception as error:
        return _solution(
            spec, status=STATUS_UNRESOLVED, reason=f"the solver failed: {error}", topic="calculus"
        )
    return _solution(
        spec,
        status=STATUS_SOLVED,
        topic="calculus",
        steps=steps,
        values=(value,),
        final_answer=sympy.sstr(value),
        validation=VALIDATION_VALIDATED,
    )


def _transform(spec: ProblemSpec, operation: Callable[[sympy.Expr], sympy.Expr], topic: str):
    expression = _expression(spec.expression)
    if expression is None:
        return _solution(
            spec, status=STATUS_UNSUPPORTED, reason="the expression cannot be read", topic=topic
        )
    try:
        value = sympy.simplify(operation(expression))
    except Exception as error:
        return _solution(
            spec, status=STATUS_UNRESOLVED, reason=f"the solver failed: {error}", topic=topic
        )
    try:
        same = sympy.simplify(value - expression) == 0
    except Exception:
        same = False
    if not same:
        return _solution(
            spec,
            status=STATUS_UNRESOLVED,
            topic=topic,
            reason="the transformed expression could not be proven equal to the original",
        )
    return _solution(
        spec,
        status=STATUS_SOLVED,
        topic=topic,
        steps=[
            SolutionStep(f"Apply {spec.operation}", sympy.sstr(expression)),
            SolutionStep("State the result", sympy.sstr(value)),
        ],
        values=(value,),
        final_answer=sympy.sstr(value),
        validation=VALIDATION_VALIDATED,
    )


def _evaluate(spec: ProblemSpec) -> IndependentSolution:
    expression = _expression(spec.expression)
    if expression is None:
        return _solution(
            spec, status=STATUS_UNSUPPORTED, reason="the expression cannot be read", topic="algebra"
        )
    substitutions: dict[sympy.Symbol, sympy.Expr] = {}
    for name, raw in spec.substitutions:
        symbol = _symbol(name)
        value = _expression(raw)
        if symbol is None or value is None:
            return _solution(
                spec,
                status=STATUS_UNSUPPORTED,
                reason=f"the substitution {name} = {raw} cannot be read",
                topic="algebra",
            )
        substitutions[symbol] = value
    try:
        value = sympy.simplify(expression.subs(substitutions))
    except Exception as error:
        return _solution(
            spec, status=STATUS_UNRESOLVED, reason=f"the solver failed: {error}", topic="algebra"
        )
    return _solution(
        spec,
        status=STATUS_SOLVED,
        topic="algebra",
        steps=[
            SolutionStep("Substitute the given values", sympy.sstr(expression)),
            SolutionStep("Evaluate", sympy.sstr(value)),
        ],
        values=(value,),
        final_answer=sympy.sstr(value),
        equivalents=(sympy.sstr(sympy.N(value, 12)),) if value.is_number else (),
        validation=VALIDATION_VALIDATED,
    )


def _trig_solve(spec: ProblemSpec) -> IndependentSolution:
    symbol = _symbol(spec.variable)
    equation = _equation(spec.expression)
    if symbol is None or equation is None:
        return _solution(
            spec,
            status=STATUS_UNSUPPORTED,
            reason="the trigonometric equation cannot be read",
            topic="trigonometry",
        )
    if spec.interval is None:
        return _solution(
            spec,
            status=STATUS_UNSUPPORTED,
            topic="trigonometry",
            reason="a trigonometric equation needs a stated interval to enumerate its solutions",
        )
    _name, lower, upper = spec.interval
    try:
        solution_set = sympy.solveset(
            equation, symbol, domain=sympy.Interval(lower, upper)
        )
    except Exception as error:
        return _solution(
            spec,
            status=STATUS_UNRESOLVED,
            reason=f"the solver failed: {error}",
            topic="trigonometry",
        )
    if isinstance(solution_set, sympy.FiniteSet):
        values = sorted(list(solution_set), key=_sort_key)
    elif isinstance(solution_set, sympy.ConditionSet):
        return _solution(
            spec,
            status=STATUS_UNSUPPORTED,
            topic="trigonometry",
            reason="the solution set could not be enumerated on this interval",
        )
    else:
        return _solution(
            spec,
            status=STATUS_UNRESOLVED,
            topic="trigonometry",
            reason=f"the solution set is not finite on the interval ({solution_set})",
        )
    if not values:
        return _solution(
            spec,
            status=STATUS_SOLVED,
            topic="trigonometry",
            reason="no solution lies inside the stated interval",
            final_answer="no solution",
            validation=VALIDATION_VALIDATED,
        )
    return _solution(
        spec,
        status=STATUS_SOLVED,
        topic="trigonometry",
        steps=[
            SolutionStep("Solve on the stated interval", sympy.sstr(equation)),
            SolutionStep(
                "Enumerate every solution in the interval", _format_solutions(symbol, values)
            ),
        ],
        values=values,
        final_answer=_format_solutions(symbol, values),
        equivalents=tuple(sympy.sstr(sympy.N(value, 12)) for value in values),
        validation=VALIDATION_VALIDATED,
    )


def _numeric_solve(spec: ProblemSpec) -> IndependentSolution:
    symbol = _symbol(spec.variable)
    expression = _expression(spec.expression)
    if symbol is None or expression is None or spec.guess is None:
        return _solution(
            spec,
            status=STATUS_UNSUPPORTED,
            reason="a numerical solution needs an expression and a starting guess",
            topic="numerical",
        )
    try:
        value = sympy.nsolve(expression, symbol, spec.guess)
        number = _numeric(value)
        if number is None:
            raise ValueError("the solution is not a finite real number")
    except Exception as error:
        return _solution(
            spec, status=STATUS_UNRESOLVED, reason=f"the solver failed: {error}", topic="numerical"
        )
    residual = abs(complex(expression.subs(symbol, value)))
    validation = VALIDATION_VALIDATED if residual <= 1e-6 else VALIDATION_UNVALIDATED
    return _solution(
        spec,
        status=STATUS_SOLVED,
        topic="numerical",
        steps=[
            SolutionStep("Solve numerically from the starting guess", sympy.sstr(expression)),
            SolutionStep("State the approximate root", sympy.sstr(value)),
        ],
        values=(value,),
        final_answer=sympy.sstr(value),
        equivalents=(f"{number:.10g}",),
        validation=validation,
        uncertainties=() if validation == VALIDATION_VALIDATED else ("residual above tolerance",),
    )


#: The capability registry.  Each operation names the topic it belongs to and
#: the handler that implements it; an operation not listed is unsupported, which
#: is an explicit outcome rather than a silent fallback.
CAPABILITIES: dict[str, tuple[str, Callable[[ProblemSpec], IndependentSolution]]] = {
    "solve": ("algebra", _solve_single),
    "linear": ("algebra", _solve_single),
    "quadratic": ("algebra", _solve_single),
    "simultaneous": ("algebra", _solve_simultaneous),
    "differentiate": ("calculus", _differentiate),
    "integrate": ("calculus", _integrate),
    "simplify": ("algebra", lambda spec: _transform(spec, sympy.simplify, "algebra")),
    "expand": ("algebra", lambda spec: _transform(spec, sympy.expand, "algebra")),
    "factor": ("algebra", lambda spec: _transform(spec, sympy.factor, "algebra")),
    "evaluate": ("algebra", _evaluate),
    "trig_solve": ("trigonometry", _trig_solve),
    "numeric_solve": ("numerical", _numeric_solve),
}


def solve(spec: ProblemSpec) -> IndependentSolution:
    """Solve one structured problem.  The scheme is not an input."""

    entry = CAPABILITIES.get(spec.operation.strip().lower())
    if entry is None:
        return _solution(
            spec,
            status=STATUS_UNSUPPORTED,
            reason=f"operation {spec.operation!r} is not in the solver capability registry",
        )
    topic, handler = entry
    try:
        solution = handler(spec)
    except Exception as error:  # a handler crash is a technical failure, not an answer
        return _solution(
            spec, status=STATUS_FAILED, reason=f"internal solver error: {error}", topic=topic
        )
    if solution.topic is None:
        return replace(solution, topic=topic)
    return solution


# ---------------------------------------------------------------------------
# Scheme audit — runs only after the solution exists
# ---------------------------------------------------------------------------


def _equivalent(left: sympy.Expr, right: sympy.Expr) -> bool:
    try:
        difference = sympy.simplify(left - right)
        if difference == 0:
            return True
        if difference.is_number:
            return bool(abs(complex(difference)) < 1e-9)
    except Exception:
        pass
    left_number, right_number = _numeric(left), _numeric(right)
    if left_number is None or right_number is None:
        return False
    return abs(left_number - right_number) <= max(TOLERANCE, 1e-9 * max(1.0, abs(right_number)))


def audit_scheme_answer(
    solution: IndependentSolution,
    expected_answer: str | None,
    *,
    expected_criterion: str | None = None,
) -> SchemeAudit:
    """Compare a persisted independent solution with the scheme's answer.

    This is the only function that is allowed to see the scheme's expected
    answer.  It never rewrites the scheme and never rewrites the solution; a
    disagreement is recorded as a finding a person can review.
    """

    if not solution.solved or not solution.values:
        return SchemeAudit(
            status=AUDIT_UNVERIFIABLE,
            findings=(
                Discrepancy(
                    CODE_SCHEME_ANSWER_UNREADABLE,
                    "No independent solution was produced, so the scheme's answer "
                    "cannot be audited mathematically.",
                    "POSSIBLE_MISMATCH",
                ),
            ),
            scheme_answer=expected_answer,
            independent_answer=solution.final_answer,
        )
    parts = _answer_parts(expected_answer or "")
    if not parts:
        return SchemeAudit(
            status=AUDIT_UNVERIFIABLE,
            findings=(
                Discrepancy(
                    CODE_SCHEME_ANSWER_UNREADABLE,
                    "The scheme states no answer this build can read, so its "
                    "correctness cannot be audited.",
                    "POSSIBLE_MISMATCH",
                ),
            ),
            scheme_answer=expected_answer,
            independent_answer=solution.final_answer,
        )
    expected_values: list[sympy.Expr] = []
    for part in parts:
        parsed = _expression(part)
        if parsed is None:
            return SchemeAudit(
                status=AUDIT_UNVERIFIABLE,
                findings=(
                    Discrepancy(
                        CODE_SCHEME_ANSWER_UNREADABLE,
                        f"The scheme's answer {expected_answer!r} contains "
                        f"{part!r}, which this build cannot read as mathematics.",
                        "POSSIBLE_MISMATCH",
                    ),
                ),
                scheme_answer=expected_answer,
                independent_answer=solution.final_answer,
            )
        # ``banana`` parses as a SymPy symbol, but a scheme cell that is one
        # bare unknown name is not a value this build can compare.  Treating it
        # as a number would report a *definite* contradiction and withhold a
        # correct award; it is an unreadable cell, so the audit is unavailable.
        if parsed.is_Symbol:
            return SchemeAudit(
                status=AUDIT_UNVERIFIABLE,
                findings=(
                    Discrepancy(
                        CODE_SCHEME_ANSWER_UNREADABLE,
                        f"The scheme's answer {expected_answer!r} states only the "
                        f"symbol {part!r}, which is not a value this build can "
                        "compare against the independent solution.",
                        "POSSIBLE_MISMATCH",
                    ),
                ),
                scheme_answer=expected_answer,
                independent_answer=solution.final_answer,
            )
        expected_values.append(parsed)
    independent_values = [
        value for value in (_expression(item) for item in solution.values) if value
    ]

    matched_expected: set[int] = set()
    missing: list[str] = []
    for value in independent_values:
        for index, expected in enumerate(expected_values):
            if index in matched_expected:
                continue
            if _equivalent(value, expected):
                matched_expected.add(index)
                break
        else:
            missing.append(sympy.sstr(value))
    extra = [
        sympy.sstr(expected)
        for index, expected in enumerate(expected_values)
        if index not in matched_expected
    ]

    findings: list[Discrepancy] = []
    if missing:
        findings.append(
            Discrepancy(
                CODE_SCHEME_MISSING_ROOT,
                "The independent solution proves a valid answer the scheme does not "
                f"state: {', '.join(missing)}."
                + (f" (criterion {expected_criterion})" if expected_criterion else ""),
                "DEFINITE_MISMATCH",
            )
        )
    if extra:
        findings.append(
            Discrepancy(
                CODE_SCHEME_EXTRA_ROOT,
                "The scheme states an answer the independent solution does not "
                f"support: {', '.join(extra)}."
                + (f" (criterion {expected_criterion})" if expected_criterion else ""),
                "DEFINITE_MISMATCH",
            )
        )
    if missing or extra:
        status = AUDIT_DISAGREES
        findings.append(
            Discrepancy(
                CODE_SCHEME_ANSWER_INCORRECT,
                "The scheme's stated answer and the independent solution disagree; the "
                "mark scheme must not be treated as authoritative for this question "
                "until a person decides.",
                "DEFINITE_MISMATCH",
            )
        )
    else:
        same_text = [sympy.sstr(value) for value in expected_values]
        if same_text == list(solution.values):
            status = AUDIT_AGREES
        else:
            status = AUDIT_EQUIVALENT_FORM
            findings.append(
                Discrepancy(
                    CODE_SCHEME_EQUIVALENT_FORM,
                    "The scheme's answer and the independent solution are "
                    "mathematically equal but written differently; both forms are valid.",
                    "VERIFIED",
                )
            )
    return SchemeAudit(
        status=status,
        findings=tuple(findings),
        scheme_answer=expected_answer,
        independent_answer=solution.final_answer,
    )


__all__ = [
    "AUDIT_AGREES",
    "AUDIT_DISAGREES",
    "AUDIT_EQUIVALENT_FORM",
    "AUDIT_UNVERIFIABLE",
    "CAPABILITIES",
    "CODE_SCHEME_ANSWER_INCORRECT",
    "CODE_SCHEME_ANSWER_UNREADABLE",
    "CODE_SCHEME_EQUIVALENT_FORM",
    "CODE_SCHEME_EXTRA_ROOT",
    "CODE_SCHEME_MISSING_ROOT",
    "IndependentSolution",
    "ProblemSpec",
    "SchemeAudit",
    "SolutionStep",
    "audit_scheme_answer",
    "solve",
]
