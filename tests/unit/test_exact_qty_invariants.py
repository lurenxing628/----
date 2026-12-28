"""Property-based invariants and structural guards for ExactQty and accumulate_arrival_day."""

from __future__ import annotations

import ast
import math
import random
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from core.models.exact_qty import DEN_MAX, MICRO_MAX, MICRO_SCALE, ExactQty
from core.services.material.stage_availability import MaterialReadiness, MaterialRelease
from core.shared.stored_dates import accumulate_arrival_day

_EXACT_QTY_PATH = Path(__file__).resolve().parents[2] / "core" / "models" / "exact_qty.py"
_STORED_DATES_PATH = Path(__file__).resolve().parents[2] / "core" / "shared" / "stored_dates.py"


def _assert_canonical(q: ExactQty) -> None:
    assert type(q.micro) is int and q.micro >= 0
    assert type(q.den) is int and q.den >= 1
    assert type(q.rem) is int and 0 <= q.rem < q.den
    assert math.gcd(q.rem, q.den) == 1
    assert q.rem > 0 or q.den == 1


def _sample_exact_qty(rng: random.Random) -> ExactQty:
    kind = rng.randrange(6)
    if kind == 0:
        return ExactQty.ZERO
    if kind == 1:
        # Sub-micro rational (micro == 0, rem > 0)
        den = rng.choice([2, 3, 5, 7, 10, 11, 13, 17, 100, 997])
        rem = rng.randrange(1, den)
        f = Fraction(rem, den)
        return ExactQty(0, f.numerator, f.denominator)
    if kind == 2:
        # Same micro bucket with varying fractional parts to stress cross-multiplication ordering
        micro = rng.choice([0, 1, 333_333, 999_999, 1_000_000])
        den = rng.randint(1, 29)
        rem = rng.randrange(0, den)
        f = Fraction(rem, den)
        return ExactQty(micro, f.numerator, f.denominator)
    if kind == 3:
        # Near storable boundary
        micro = MICRO_MAX - rng.randint(1, 50)
        den = rng.choice([1, 2, 3, 7, DEN_MAX])
        rem = 0 if den == 1 else rng.randrange(1, min(den, 100))
        f = Fraction(rem, den)
        return ExactQty(micro, f.numerator, f.denominator)
    if kind == 4:
        # Plain decimal up to 6 places
        return ExactQty(rng.randint(0, 50_000_000))
    # General rational
    num = rng.randint(0, 10_000_000)
    den = rng.choice([1, 2, 3, 4, 6, 7, 11, 13, 17, 175, 10_000_000])
    return ExactQty(num * MICRO_SCALE).scale_ratio(1, den)


def test_total_order_axioms_and_lexicographic_counterexamples_fuzz() -> None:
    # Explicit counterexamples that dataclass(order=True) gets backwards:
    assert ExactQty(0, 1, 2) > ExactQty(0, 2, 5)
    assert not (ExactQty(0, 1, 2) < ExactQty(0, 2, 5))
    assert ExactQty(0, 1, 3) < ExactQty(0, 1, 2)
    assert ExactQty(333_333, 1, 3) > ExactQty(333_333, 0, 1)

    rng = random.Random(20261227)
    samples = [_sample_exact_qty(rng) for _ in range(500)]
    assert len(samples) == 500

    for q in samples:
        _assert_canonical(q)
        assert q.frac == Fraction(q.micro * q.den + q.rem, q.den * MICRO_SCALE)
        assert q.scale_ratio(0, 7) == ExactQty.ZERO
        assert q.scale_ratio(5, 5) == q

    sorted_direct = sorted(samples)
    sorted_by_frac = sorted(samples, key=lambda q: q.frac)
    assert sorted_direct == sorted_by_frac

    pair_checks = 0
    for idx in range(len(samples)):
        a = samples[idx]
        b = samples[(idx * 73 + 19) % len(samples)]
        af, bf = a.frac, b.frac
        assert (a < b) == (af < bf)
        assert (a <= b) == (af <= bf)
        assert (a > b) == (af > bf)
        assert (a >= b) == (af >= bf)
        assert (a == b) == (af == bf) == (a.as_tuple() == b.as_tuple())
        if a == b:
            assert hash(a) == hash(b)
        pair_checks += 1

        # Exact add/sub round-trip without truncating in-memory sums above MICRO_MAX
        summed = a + b
        _assert_canonical(summed)
        assert summed.frac == af + bf
        assert summed - a == b
        assert summed - b == a
        if a < b:
            with pytest.raises(ValueError, match="underflow"):
                _ = a - b
    assert pair_checks == 500

    # In-memory sum intentionally exceeds MICRO_MAX without raising; is_storable() catches storage boundary
    big = ExactQty(600_000_000_000_000)
    total_big = big + big
    assert total_big.micro == 1_200_000_000_000_000
    assert big.is_storable() is True
    assert total_big.is_storable() is False
    assert (total_big - big).is_storable() is True


def _production_splittable(
    total: int,
    specs: List[Tuple[ExactQty, ExactQty, List[Tuple[str, ExactQty]]]],
    cutoff_day: str,
) -> int:
    requirements: List[Dict[str, Any]] = []
    arrivals: List[Dict[str, Any]] = []
    arr_id = 1
    for req_id, (initial, required, req_arrivals) in enumerate(specs, start=1):
        requirements.append(
            {
                "id": req_id,
                "batch_id": "B1",
                "required_micro": required.micro,
                "required_rem": required.rem,
                "required_den": required.den,
                "available_micro": initial.micro,
                "available_rem": initial.rem,
                "available_den": initial.den,
                "ready_status": "no",
                "reviewed_batch_quantity": total,
                "quantity_review_required": 0,
            }
        )
        for day, qty in req_arrivals:
            arrivals.append(
                {
                    "id": arr_id,
                    "requirement_id": req_id,
                    "arrival_date": day,
                    "qty_micro": qty.micro,
                    "qty_rem": qty.rem,
                    "qty_den": qty.den,
                    "origin_id": None,
                }
            )
            arr_id += 1
    readiness = MaterialReadiness(requirements=requirements, arrivals=arrivals)
    release = MaterialRelease(readiness, stages=(), operations=(), contexts=())
    return release.splittable_quantity({"batch_id": "B1", "quantity": total}, cutoff_day)


def test_pure_exact_qty_rational_divisibility_boundary_fuzz() -> None:
    cutoff_day = "2026-10-08"
    # Exact boundary counterexamples via production MaterialRelease.splittable_quantity:
    # exact 1/3 unlocks 1 piece; 0.333333 (1/3 micro short) stays 0; future arrivals after cutoff are excluded.
    req_one = ExactQty(1_000_000)
    assert _production_splittable(3, [(ExactQty(333_333, 1, 3), req_one, [])], cutoff_day) == 1
    assert _production_splittable(3, [(ExactQty(333_333, 0, 1), req_one, [])], cutoff_day) == 0
    assert (
        _production_splittable(
            3,
            [
                (
                    ExactQty.ZERO,
                    req_one,
                    [
                        ("2026-10-05", ExactQty(166_666, 2, 3)),
                        ("2026-10-08", ExactQty(166_666, 2, 3)),
                        ("2026-10-12", ExactQty(1_000_000)),
                    ],
                )
            ],
            cutoff_day,
        )
        == 1
    )

    rng = random.Random(20261229)
    cases_checked = 0
    for _ in range(300):
        total = rng.choice([1, 2, 3, 6, 7, 11, 13, 17, 25, 100])
        num_reqs = rng.randint(1, 5)
        specs: List[Tuple[ExactQty, ExactQty, List[Tuple[str, ExactQty]]]] = []
        pairs: List[Tuple[ExactQty, ExactQty]] = []
        for _r in range(num_reqs):
            req = _sample_exact_qty(rng)
            if req.is_zero:
                req = ExactQty(0, 3, 10)
            if rng.random() < 0.35:
                # Hit exact k/total rational boundary (including -1 sub-micro perturbation)
                k_target = rng.randint(0, total)
                avail = req.scale_ratio(k_target, total)
                if not avail.is_zero and rng.random() < 0.5:
                    delta = ExactQty(0, 1, rng.choice([3, 7, 10, 100]))
                    if avail >= delta:
                        avail = avail - delta
            else:
                avail = _sample_exact_qty(rng)

            req_arrivals: List[Tuple[str, ExactQty]] = []
            if not avail.is_zero and rng.random() < 0.5:
                part1 = avail.scale_ratio(1, 3)
                part2 = avail - part1
                initial = ExactQty.ZERO
                if not part1.is_zero:
                    req_arrivals.append(("2026-10-03", part1))
                if not part2.is_zero:
                    req_arrivals.append((cutoff_day, part2))
            else:
                initial = avail
            if rng.random() < 0.3:
                req_arrivals.append(("2026-10-12", ExactQty(5_000_000)))
            specs.append((initial, req, req_arrivals))
            pairs.append((avail, req))

        k = _production_splittable(total, specs, cutoff_day)
        assert 0 <= k <= total
        for avail, req in pairs:
            assert avail.frac * total >= req.frac * k
        if k < total:
            assert any(avail.frac * total < req.frac * (k + 1) for avail, req in pairs)
        cases_checked += 1

    assert cases_checked == 300


def test_exact_qty_ast_forbids_order_true_and_formatting_contracts() -> None:
    tree = ast.parse(_EXACT_QTY_PATH.read_text(encoding="utf-8"))
    exact_classes = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "ExactQty"]
    assert len(exact_classes) == 1

    saw_frozen = False
    for dec in exact_classes[0].decorator_list:
        if isinstance(dec, ast.Call):
            for kw in dec.keywords:
                if kw.arg == "order":
                    assert not (isinstance(kw.value, ast.Constant) and kw.value.value is True)
                if kw.arg == "frozen" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    saw_frozen = True
    assert saw_frozen

    # Display float (ROUND_HALF_UP), fraction text, format_display, from_row, scale_ratio, is_storable
    assert ExactQty.ZERO.is_zero is True
    assert ExactQty.ZERO.is_exact_fraction is False
    assert ExactQty.ZERO.to_display_float() == 0.0
    assert ExactQty.ZERO.fraction_text() is None
    assert ExactQty.ZERO.format_display() == "0"
    assert ExactQty.ZERO.scale_ratio(2, 5) == ExactQty.ZERO

    q_third = ExactQty(MICRO_SCALE).scale_ratio(1, 3)
    assert q_third == ExactQty(333_333, 1, 3)
    assert q_third.scale_ratio(0, 3) == ExactQty.ZERO
    assert q_third.is_exact_fraction is True
    assert q_third.to_display_float() == 0.333333
    assert q_third.fraction_text() == "1/3"
    assert q_third.format_display() == "≈ 0.333333"

    q_sixth = ExactQty(MICRO_SCALE).scale_ratio(1, 6)
    assert q_sixth == ExactQty(166_666, 2, 3)
    assert q_sixth.is_exact_fraction is True
    assert q_sixth.to_display_float() == 0.166667
    assert q_sixth.fraction_text() == "1/6"
    assert q_sixth.format_display() == "≈ 0.166667"

    q_sub = ExactQty(0, 3, 10)
    assert q_sub.to_display_float() == 0.0
    assert q_sub.fraction_text() == "3/10000000"
    assert q_sub.format_display() == "<0.000001"

    q_half_micro = ExactQty(0, 1, 2)
    assert q_half_micro.to_display_float() == 0.000001
    assert q_half_micro.format_display() == "≈ 0.000001"

    q_round_up_int = ExactQty(999_999, 1, 2)
    assert q_round_up_int.to_display_float() == 1.0
    assert q_round_up_int.format_display() == "≈ 1"

    q_dec = ExactQty(20_750_000)
    assert q_dec == ExactQty(20_750_000, 0, 1)
    assert q_dec.format_display() == "20.75"
    assert q_dec.fraction_text() is None

    row = {"required_micro": 333_333, "required_rem": 1, "required_den": 3}
    assert ExactQty.from_row(row, "required_") == q_third

    assert ExactQty(MICRO_MAX - 1, 0, 1).is_storable() is True
    assert ExactQty(MICRO_MAX, 0, 1).is_storable() is False
    assert ExactQty(0, 1, DEN_MAX).is_storable() is True
    assert ExactQty(0, 1, DEN_MAX + 1).is_storable() is False
    assert MICRO_SCALE == 1_000_000


def test_accumulate_arrival_day_exact_qty_and_type_checking_import_isolation() -> None:
    sixth = ExactQty(MICRO_SCALE).scale_ratio(1, 6)
    third = ExactQty(MICRO_SCALE).scale_ratio(1, 3)

    acc: Optional[ExactQty] = ExactQty.ZERO
    acc = accumulate_arrival_day(acc, "2026-10-10", sixth, "2026-10-10")
    acc = accumulate_arrival_day(acc, "2026-10-09", sixth, "2026-10-10")
    acc = accumulate_arrival_day(acc, "2026-10-11", third, "2026-10-10")
    assert acc == third

    # In-memory sum beyond MICRO_MAX is preserved
    big = ExactQty(600_000_000_000_000)
    assert accumulate_arrival_day(big, "2026-10-01", big, "2026-10-10") == ExactQty(1_200_000_000_000_000, 0, 1)

    # Invalid stored date or already-poisoned total yields None
    assert accumulate_arrival_day(ExactQty.ZERO, "2026-02-29", sixth, "2026-10-10") is None
    assert accumulate_arrival_day(ExactQty.ZERO, "2026/10/10", sixth, "2026-10-10") is None
    assert accumulate_arrival_day(None, "2026-10-01", sixth, "2026-10-10") is None

    # Guard against core/shared -> core/models runtime import cycle
    tree = ast.parse(_STORED_DATES_PATH.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("core.models"):
            raise AssertionError("core/shared/stored_dates.py must not import core.models at runtime")
