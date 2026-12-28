"""Property-based invariants and structural guards for ExactQty and accumulate_arrival_day."""

from __future__ import annotations

import ast
import math
import random
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import pytest

from core.models.exact_qty import DEN_MAX, MICRO_MAX, MICRO_SCALE, ExactQty
from core.shared.stored_dates import accumulate_arrival_day

_EXACT_QTY_PATH = Path(__file__).resolve().parents[2] / "core" / "models" / "exact_qty.py"
_STORED_DATES_PATH = Path(__file__).resolve().parents[2] / "core" / "shared" / "stored_dates.py"

_SPLIT_CUTOFF_DAY = "2026-10-08"
_FUTURE_DAY = "2026-10-12"
_ALT_SHIFT_DAY = "2026-10-06"
_BASE_DAYS = ("2026-10-01", "2026-10-03", "2026-10-05", "2026-10-08")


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


@dataclass
class _SimArrival:
    row_id: int
    arrival_date: str
    qty: ExactQty
    origin_id: Optional[int]


@dataclass
class _SimReq:
    required: ExactQty
    initial: ExactQty
    arrivals: List[_SimArrival]


@dataclass
class _SimCard:
    card_id: int
    parent_id: Optional[int]
    depth: int
    batch_qty: int
    reqs: List[_SimReq]


def _day_totals(arrivals: List[_SimArrival]) -> Dict[str, ExactQty]:
    totals: Dict[str, ExactQty] = {}
    for row in arrivals:
        totals[row.arrival_date] = totals.get(row.arrival_date, ExactQty.ZERO) + row.qty
    return totals


def _exact_splittable(total: int, pairs: List[Tuple[ExactQty, ExactQty]]) -> int:
    ratios = (avail.frac * total / req.frac for avail, req in pairs)
    return min(total, min(r.numerator // r.denominator for r in ratios))


def _card_startable(card: _SimCard, cutoff_day: str) -> int:
    pairs: List[Tuple[ExactQty, ExactQty]] = []
    for req in card.reqs:
        avail = req.initial
        for row in req.arrivals:
            if row.arrival_date <= cutoff_day:
                avail = avail + row.qty
        pairs.append((avail, req.required))
    return _exact_splittable(card.batch_qty, pairs)


def _split_card(
    parent: _SimCard,
    take_count: int,
    cutoff_day: str,
    new_card_id: int,
    next_arrival_id: List[int],
    moved_whole_root_ids: Optional[List[Set[int]]] = None,
) -> _SimCard:
    assert parent.depth in (0, 1)
    orig_count = parent.batch_qty
    startable = _card_startable(parent, cutoff_day)
    assert 1 <= take_count <= min(startable, orig_count - 1)

    new_parent_reqs: List[_SimReq] = []
    child_reqs: List[_SimReq] = []

    for req_idx, req in enumerate(parent.reqs):
        orig_day_totals = _day_totals(req.arrivals)
        ordered = sorted(req.arrivals, key=lambda r: (r.arrival_date, r.qty, r.row_id))
        future_before = [(r.row_id, r.arrival_date, r.qty, r.origin_id) for r in ordered if r.arrival_date > cutoff_day]

        child_req = req.required.scale_ratio(take_count, orig_count)
        source_req = req.required - child_req
        child_init = min(req.initial, child_req)
        source_init = req.initial - child_init
        remaining = child_req - child_init

        source_arrivals: List[_SimArrival] = []
        child_arrivals: List[_SimArrival] = []

        for row in ordered:
            used = min(row.qty, remaining) if row.arrival_date <= cutoff_day else ExactQty.ZERO
            if used.is_zero:
                source_arrivals.append(_SimArrival(row.row_id, row.arrival_date, row.qty, row.origin_id))
            elif used == row.qty:
                if parent.card_id == 0 and moved_whole_root_ids is not None:
                    moved_whole_root_ids[req_idx].add(row.row_id)
                child_id = next_arrival_id[0]
                next_arrival_id[0] += 1
                child_arrivals.append(_SimArrival(child_id, row.arrival_date, row.qty, row.origin_id))
            else:
                # First partial cut assigns child_id as origin_id to both halves; subsequent cuts inherit origin_id
                child_id = next_arrival_id[0]
                next_arrival_id[0] += 1
                eff_origin = child_id if row.origin_id is None else row.origin_id
                source_arrivals.append(_SimArrival(row.row_id, row.arrival_date, row.qty - used, eff_origin))
                child_arrivals.append(_SimArrival(child_id, row.arrival_date, used, eff_origin))
            remaining = remaining - used

        assert remaining.is_zero
        assert source_req + child_req == req.required
        assert source_init + child_init == req.initial
        assert all(r.arrival_date <= cutoff_day for r in child_arrivals)
        future_after = [
            (r.row_id, r.arrival_date, r.qty, r.origin_id) for r in source_arrivals if r.arrival_date > cutoff_day
        ]
        assert future_after == future_before

        # Independent Fraction check that child supply on or before cutoff_day exactly covers child demand
        child_supply_frac = child_init.frac + sum(
            (r.qty.frac for r in child_arrivals if r.arrival_date <= cutoff_day),
            Fraction(0),
        )
        assert child_supply_frac == child_req.frac
        assert _day_totals(source_arrivals + child_arrivals) == orig_day_totals

        new_parent_reqs.append(_SimReq(source_req, source_init, source_arrivals))
        child_reqs.append(_SimReq(child_req, child_init, child_arrivals))

    parent.batch_qty = orig_count - take_count
    parent.reqs = new_parent_reqs
    return _SimCard(
        card_id=new_card_id,
        parent_id=parent.card_id,
        depth=parent.depth + 1,
        batch_qty=take_count,
        reqs=child_reqs,
    )


def _merge_arrivals_a01(
    parent_arrivals: List[_SimArrival],
    child_arrivals: List[_SimArrival],
    next_arrival_id: List[int],
    counters: Dict[str, int],
) -> List[_SimArrival]:
    parent_ordered = sorted(parent_arrivals, key=lambda r: (r.arrival_date, r.qty, r.row_id))
    child_ordered = sorted(child_arrivals, key=lambda r: (r.arrival_date, r.qty, r.row_id))
    expected_days = _day_totals(parent_ordered + child_ordered)

    parent_groups: Dict[Tuple[str, int], List[_SimArrival]] = {}
    for row in parent_ordered:
        if row.origin_id is not None:
            parent_groups.setdefault((row.arrival_date, row.origin_id), []).append(row)
    child_keys = {(r.arrival_date, r.origin_id) for r in child_ordered if r.origin_id is not None}

    for key, rows in parent_groups.items():
        if len(rows) >= 2:
            if key in child_keys:
                counters["merged_multiple_parent_with_child"] += 1
            elif not child_ordered:
                counters["merged_multiple_parent_without_child"] += 1
            if rows[0].row_id != min(r.row_id for r in rows):
                counters["earliest_parent_not_first"] += 1

    # Unified A01 reduction across both parent and child arrivals; never mutates input rows
    draft: List[Tuple[Optional[int], str, ExactQty, Optional[int]]] = []
    by_origin: Dict[Tuple[str, int], int] = {}

    for row in parent_ordered:
        if row.origin_id is None:
            draft.append((row.row_id, row.arrival_date, row.qty, None))
            continue
        key = (row.arrival_date, row.origin_id)
        idx = by_origin.get(key)
        if idx is None:
            by_origin[key] = len(draft)
            draft.append((row.row_id, row.arrival_date, row.qty, row.origin_id))
        else:
            prev_id, prev_day, prev_qty, prev_origin = draft[idx]
            assert prev_id is not None
            draft[idx] = (min(prev_id, row.row_id), prev_day, prev_qty + row.qty, prev_origin)

    for crow in child_ordered:
        if crow.origin_id is not None and (crow.arrival_date, crow.origin_id) in by_origin:
            idx = by_origin[(crow.arrival_date, crow.origin_id)]
            prev_id, prev_day, prev_qty, prev_origin = draft[idx]
            draft[idx] = (prev_id, prev_day, prev_qty + crow.qty, prev_origin)
        else:
            if crow.origin_id is not None:
                by_origin[(crow.arrival_date, crow.origin_id)] = len(draft)
            draft.append((None, crow.arrival_date, crow.qty, crow.origin_id))

    draft.sort(key=lambda item: (item[1], item[2], item[0] is None, item[0] or 0))

    merged: List[_SimArrival] = []
    for aid, day, qty, origin_id in draft:
        if aid is None:
            aid = next_arrival_id[0]
            next_arrival_id[0] += 1
        merged.append(_SimArrival(aid, day, qty, origin_id))

    assert _day_totals(merged) == expected_days
    merged_keys = [(r.arrival_date, r.origin_id) for r in merged if r.origin_id is not None]
    assert len(merged_keys) == len(set(merged_keys))
    merged_by_key = {(r.arrival_date, r.origin_id): r for r in merged if r.origin_id is not None}
    for key, rows in parent_groups.items():
        assert merged_by_key[key].row_id == min(r.row_id for r in rows)

    return merged


def _unsplit_card(
    parent: _SimCard,
    child: _SimCard,
    next_arrival_id: List[int],
    counters: Dict[str, int],
) -> None:
    parent.batch_qty += child.batch_qty
    for preq, creq in zip(parent.reqs, child.reqs):
        preq.required = preq.required + creq.required
        preq.initial = preq.initial + creq.initial
        preq.arrivals = _merge_arrivals_a01(preq.arrivals, creq.arrivals, next_arrival_id, counters)


def _update_day_total(totals: Dict[str, ExactQty], day: str, delta: ExactQty, *, add: bool) -> None:
    if add:
        totals[day] = totals.get(day, ExactQty.ZERO) + delta
        return
    updated = totals[day] - delta
    if updated.is_zero:
        del totals[day]
    else:
        totals[day] = updated


def _build_root_reqs(
    rng: random.Random,
    root_qty: int,
    next_arrival_id: List[int],
) -> List[_SimReq]:
    n_reqs = rng.randint(1, 3)
    target_startable = rng.randint(6, root_qty)
    reqs: List[_SimReq] = []
    for req_idx in range(n_reqs):
        required = rng.choice(
            [
                ExactQty(1_000_000),
                ExactQty(30_000),
                ExactQty(1),
                ExactQty(rng.randint(7, 50_000_000)),
            ]
        )
        min_supply = required.scale_ratio(target_startable, root_qty)
        min_micro = min_supply.micro + (1 if min_supply.rem > 0 else 0)

        # Mix initial stock so some L1 cards are satisfied purely by initial stock (child without arrivals)
        if req_idx == 0 and rng.random() < 0.5:
            two_piece = required.scale_ratio(2, root_qty)
            init_micro = two_piece.micro + (1 if two_piece.rem > 0 else 0)
        elif rng.random() < 0.4:
            init_micro = 0
        else:
            init_micro = rng.randint(0, max(min_micro // 3, 1))
        initial = ExactQty(init_micro)

        # Always keep positive <= cutoff arrivals with generous parent remainder for partial cuts
        need_arr_micro = max(min_micro - init_micro, 0) + max(required.micro // 2, 100) + rng.randint(0, 2_000_000)
        n_active = rng.randint(1, 3)
        arrivals: List[_SimArrival] = []
        remaining_micro = need_arr_micro
        for idx in range(n_active):
            aid = next_arrival_id[0]
            next_arrival_id[0] += 1
            if idx == n_active - 1:
                piece = remaining_micro
            else:
                # Keep the earliest row substantial so parent remainder after first cut often exceeds child share
                low = max(1, remaining_micro // 2)
                high = max(low, remaining_micro - (n_active - 1 - idx))
                piece = rng.randint(low, high)
                remaining_micro -= piece
            arrivals.append(_SimArrival(aid, _BASE_DAYS[idx], ExactQty(piece), None))

        # Optional future arrivals after cutoff_day (must stay untouched during splits)
        for _ in range(rng.randint(0, 2)):
            aid = next_arrival_id[0]
            next_arrival_id[0] += 1
            arrivals.append(_SimArrival(aid, _FUTURE_DAY, ExactQty(rng.randint(1, 5_000_000)), None))

        reqs.append(_SimReq(required, initial, arrivals))
    return reqs


def _edit_arrival_qty(
    row: _SimArrival,
    new_qty: ExactQty,
    day_totals: Dict[str, ExactQty],
    total_arrivals: List[ExactQty],
    req_idx: int,
) -> bool:
    if new_qty == row.qty:
        return False
    _update_day_total(day_totals, row.arrival_date, row.qty, add=False)
    total_arrivals[req_idx] = total_arrivals[req_idx] - row.qty + new_qty
    row.qty = new_qty
    row.origin_id = None
    _update_day_total(day_totals, row.arrival_date, new_qty, add=True)
    return True


def _run_seven_card_fuzz() -> Dict[str, int]:
    rng = random.Random(20261228)
    legal_seven_card_trees = 0
    counters: Dict[str, int] = {
        "merged_multiple_parent_with_child": 0,
        "merged_multiple_parent_without_child": 0,
        "earliest_parent_not_first": 0,
    }
    manual_quantity_edits = 0
    fraction_to_actual_edits = 0
    restored_dates = 0

    for _ in range(200):
        next_arrival_id = [1]
        root_qty = rng.choice([7, 9, 11, 13, 17, 19, 23, 29])
        root_reqs = _build_root_reqs(rng, root_qty, next_arrival_id)

        orig_reqs = [req.required for req in root_reqs]
        orig_inits = [req.initial for req in root_reqs]
        expected_day_totals = [_day_totals(req.arrivals) for req in root_reqs]
        expected_total_arrivals = [sum((row.qty for row in req.arrivals), ExactQty.ZERO) for req in root_reqs]
        orig_init_rows = [[(row.row_id, row.arrival_date, row.qty) for row in req.arrivals] for req in root_reqs]
        moved_whole_root_ids: List[Set[int]] = [set() for _ in root_reqs]
        edited_req_indices: Set[int] = set()

        root = _SimCard(
            0,
            None,
            0,
            root_qty,
            [
                _SimReq(
                    req.required,
                    req.initial,
                    [_SimArrival(r.row_id, r.arrival_date, r.qty, r.origin_id) for r in req.arrivals],
                )
                for req in root_reqs
            ],
        )
        assert _card_startable(root, _SPLIT_CUTOFF_DAY) >= 6

        cards: Dict[int, _SimCard] = {0: root}
        direct_children: Dict[int, int] = {0: 0}
        next_card_id = 1
        rem_l1 = 3

        # Build legal 7-card two-level tree: root -> 3 L1 cards, each L1 -> 1 L2 card, L2 never split
        while len(cards) < 7:
            candidates = [
                c
                for c in cards.values()
                if (c.depth == 0 and direct_children[c.card_id] < 3)
                or (c.depth == 1 and direct_children[c.card_id] < 1)
            ]
            assert candidates
            parent = rng.choice(candidates)
            startable = _card_startable(parent, _SPLIT_CUTOFF_DAY)
            if parent.depth == 0:
                reserve_for_other_l1 = 2 * (rem_l1 - 1)
                max_take = min(startable, parent.batch_qty - 1) - reserve_for_other_l1
                assert max_take >= 2
                take = rng.randint(2, max_take)
                rem_l1 -= 1
            else:
                max_take = min(startable, parent.batch_qty - 1)
                assert max_take >= 1
                take = rng.randint(1, max_take)

            child = _split_card(
                parent,
                take,
                _SPLIT_CUTOFF_DAY,
                next_card_id,
                next_arrival_id,
                moved_whole_root_ids,
            )
            cards[next_card_id] = child
            direct_children[parent.card_id] += 1
            direct_children[next_card_id] = 0
            next_card_id += 1

        # Verify strict two-level 7-card skeleton
        assert len(cards) == 7
        assert sum(1 for c in cards.values() if c.depth == 0) == 1
        assert sum(1 for c in cards.values() if c.depth == 1) == 3
        assert sum(1 for c in cards.values() if c.depth == 2) == 3
        assert direct_children[0] == 3
        assert all(direct_children[c.card_id] == 1 for c in cards.values() if c.depth == 1)
        assert all(direct_children[c.card_id] == 0 for c in cards.values() if c.depth == 2)
        legal_seven_card_trees += 1

        # Optional manual quantity edit on one non-root card (real quantity change clears origin_id; no-op keeps it)
        if rng.random() < 0.35:
            editable_targets: List[Tuple[_SimCard, int, _SimArrival]] = [
                (card, req_idx, row)
                for cid, card in cards.items()
                if cid != 0
                for req_idx, req in enumerate(card.reqs)
                for row in req.arrivals
            ]
            if editable_targets:
                _card, req_idx, row = rng.choice(editable_targets)
                saved_origin = row.origin_id
                assert not _edit_arrival_qty(
                    row, row.qty, expected_day_totals[req_idx], expected_total_arrivals, req_idx
                )
                assert row.origin_id == saved_origin

                was_fraction = row.qty.is_exact_fraction
                actual_qty = ExactQty(row.qty.micro + rng.randint(1, 500_000))
                assert _edit_arrival_qty(
                    row, actual_qty, expected_day_totals[req_idx], expected_total_arrivals, req_idx
                )
                assert row.qty.rem == 0 and row.qty.den == 1 and row.origin_id is None
                edited_req_indices.add(req_idx)
                manual_quantity_edits += 1
                if was_fraction:
                    fraction_to_actual_edits += 1

        # Unsplit leaves back to root, injecting date-shift -> unsplit -> restore-date while sibling L1 cards remain
        while len(cards) > 1:
            active_parents = {c.parent_id for c in cards.values() if c.parent_id is not None}
            leaves = [c for cid, c in cards.items() if cid != 0 and cid not in active_parents]
            assert leaves
            leaf = rng.choice(leaves)
            assert leaf.parent_id is not None
            parent = cards[leaf.parent_id]

            # If leaf is an L1 card and root still has other L1 children, try pure date shift -> unsplit -> restore
            shifted_records: List[Tuple[int, int, str]] = []
            remaining_l1_siblings = sum(1 for c in cards.values() if c.parent_id == 0 and c.card_id != leaf.card_id)
            if parent.card_id == 0 and remaining_l1_siblings >= 1:
                for req_idx, creq in enumerate(leaf.reqs):
                    parent_origin_days = {
                        (pr.arrival_date, pr.origin_id)
                        for pr in parent.reqs[req_idx].arrivals
                        if pr.origin_id is not None
                    }
                    for crow in creq.arrivals:
                        if crow.origin_id is not None and (crow.arrival_date, crow.origin_id) in parent_origin_days:
                            orig_day = crow.arrival_date
                            if orig_day != _ALT_SHIFT_DAY and rng.random() < 0.75:
                                # Pure date shift: preserves row_id, qty, origin_id
                                saved_id, saved_qty, saved_origin = crow.row_id, crow.qty, crow.origin_id
                                _update_day_total(expected_day_totals[req_idx], orig_day, crow.qty, add=False)
                                crow.arrival_date = _ALT_SHIFT_DAY
                                _update_day_total(expected_day_totals[req_idx], _ALT_SHIFT_DAY, crow.qty, add=True)
                                assert (crow.row_id, crow.qty, crow.origin_id) == (saved_id, saved_qty, saved_origin)
                                shifted_records.append((req_idx, crow.origin_id, orig_day))
                                break

            _unsplit_card(parent, leaf, next_arrival_id, counters)
            del cards[leaf.card_id]

            # Restore shifted row on root back to orig_day so root now holds duplicate (orig_day, origin_id) rows
            for req_idx, shifted_origin, orig_day in shifted_records:
                restored_candidates = [
                    r
                    for r in root.reqs[req_idx].arrivals
                    if r.arrival_date == _ALT_SHIFT_DAY and r.origin_id == shifted_origin
                ]
                assert len(restored_candidates) == 1
                target_row = restored_candidates[0]
                saved_id, saved_qty, saved_origin = target_row.row_id, target_row.qty, target_row.origin_id
                _update_day_total(expected_day_totals[req_idx], _ALT_SHIFT_DAY, target_row.qty, add=False)
                target_row.arrival_date = orig_day
                _update_day_total(expected_day_totals[req_idx], orig_day, target_row.qty, add=True)
                assert (target_row.row_id, target_row.qty, target_row.origin_id) == (
                    saved_id,
                    saved_qty,
                    saved_origin,
                )
                restored_dates += 1

        # Final reconciliation back on root single card
        assert len(cards) == 1 and 0 in cards
        assert root.batch_qty == root_qty
        for req_idx, req in enumerate(root.reqs):
            assert req.required == orig_reqs[req_idx]
            assert req.initial == orig_inits[req_idx]
            assert _day_totals(req.arrivals) == expected_day_totals[req_idx]
            assert sum((r.qty for r in req.arrivals), ExactQty.ZERO) == expected_total_arrivals[req_idx]

            # No duplicate (arrival_date, non-null origin_id) rows remain on root
            non_null_keys = [(r.arrival_date, r.origin_id) for r in req.arrivals if r.origin_id is not None]
            assert len(non_null_keys) == len(set(non_null_keys))

            # Unedited requirements retain original minimum parent row_id and original amount for non-moved rows
            if req_idx not in edited_req_indices:
                by_id = {r.row_id: r for r in req.arrivals}
                assert len(req.arrivals) == len(orig_init_rows[req_idx])
                for init_id, init_day, init_qty in orig_init_rows[req_idx]:
                    if init_id not in moved_whole_root_ids[req_idx]:
                        assert init_id in by_id
                        assert by_id[init_id].arrival_date == init_day
                        assert by_id[init_id].qty == init_qty

    return {
        "legal_seven_card_trees": legal_seven_card_trees,
        "merged_multiple_parent_with_child": counters["merged_multiple_parent_with_child"],
        "merged_multiple_parent_without_child": counters["merged_multiple_parent_without_child"],
        "earliest_parent_not_first": counters["earliest_parent_not_first"],
        "manual_quantity_edits": manual_quantity_edits,
        "fraction_to_actual_edits": fraction_to_actual_edits,
        "restored_dates": restored_dates,
    }


def test_seven_card_split_unsplit_conservation_and_r2_3_lineage_fuzz() -> None:
    stats = _run_seven_card_fuzz()
    legal_seven_card_trees = stats["legal_seven_card_trees"]
    merged_multiple_parent_with_child = stats["merged_multiple_parent_with_child"]
    merged_multiple_parent_without_child = stats["merged_multiple_parent_without_child"]
    earliest_parent_not_first = stats["earliest_parent_not_first"]
    manual_quantity_edits = stats["manual_quantity_edits"]
    fraction_to_actual_edits = stats["fraction_to_actual_edits"]
    restored_dates = stats["restored_dates"]

    assert legal_seven_card_trees == 200
    assert merged_multiple_parent_with_child > 0
    assert merged_multiple_parent_without_child > 0
    assert earliest_parent_not_first > 0
    assert manual_quantity_edits > 0
    assert fraction_to_actual_edits > 0
    assert restored_dates > 0

    # R2-#3 lineage isolation: split -> manually edit parent half (clears origin_id) -> split again ->
    # unsplit in BOTH orders must never merge the edited independent row with the old lineage.
    for unsplit_order in ((1, 2), (2, 1)):
        next_arrival_id = [10]
        arr0 = _SimArrival(1, "2026-10-05", ExactQty(9_000_000), None)
        root = _SimCard(0, None, 0, 9, [_SimReq(ExactQty(9_000_000), ExactQty.ZERO, [arr0])])
        local_counters = {
            "merged_multiple_parent_with_child": 0,
            "merged_multiple_parent_without_child": 0,
            "earliest_parent_not_first": 0,
        }

        c1 = _split_card(root, 3, _SPLIT_CUTOFF_DAY, 1, next_arrival_id)
        first_origin = c1.reqs[0].arrivals[0].origin_id
        assert first_origin is not None
        assert root.reqs[0].arrivals[0].origin_id == first_origin

        # Manual edit on parent half replaces value and clears origin_id = None
        edited_parent_qty = ExactQty(6_500_000)
        root.reqs[0].arrivals[0].qty = edited_parent_qty
        root.reqs[0].arrivals[0].origin_id = None

        c2 = _split_card(root, 2, _SPLIT_CUTOFF_DAY, 2, next_arrival_id)
        second_origin = c2.reqs[0].arrivals[0].origin_id
        assert second_origin is not None
        assert second_origin != first_origin
        assert second_origin > first_origin
        assert root.reqs[0].arrivals[0].origin_id == second_origin

        children = {1: c1, 2: c2}
        for cid in unsplit_order:
            _unsplit_card(root, children[cid], next_arrival_id, local_counters)

        # c2 merges back with root to restore edited_parent_qty; c1 stays a separate arrival row
        assert sorted(r.qty for r in root.reqs[0].arrivals) == sorted([ExactQty(3_000_000), edited_parent_qty])
        assert len(root.reqs[0].arrivals) == 2


def test_pure_exact_qty_rational_divisibility_boundary_fuzz() -> None:
    # Exact boundary counterexamples: exact 1/3 unlocks 1 piece; 0.333333 (1/3 micro short) stays 0
    req_one = ExactQty(1_000_000)
    assert _exact_splittable(3, [(ExactQty(333_333, 1, 3), req_one)]) == 1
    assert _exact_splittable(3, [(ExactQty(333_333, 0, 1), req_one)]) == 0
    assert (
        _exact_splittable(
            3,
            [(ExactQty(166_666, 2, 3) + ExactQty(166_666, 2, 3), req_one)],
        )
        == 1
    )

    rng = random.Random(20261229)
    cases_checked = 0
    for _ in range(300):
        total = rng.choice([1, 2, 3, 6, 7, 11, 13, 17, 25, 100])
        num_reqs = rng.randint(1, 5)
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
            pairs.append((avail, req))

        k = _exact_splittable(total, pairs)
        assert 0 <= k <= total
        for avail, req in pairs:
            assert avail >= req.scale_ratio(k, total)
        if k < total:
            assert any(avail < req.scale_ratio(k + 1, total) for avail, req in pairs)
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
