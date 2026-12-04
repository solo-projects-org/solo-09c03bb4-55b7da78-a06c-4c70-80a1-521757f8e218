"""Unit tests for the exact rational minimax formula solver."""

from __future__ import annotations

import random
from fractions import Fraction

from app.solver import FieldVector, best_formula, exact_coefficient_string, solve_linear


def _identity_holds(target, candidates, formula, rng, loops=6, iterations=300):
    """Check Σ c_j * (sum of field loops) == target loop sum for random x."""
    order = list(range(loops))
    vec_by_code = {f.code: f.vector for f in candidates}
    for _ in range(iterations):
        values = [Fraction(rng.randint(-99, 99)) for _ in order]
        field_values = {
            code: sum((Fraction(v) for v, bit in zip(values, vec) if bit), Fraction(0))
            for code, vec in vec_by_code.items()
        }
        lhs = sum(
            (term.coefficient * field_values[term.field_code] for term in formula.terms),
            Fraction(0),
        )
        rhs = sum((Fraction(v) for v, bit in zip(values, target) if bit), Fraction(0))
        assert lhs == rhs


def test_solve_exact_integer_combination():
    # target {L2} = A {L1,L2} - B {L1}
    columns = [("A", (1, 1)), ("B", (1, 0))]
    sol = solve_linear((0, 1), columns)
    assert sol == {"A": Fraction(1), "B": Fraction(-1)}


def test_solve_returns_none_outside_span():
    columns = [("A", (1, 0, 0)), ("B", (0, 1, 0))]
    assert solve_linear((0, 0, 1), columns) is None


def test_rational_coefficients_are_exact_halves_and_minimax():
    # X={a,b} @01:00, Y={a,c} @02:00, Z={b,c} @03:00; target={a,b,c}
    candidates = [
        FieldVector("X", (1, 1, 0), 3600),
        FieldVector("Y", (1, 0, 1), 7200),
        FieldVector("Z", (0, 1, 1), 10800),
    ]
    formula = best_formula((1, 1, 1), candidates)
    assert formula is not None
    coef = {t.field_code: t.coefficient for t in formula.terms}
    assert coef == {"X": Fraction(1, 2), "Y": Fraction(1, 2), "Z": Fraction(1, 2)}
    assert formula.earliest_seconds == 10800
    assert exact_coefficient_string(Fraction(1, 2)) == "1/2"
    _identity_holds((1, 1, 1), candidates, formula, random.Random(1), loops=3)


def test_minimax_picks_early_prefix_over_late_single_field():
    # Early fields E1={L1,L2}@01:00 + E2={L3}@01:10 cover target {L1,L2,L3};
    # late LATE={L1,L2,L3}@05:00 also matches. Earliest must be 01:10.
    candidates = [
        FieldVector("E1", (1, 1, 0), 3600),
        FieldVector("E2", (0, 0, 1), 4200),
        FieldVector("LATE", (1, 1, 1), 18000),
    ]
    formula = best_formula((1, 1, 1), candidates)
    assert formula is not None
    assert formula.earliest_seconds == 4200
    assert {t.field_code for t in formula.terms} == {"E1", "E2"}
    _identity_holds((1, 1, 1), candidates, formula, random.Random(2), loops=3)


def test_minimax_threshold_late_overlap_cancellation():
    # Two disjoint early block meters EA={a1,a2}@01:00, EB={b1,b2}@02:00;
    # late overlap TIE={a2,b2}@03:00. Target {a1,b1} needs EA+EB-TIE.
    candidates = [
        FieldVector("EA", (1, 1, 0, 0), 3600),
        FieldVector("EB", (0, 0, 1, 1), 7200),
        FieldVector("TIE", (0, 1, 0, 1), 10800),
    ]
    target = (1, 0, 1, 0)
    formula = best_formula(target, candidates)
    assert formula is not None
    coef = {t.field_code: t.coefficient for t in formula.terms}
    assert coef == {"EA": Fraction(1), "EB": Fraction(1), "TIE": Fraction(-1)}
    assert formula.earliest_seconds == 10800
    _identity_holds(target, candidates, formula, random.Random(3), loops=4)


def test_best_formula_none_for_empty_candidates():
    assert best_formula((1,), []) is None


def test_formula_identity_on_random_negative_values_demo_shape():
    """The demo M-BAL formula F01+F03+F05-F10 must equal {C01,C04,C07}."""
    # loop order C01..C10
    def vec(members):
        return tuple(1 if f"C{i:02d}" in members else 0 for i in range(1, 11))

    candidates = [
        FieldVector("F01", vec({"C01", "C02"}), 3600),
        FieldVector("F03", vec({"C04", "C05"}), 4800),
        FieldVector("F05", vec({"C07", "C08"}), 6000),
        FieldVector("F10", vec({"C02", "C05", "C08"}), 12000),
    ]
    target = vec({"C01", "C04", "C07"})
    formula = best_formula(target, candidates)
    assert formula is not None
    coef = {t.field_code: t.coefficient for t in formula.terms}
    assert coef == {"F01": Fraction(1), "F03": Fraction(1), "F05": Fraction(1), "F10": Fraction(-1)}
    _identity_holds(target, candidates, formula, random.Random(4), loops=10, iterations=500)
