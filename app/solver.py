"""Exact rational linear algebra for the field-switching problem.

Domain model
------------
Every atomic metering **loop** has one daily net-electricity value ``x_l``
(an arbitrary rational/real number; reverse flow may make it negative).

A registered **field** (meter field received by the energy warehouse) is the
sum of the daily net values of the loops it contains::

    field_j = sum_{l in A_j} x_l          (A_j = field's loop set)

A daily-settlement **metric** (workshop daily closing indicator) has the same
shape with its own registered loop set ``B_m``::

    metric_m = sum_{l in B_m} x_l

Thus each field/metric is represented by a 0/1 incidence vector over the
ordered loop universe.  A replacement formula after stopping fields is a
linear combination of *still supplied* fields whose incidence vector equals
the metric's incidence vector.  Equality must hold for **arbitrary** loop
values, which is exactly equality of vectors over Q -- coefficients are
therefore computed with :class:`fractions.Fraction` (never float).

Earliest-start selection
------------------------
A formula can start computing only once every field it uses has arrived for
the settlement day.  All arrival/deadline clocks are UTC times-of-day on the
day after the business date, so the instant ordering is the ordering of
seconds-since-midnight.  The earliest computable moment of a formula is the
maximum arrival clock of its non-zero terms.

The required policy ("choose the group of fields that guarantees the earliest
start") is the minimax representation problem.  It is solved exactly by
scanning candidate fields in ascending arrival time (grouping equal clocks)
and taking the first prefix whose rational span contains the target vector:
that prefix's clock is the smallest achievable maximum arrival time.  A
deterministic Gauss-Jordan solution (column order = arrival, then field code)
then gives exact coefficients.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Iterable, Sequence

# A coefficient that is an integer is rendered without a denominator.
def exact_coefficient_string(value: Fraction) -> str:
    """Render a Fraction as an exact JSON-safe literal, e.g. ``-1`` or ``1/2``."""
    if value.denominator == 1:
        return str(value.numerator)
    return f"{value.numerator}/{value.denominator}"


def incidence_vector(loop_order: Sequence[str], contained: Iterable[str]) -> tuple[int, ...]:
    """Build the 0/1 incidence vector of a loop set over ``loop_order``."""
    members = set(contained)
    return tuple(1 if code in members else 0 for code in loop_order)


@dataclass(frozen=True)
class FieldVector:
    """A candidate supplied field with its incidence vector and arrival clock."""

    code: str
    vector: tuple[int, ...]
    arrival_seconds: int


@dataclass(frozen=True)
class Term:
    field_code: str
    coefficient: Fraction


@dataclass(frozen=True)
class Formula:
    """An exact representation of a metric as a combination of fields."""

    terms: tuple[Term, ...]
    #: Latest arrival clock (seconds after UTC midnight) among used fields.
    earliest_seconds: int

    def coefficients(self) -> dict[str, Fraction]:
        return {term.field_code: term.coefficient for term in self.terms}


def solve_linear(
    target: Sequence[int],
    columns: Sequence[tuple[str, Sequence[int]]],
) -> dict[str, Fraction] | None:
    """Solve ``A c = target`` over Q with Gauss-Jordan elimination.

    ``columns`` is an ordered list of ``(field_code, incidence_vector)`` and
    ``target`` is the metric incidence vector.  Returns a deterministic
    particular solution (free variables set to zero) mapping field code to
    its exact coefficient, with zero coefficients omitted.  Returns ``None``
    when the target is not in the rational span of the columns.
    """
    n_rows = len(target)
    n_cols = len(columns)
    if n_rows == 0:
        # No loops registered: every empty sum is 0; only the empty formula fits.
        return {}
    if any(len(vec) != n_rows for _, vec in columns):
        raise ValueError("all incidence vectors must share the target's loop dimension")

    # Augmented matrix with Fraction entries: coefficient block + RHS.
    mat: list[list[Fraction]] = [
        [Fraction(columns[c][1][r]) for c in range(n_cols)] + [Fraction(target[r])]
        for r in range(n_rows)
    ]

    pivot_row = 0
    pivot_cols: list[int] = []
    for col in range(n_cols):
        pivot = next((r for r in range(pivot_row, n_rows) if mat[r][col] != 0), None)
        if pivot is None:
            continue
        mat[pivot], mat[pivot_row] = mat[pivot_row], mat[pivot]
        pivot_value = mat[pivot_row][col]
        mat[pivot_row] = [entry / pivot_value for entry in mat[pivot_row]]
        for r in range(n_rows):
            if r != pivot_row and mat[r][col] != 0:
                factor = mat[r][col]
                mat[r] = [a - factor * b for a, b in zip(mat[r], mat[pivot_row])]
        pivot_cols.append(col)
        pivot_row += 1
        if pivot_row == n_rows:
            break

    # Rows with an all-zero coefficient part but non-zero RHS are inconsistent.
    for row in mat:
        if all(row[c] == 0 for c in range(n_cols)) and row[n_cols] != 0:
            return None

    # RREF: each pivot row r corresponds to pivot column pivot_cols[r].
    # Setting free variables to zero gives x[pivot_col] = RHS of its pivot row.
    solution: dict[str, Fraction] = {}
    for r, col in enumerate(pivot_cols):
        value = mat[r][n_cols]
        if value != 0:
            solution[columns[col][0]] = value
    return solution


def best_formula(
    target: Sequence[int],
    candidates: Sequence[FieldVector],
) -> Formula | None:
    """Find the exact representation with the smallest achievable max arrival.

    Scans arrival-time groups from earliest to latest.  The first prefix whose
    rational span contains ``target`` yields the minimax earliest-start time.
    The returned coefficients are an exact solution over that prefix.
    """
    if not candidates:
        return None

    ordered = sorted(candidates, key=lambda f: (f.arrival_seconds, f.code))
    prefix: list[FieldVector] = []
    index = 0
    while index < len(ordered):
        clock = ordered[index].arrival_seconds
        group: list[FieldVector] = []
        while index < len(ordered) and ordered[index].arrival_seconds == clock:
            group.append(ordered[index])
            prefix.append(ordered[index])
            index += 1

        solution = solve_linear(target, [(f.code, f.vector) for f in prefix])
        if solution is None:
            continue

        terms = tuple(
            Term(field_code=code, coefficient=coefficient)
            for code, coefficient in sorted(solution.items(), key=lambda item: item[0])
        )
        by_code = {f.code: f for f in prefix}
        earliest = max(
            by_code[term.field_code].arrival_seconds
            for term in terms
            if term.field_code in by_code
        )
        return Formula(terms=terms, earliest_seconds=earliest)

    return None


def evaluate_field_formula(
    coefficients: dict[str, Fraction],
    field_values: dict[str, Fraction],
) -> Fraction:
    """Compute ``sum c_j * field_value_j`` exactly."""
    total = Fraction(0)
    for code, coefficient in coefficients.items():
        total += coefficient * field_values.get(code, Fraction(0))
    return total


def caliber_from_loops(metric_loop_codes: Sequence[str], loop_values: dict[str, Fraction]) -> Fraction:
    """Original caliber: sum of the metric's contained loops' net energy."""
    return sum((loop_values.get(code, Fraction(0)) for code in metric_loop_codes), Fraction(0))
