"""Real-service 200-tree seven-card split/unsplit property fuzz with independent SQL oracles."""

from __future__ import annotations

import math
import random
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple
from typing import Counter as TypingCounter

from core.models.exact_qty import MICRO_SCALE, ExactQty
from core.models.workbench_batch_material import material_row_key, normalize_material_changes
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.quantity_split import WorkbenchQuantitySplitService, normalize_split
from core.services.workbench.batch.quantity_unsplit import WorkbenchQuantityUnsplitService
from core.services.workbench.batch.queries import WorkbenchBatchQueryService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.batch.service import BatchChange, WorkbenchBatchService
from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository
from data.repositories.workbench_template_lineage_repo import WorkbenchTemplateLineageRepository
from tests._support.schema_template import clone_schema_db
from tests._support.sqlite_connection import open_test_connection

_STAMP = "2026-10-01 08:00:00"
_AS_OF = datetime(2026, 10, 8, 9, 0, 0)
_CUTOFF_DAY = "2026-10-08"
_ALT_SHIFT_DAY = "2026-10-06"
_FUTURE_DAY = "2026-10-12"
_ACTIVE_DAYS = ("2026-10-01", "2026-10-03", "2026-10-05", "2026-10-08")
_ALL_MATERIALS = ("MAT1", "MAT2", "MAT3")


def _micro_to_input(micro: int) -> float:
    value = float(Decimal(micro).scaleb(-6))
    assert int(Decimal(str(value)).scaleb(6)) == micro
    return value


def _exact_from_tri(micro: int, rem: int, den: int) -> ExactQty:
    assert type(micro) is int and micro >= 0
    assert type(den) is int and den >= 1
    assert type(rem) is int and 0 <= rem < den
    assert math.gcd(rem, den) == 1
    assert rem > 0 or den == 1
    return ExactQty(micro, rem, den)


def _frac_from_tri(micro: int, rem: int, den: int) -> Fraction:
    return Fraction(micro * den + rem, den * MICRO_SCALE)


def _seed_catalog(conn: Any) -> Tuple[str, int, Dict[str, str]]:
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        "INSERT INTO OpTypes(op_type_id, name, category, remark, created_at) VALUES ('OT1', '车削', 'internal', '', ?)",
        (_STAMP,),
    )
    conn.execute(
        "INSERT INTO Operators(operator_id, name, status, max_concurrent_machines, remark, created_at, updated_at) "
        "VALUES ('O1', '张工', 'active', 1, '', ?, ?)",
        (_STAMP, _STAMP),
    )
    conn.execute(
        "INSERT INTO Machines(machine_id, name, category, status, remark, created_at, updated_at) "
        "VALUES ('M1', '数控车1', 'precision', 'active', '', ?, ?)",
        (_STAMP, _STAMP),
    )
    conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M1', 'OT1')")
    conn.execute(
        "INSERT INTO OperatorMachine(id, operator_id, machine_id, skill_level, is_primary, created_at) "
        "VALUES (11, 'O1', 'M1', 'expert', 'yes', ?)",
        (_STAMP,),
    )
    conn.execute(
        "INSERT INTO OperatorSkill(id, operator_id, op_type_id, skill_level, is_primary, created_at) "
        "VALUES (12, 'O1', 'OT1', 'normal', 'yes', ?)",
        (_STAMP,),
    )
    for code, name in (("MAT1", "45号钢"), ("MAT2", "铝棒"), ("MAT3", "铜套")):
        conn.execute(
            "INSERT INTO Materials(material_id, name, spec, unit, stock_qty, status, remark, created_at) "
            "VALUES (?, ?, 'D25', 'kg', 1000.0, 'active', '', ?)",
            (code, name, _STAMP),
        )
    conn.execute(
        "INSERT INTO Parts(part_no, part_name, route_raw, route_parsed, remark, "
        "route_confirmed_at, source_confirmed_at, hours_confirmed_at, created_at, updated_at) "
        "VALUES ('P1', '传动轴', '车削', 'yes', '', ?, ?, ?, ?, ?)",
        (_STAMP, _STAMP, _STAMP, _STAMP, _STAMP),
    )
    conn.execute(
        "INSERT INTO PartOperations(id, part_no, seq, op_type_id, op_type_name, source, supplier_id, "
        "ext_us, ext_group_id, setup_us, unit_us, status, source_confirmed_at, hours_confirmed_at, created_at) "
        "VALUES (21, 'P1', 1, 'OT1', '车削', 'internal', NULL, NULL, NULL, 1800000000, 900000000, 'active', ?, ?, ?)",
        (_STAMP, _STAMP, _STAMP),
    )
    tpl_ref, tpl_rev = conn.execute(
        "SELECT ref, revision FROM WorkbenchEntityRefs WHERE kind='template_operation' AND entity_key='21' AND active=1"
    ).fetchone()
    mat_refs = {
        row["entity_key"]: row["ref"]
        for row in conn.execute(
            "SELECT entity_key, ref FROM WorkbenchEntityRefs WHERE kind='material' AND active=1"
        ).fetchall()
    }
    conn.commit()
    return str(tpl_ref), int(tpl_rev), mat_refs


def _create_root_batch(conn: Any, batch_id: str, quantity: int, tpl_ref: str, tpl_rev: int) -> Tuple[str, str]:
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        "INSERT INTO Batches(batch_id, part_no, part_name, quantity, due_date, priority, ready_status, "
        "ready_date, remark, plan_code, pinned, created_at, updated_at) "
        "VALUES (?, 'P1', '传动轴', ?, '2026-10-25', 'normal', 'no', NULL, 'fuzz', NULL, 0, ?, ?)",
        (batch_id, quantity, _STAMP, _STAMP),
    )
    cur = conn.execute(
        "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_id, op_type_name, "
        "source, machine_id, operator_id, supplier_id, setup_us, unit_us, ext_us, created_at) "
        "VALUES (?, ?, 1, 'OT1', '车削', 'internal', 'M1', 'O1', NULL, 1800000000, 900000000, NULL, ?)",
        (f"{batch_id}_01", batch_id, _STAMP),
    )
    op_id = int(cur.lastrowid)
    batch_ref = str(
        conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind='batch' AND entity_key=? AND active=1",
            (batch_id,),
        ).fetchone()[0]
    )
    op_ref = WorkbenchPlanIdentityRepository(conn).operation_refs_by_ids([op_id])[op_id]
    WorkbenchTemplateLineageRepository(conn).append_origin(op_ref, tpl_ref, tpl_rev, source_eligible=True)
    conn.commit()
    return batch_ref, op_ref


def _read_tree_state(conn: Any) -> Tuple[Dict[str, Tuple[int, str]], Dict[str, Dict[str, Dict[str, Any]]]]:
    """Direct SQL read of Batches, BatchMaterials and BatchMaterialArrivals with canonical triple assertions."""
    batches: Dict[str, Tuple[int, str]] = {}
    for row in conn.execute("SELECT batch_id, quantity, ready_status FROM Batches").fetchall():
        batches[row["batch_id"]] = (int(row["quantity"]), str(row["ready_status"]))

    arrivals_by_req: Dict[int, List[Tuple[int, str, ExactQty, Optional[int]]]] = defaultdict(list)
    for row in conn.execute(
        "SELECT id, requirement_id, arrival_date, qty_micro, qty_rem, qty_den, origin_id "
        "FROM BatchMaterialArrivals ORDER BY id"
    ).fetchall():
        qty = _exact_from_tri(int(row["qty_micro"]), int(row["qty_rem"]), int(row["qty_den"]))
        origin = None if row["origin_id"] is None else int(row["origin_id"])
        arrivals_by_req[int(row["requirement_id"])].append((int(row["id"]), str(row["arrival_date"]), qty, origin))

    stage_by_req: Dict[int, int] = {
        int(row["requirement_id"]): int(row["operation_id"])
        for row in conn.execute("SELECT requirement_id, operation_id FROM BatchMaterialStages").fetchall()
    }

    materials_by_batch: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
    for row in conn.execute(
        "SELECT id, batch_id, material_id, required_micro, required_rem, required_den, "
        "available_micro, available_rem, available_den, ready_status, reviewed_batch_quantity, quantity_review_required "
        "FROM BatchMaterials ORDER BY id"
    ).fetchall():
        req_id = int(row["id"])
        required = _exact_from_tri(int(row["required_micro"]), int(row["required_rem"]), int(row["required_den"]))
        available = _exact_from_tri(int(row["available_micro"]), int(row["available_rem"]), int(row["available_den"]))
        materials_by_batch[str(row["batch_id"])][str(row["material_id"])] = {
            "id": req_id,
            "required": required,
            "required_frac": _frac_from_tri(
                int(row["required_micro"]), int(row["required_rem"]), int(row["required_den"])
            ),
            "available": available,
            "operation_id": stage_by_req.get(req_id),
            "arrivals": arrivals_by_req[req_id],
        }
    return batches, materials_by_batch


def _assert_tree_conservation(
    conn: Any,
    root_qty: int,
    expected_required: Mapping[str, ExactQty],
    expected_available: Mapping[str, ExactQty],
    expected_day_totals: Mapping[str, Mapping[str, ExactQty]],
) -> Tuple[Dict[str, Tuple[int, str]], Dict[str, Dict[str, Dict[str, Any]]]]:
    batches, mats_by_batch = _read_tree_state(conn)
    assert sum(qty for qty, _status in batches.values()) == root_qty

    actual_required: Dict[str, ExactQty] = defaultdict(lambda: ExactQty.ZERO)
    actual_available: Dict[str, ExactQty] = defaultdict(lambda: ExactQty.ZERO)
    actual_days: Dict[str, Dict[str, ExactQty]] = defaultdict(dict)

    for per_mat in mats_by_batch.values():
        for mat_id, info in per_mat.items():
            actual_required[mat_id] = actual_required[mat_id] + info["required"]
            actual_available[mat_id] = actual_available[mat_id] + info["available"]
            day_map = actual_days[mat_id]
            for _aid, day, qty, _origin in info["arrivals"]:
                day_map[day] = day_map.get(day, ExactQty.ZERO) + qty

    assert set(actual_required) == set(expected_required)
    for mat_id in expected_required:
        assert actual_required[mat_id] == expected_required[mat_id]
        assert actual_available[mat_id] == expected_available[mat_id]
        expected_non_zero = {d: q for d, q in expected_day_totals[mat_id].items() if not q.is_zero}
        assert actual_days[mat_id] == expected_non_zero
    return batches, mats_by_batch


def _apply_materials(
    conn: Any, reader: WorkbenchBatchQueryService, batch_ref: str, raw_payload: Dict[str, Any]
) -> None:
    normalized = normalize_material_changes(raw_payload)
    extra_refs = tuple(item["material_ref"] for item in normalized["rows"])
    conn.execute("BEGIN IMMEDIATE")
    scope = BatchFactScope(
        reader.facts,
        command=True,
        mode="single_materials",
        target_ref=batch_ref,
        extra_refs=extra_refs,
    )
    try:
        WorkbenchBatchMaterialService(conn).apply_normalized(scope, batch_ref, normalized)
    finally:
        scope.clear()
    conn.commit()


def _batch_op_ref(conn: Any, batch_id: str) -> str:
    op_id = int(
        conn.execute("SELECT id FROM BatchOperations WHERE batch_id=? ORDER BY seq LIMIT 1", (batch_id,)).fetchone()[0]
    )
    return WorkbenchPlanIdentityRepository(conn).operation_refs_by_ids([op_id])[op_id]


def _update_day_expected(day_map: Dict[str, ExactQty], day: str, delta: ExactQty, *, add: bool) -> None:
    if add:
        day_map[day] = day_map.get(day, ExactQty.ZERO) + delta
        return
    updated = day_map[day] - delta
    if updated.is_zero:
        del day_map[day]
    else:
        day_map[day] = updated


def _build_initial_materials(
    rng: random.Random,
    root_qty: int,
    tree_idx: int,
    mat_refs: Mapping[str, str],
    op_ref: str,
    stats: Dict[str, int],
) -> Tuple[List[Dict[str, Any]], Dict[str, ExactQty], Dict[str, ExactQty], Dict[str, Dict[str, ExactQty]]]:
    n_reqs = 2 if tree_idx % 10 == 0 else rng.randint(1, 3)
    target_startable = rng.randint(6, root_qty)
    rows: List[Dict[str, Any]] = []
    expected_required: Dict[str, ExactQty] = {}
    expected_available: Dict[str, ExactQty] = {}
    expected_days: Dict[str, Dict[str, ExactQty]] = {}

    for req_idx in range(n_reqs):
        mat_id = _ALL_MATERIALS[req_idx]
        req_micro = rng.choice([1_000_000, 3_000_000, 30_000, 7, rng.randint(13, 15_000_000)])
        req_exact = ExactQty(req_micro)
        min_supply_frac = Fraction(req_micro * target_startable, root_qty)
        min_micro = (min_supply_frac.numerator + min_supply_frac.denominator - 1) // min_supply_frac.denominator

        no_arrivals_case = req_idx == n_reqs - 1 and n_reqs >= 2 and rng.random() < 0.3
        arrivals_payload: List[Dict[str, Any]] = []
        day_totals: Dict[str, ExactQty] = {}

        if no_arrivals_case:
            init_micro = min_micro + rng.randint(0, max(req_micro // 2, 10))
            stats["no_arrival_materials"] += 1
        else:
            if req_idx == 0 and rng.random() < 0.3:
                two_piece_frac = Fraction(req_micro * 2, root_qty)
                init_micro = (two_piece_frac.numerator + two_piece_frac.denominator - 1) // two_piece_frac.denominator
            elif rng.random() < 0.5:
                init_micro = 0
            else:
                init_micro = rng.randint(0, max(min_micro // 3, 1))

            need_arr_micro = max(min_micro - init_micro, 0) + max(req_micro // 4, 20) + rng.randint(10, 500_000)
            # Choose first arrival around 1.4x..2.6x of a 2-piece share so split #1 cuts it partially and split #2 often moves the remainder whole.
            two_piece_micro = max(1, (req_micro * 2) // root_qty)
            first_piece = min(
                max(2, int(two_piece_micro * rng.uniform(1.3, 2.4))),
                max(2, need_arr_micro - 2),
            )
            rem_micro = max(1, need_arr_micro - first_piece)

            if rng.random() < 0.45:
                # Same-day multi-entry arrivals
                split_a = max(1, rem_micro // 2)
                split_b = max(1, rem_micro - split_a)
                pieces = [
                    (_ACTIVE_DAYS[0], first_piece),
                    (_ACTIVE_DAYS[1], split_a),
                    (_ACTIVE_DAYS[1], split_b),
                ]
                stats["same_day_multi_arrivals"] += 1
            else:
                n_extra = rng.randint(1, 2)
                pieces = [(_ACTIVE_DAYS[0], first_piece)]
                left = rem_micro
                for idx in range(n_extra):
                    amt = left if idx == n_extra - 1 else max(1, left // 2)
                    left = max(1, left - amt)
                    pieces.append((_ACTIVE_DAYS[idx + 1], amt))

            if rng.random() < 0.5:
                pieces.append((_FUTURE_DAY, rng.randint(1, 2_000_000)))
                stats["future_arrivals_untouched"] += 1

            for day, micro in pieces:
                arrivals_payload.append({"arrival_date": day, "quantity": _micro_to_input(micro)})
                _update_day_expected(day_totals, day, ExactQty(micro), add=True)

        rows.append(
            {
                "row_key": None,
                "material_ref": mat_refs[mat_id],
                "required_quantity": _micro_to_input(req_micro),
                "available_quantity": _micro_to_input(init_micro),
                "operation_ref": op_ref if (req_idx == 1 and rng.random() < 0.5) else None,
                "arrivals": arrivals_payload,
            }
        )
        expected_required[mat_id] = req_exact
        expected_available[mat_id] = ExactQty(init_micro)
        expected_days[mat_id] = day_totals

    return rows, expected_required, expected_available, expected_days


def _perform_split(
    conn: Any,
    reader: WorkbenchBatchQueryService,
    parent_code: str,
    parent_ref: str,
    take: int,
    expected_required: Mapping[str, ExactQty],
    expected_available: Mapping[str, ExactQty],
    expected_days: Mapping[str, Mapping[str, ExactQty]],
    root_qty: int,
    stats: Dict[str, int],
) -> Tuple[str, str]:
    before_batches, before_mats = _read_tree_state(conn)
    orig_qty = before_batches[parent_code][0]
    orig_req_fracs = {mat_id: info["required_frac"] for mat_id, info in before_mats[parent_code].items()}
    orig_future = {
        mat_id: sorted((aid, d, q, o) for aid, d, q, o in info["arrivals"] if d > _CUTOFF_DAY)
        for mat_id, info in before_mats[parent_code].items()
    }

    payload = normalize_split({"as_of_date": _CUTOFF_DAY, "quantity": take})
    conn.execute("BEGIN IMMEDIATE")
    scope = BatchFactScope(reader.facts, command=True, mode="single_split", target_ref=parent_ref)
    try:
        split_svc = WorkbenchQuantitySplitService(conn)
        split_plan, _preview = split_svc.prepare_split(scope, parent_ref, payload)
        outcome = split_svc.apply_split(parent_ref, split_plan)
    finally:
        scope.clear()
    conn.commit()

    child_code = str(outcome.data["business_code"])
    child_ref = str(outcome.data["child_ref"])
    if take >= 2:
        stats["multi_piece_splits"] += 1

    after_batches, after_mats = _assert_tree_conservation(
        conn, root_qty, expected_required, expected_available, expected_days
    )
    source_qty = after_batches[parent_code][0]
    child_qty = after_batches[child_code][0]
    assert child_qty == take
    assert source_qty + child_qty == orig_qty

    # Oracle 2 (III-6): independent Fraction cross-multiplication ratio check (never calling scale_ratio)
    for mat_id, orig_frac in orig_req_fracs.items():
        source_frac = after_mats[parent_code][mat_id]["required_frac"]
        child_frac = after_mats[child_code][mat_id]["required_frac"]
        assert child_frac * orig_qty == orig_frac * child_qty
        assert source_frac + child_frac == orig_frac
        # Future arrivals after cutoff stay untouched on source and never leak to child
        assert all(d <= _CUTOFF_DAY for _aid, d, _q, _o in after_mats[child_code][mat_id]["arrivals"])
        after_future = sorted(
            (aid, d, q, o) for aid, d, q, o in after_mats[parent_code][mat_id]["arrivals"] if d > _CUTOFF_DAY
        )
        assert after_future == orig_future[mat_id]

        # Oracle 2b (S2-R1-A01): row-level arrival identity & lineage delta conservation
        src = {aid: (d, q, o) for aid, d, q, o in before_mats[parent_code][mat_id]["arrivals"]}
        kept = {aid: (d, q, o) for aid, d, q, o in after_mats[parent_code][mat_id]["arrivals"]}
        child_rows = after_mats[child_code][mat_id]["arrivals"]
        assert kept.keys() <= src.keys()
        expected_child: TypingCounter[Tuple[str, ExactQty, Optional[int]]] = Counter()
        for aid, (d, q, o) in src.items():
            if aid in kept:
                k_day, left, k_origin = kept[aid]
                assert k_day == d and ExactQty.ZERO < left <= q
                if o is None and left < q:
                    assert k_origin is not None
                    assert (k_origin, d, q - left, k_origin) in child_rows
                    eff_o: Optional[int] = k_origin
                    stats["first_cut_new_origins"] += 1
                else:
                    assert k_origin == o
                    eff_o = o
                moved_qty = q - left
            else:
                moved_qty = q
                eff_o = o
                if o is not None:
                    stats["whole_moved_with_origin"] += 1
            if not moved_qty.is_zero:
                expected_child[(d, moved_qty, eff_o)] += 1
        assert expected_child == Counter((d, q, o) for _cid, d, q, o in child_rows)

    return child_code, child_ref


def _perform_unsplit(
    conn: Any,
    reader: WorkbenchBatchQueryService,
    parent_code: str,
    parent_ref: str,
    child_code: str,
    child_ref: str,
    expected_required: Mapping[str, ExactQty],
    expected_available: Mapping[str, ExactQty],
    expected_days: Mapping[str, Mapping[str, ExactQty]],
    root_qty: int,
    stats: Dict[str, int],
) -> None:
    _before_batches, before_mats = _read_tree_state(conn)
    parent_before = before_mats[parent_code]
    child_before = before_mats[child_code]
    all_mats = set(parent_before) | set(child_before)

    conn.execute("BEGIN IMMEDIATE")
    scope = BatchFactScope(reader.facts, command=True, mode="single_unsplit", target_ref=child_ref)
    try:
        unsplit_svc = WorkbenchQuantityUnsplitService(conn)
        unsplit_plan, preview = unsplit_svc.prepare_unsplit(scope, child_ref)
        unsplit_svc.apply_unsplit(child_ref, unsplit_plan)
    finally:
        scope.clear()
    conn.commit()

    after_batches, after_mats = _assert_tree_conservation(
        conn, root_qty, expected_required, expected_available, expected_days
    )
    assert child_code not in after_batches
    assert after_batches[parent_code][1] == preview["parent_ready_status"]

    # Oracle 4a: unsplit preview parent_display_ready_status matches real detail query after commit
    with reader.facts.detached_read_snapshot(mode="single_template", target_ref=parent_ref) as detail_scope:
        detail = reader.detail(detail_scope, parent_ref)
    assert detail["display_ready_status"] == preview["parent_display_ready_status"]
    if any(item["review_required"] for item in preview["materials"]):
        assert preview["parent_ready_status"] == "no"
        assert preview["parent_display_ready_status"] is None
        stats["unreviewed_unsplit_display_none"] += 1
    else:
        assert preview["parent_display_ready_status"] == preview["parent_ready_status"]
        stats["reviewed_unsplit_display_status"] += 1

    # Oracle 4b: same-origin merge PK & lineage law
    for mat_id in all_mats:
        p_arr = parent_before[mat_id]["arrivals"] if mat_id in parent_before else []
        c_arr = child_before[mat_id]["arrivals"] if mat_id in child_before else []
        after_arr = after_mats[parent_code][mat_id]["arrivals"]

        non_null_keys = [(d, o) for _aid, d, _q, o in after_arr if o is not None]
        assert len(non_null_keys) == len(set(non_null_keys))
        after_by_key = {(d, o): (aid, q) for aid, d, q, o in after_arr if o is not None}

        p_groups: Dict[Tuple[str, int], List[Tuple[int, ExactQty]]] = defaultdict(list)
        for aid, d, q, o in p_arr:
            if o is not None:
                p_groups[(d, o)].append((aid, q))
        c_groups: Dict[Tuple[str, int], List[Tuple[int, ExactQty]]] = defaultdict(list)
        for aid, d, q, o in c_arr:
            if o is not None:
                c_groups[(d, o)].append((aid, q))

        for key in set(p_groups) | set(c_groups):
            assert key in after_by_key
            after_id, after_qty = after_by_key[key]
            p_rows = p_groups.get(key, ())
            c_rows = c_groups.get(key, ())
            expected_qty = sum((q for _i, q in p_rows), ExactQty.ZERO) + sum((q for _i, q in c_rows), ExactQty.ZERO)
            assert after_qty == expected_qty
            if p_rows and c_rows:
                stats["same_origin_merges"] += 1
                assert after_id == min(aid for aid, _q in p_rows)
            elif c_rows:
                stats["whole_moved_returned"] += 1
            else:
                assert after_id == min(aid for aid, _q in p_rows)

        expected_nulls = Counter((d, q) for _aid, d, q, o in p_arr if o is None) + Counter(
            (d, q) for _aid, d, q, o in c_arr if o is None
        )
        actual_nulls = Counter((d, q) for _aid, d, q, o in after_arr if o is None)
        assert actual_nulls == expected_nulls


def _edit_arrival_on_card(
    conn: Any,
    reader: WorkbenchBatchQueryService,
    batch_code: str,
    batch_ref: str,
    mat_id: str,
    mat_ref: str,
    target_arrival_id: int,
    *,
    new_date: str,
    new_qty_micro: Optional[int],
) -> None:
    _batches, mats_by_batch = _read_tree_state(conn)
    req_info = mats_by_batch[batch_code][mat_id]
    op_ref = None if req_info["operation_id"] is None else _batch_op_ref(conn, batch_code)
    arrivals_payload: List[Dict[str, Any]] = []
    for aid, day, _qty, _origin in req_info["arrivals"]:
        entry: Dict[str, Any] = {
            "arrival_key": material_row_key(batch_ref, aid),
            "arrival_date": new_date if aid == target_arrival_id else day,
        }
        if aid == target_arrival_id and new_qty_micro is not None:
            entry["quantity"] = _micro_to_input(new_qty_micro)
        arrivals_payload.append(entry)
    _apply_materials(
        conn,
        reader,
        batch_ref,
        {
            "rows": [
                {
                    "row_key": material_row_key(batch_ref, req_info["id"]),
                    "material_ref": mat_ref,
                    "operation_ref": op_ref,
                    "arrivals": arrivals_payload,
                }
            ],
            "removed_keys": [],
        },
    )


def _delete_root_batch(conn: Any, root_code: str, root_ref: str) -> None:
    conn.execute("BEGIN IMMEDIATE")
    WorkbenchBatchService(conn).apply_prepared(BatchChange("delete", root_code, root_ref, {}))
    conn.commit()


def test_real_service_seven_card_200_trees_fuzz(tmp_path: Path) -> None:
    db_path = clone_schema_db(tmp_path / "seven_card_fuzz.db")
    rng = random.Random(20261228)
    stats: Dict[str, int] = {
        "trees": 0,
        "multi_piece_splits": 0,
        "first_cut_new_origins": 0,
        "whole_moved_with_origin": 0,
        "unbroken_lineage_restored_materials": 0,
        "same_origin_merges": 0,
        "whole_moved_returned": 0,
        "manual_qty_clears_origin": 0,
        "date_shift_preserved_origin": 0,
        "unreviewed_unsplit_display_none": 0,
        "reviewed_unsplit_display_status": 0,
        "no_arrival_materials": 0,
        "same_day_multi_arrivals": 0,
        "future_arrivals_untouched": 0,
    }

    with closing(open_test_connection(str(db_path))) as conn:
        tpl_ref, tpl_rev, mat_refs = _seed_catalog(conn)
        reader = WorkbenchBatchQueryService(conn, as_of=_AS_OF)
        split_svc = WorkbenchQuantitySplitService(conn)

        for tree_idx in range(200):
            root_code = f"FZ{tree_idx:03d}"
            root_qty = rng.choice([7, 9, 11, 13, 17, 19, 23, 29])
            root_ref, root_op_ref = _create_root_batch(conn, root_code, root_qty, tpl_ref, tpl_rev)

            init_rows, expected_required, expected_available, expected_days = _build_initial_materials(
                rng, root_qty, tree_idx, mat_refs, root_op_ref, stats
            )
            _apply_materials(conn, reader, root_ref, {"rows": init_rows, "removed_keys": []})
            _init_batches, init_mats = _assert_tree_conservation(
                conn, root_qty, expected_required, expected_available, expected_days
            )
            initial_bags = {
                m: Counter((d, q) for _i, d, q, _o in v["arrivals"]) for m, v in init_mats[root_code].items()
            }

            # Tree structure: code -> (ref, parent_code, depth)
            cards: Dict[str, Tuple[str, Optional[str], int]] = {root_code: (root_ref, None, 0)}
            direct_children: Dict[str, int] = {root_code: 0}
            rem_l1 = 3

            while len(cards) < 7:
                candidates = [
                    code
                    for code, (_ref, _parent, depth) in cards.items()
                    if (depth == 0 and direct_children[code] < 3) or (depth == 1 and direct_children[code] < 1)
                ]
                parent_code = rng.choice(candidates)
                parent_ref, _p_parent, depth = cards[parent_code]

                with reader.facts.detached_read_snapshot(mode="single_split", target_ref=parent_ref) as probe_scope:
                    _sp, probe = split_svc.prepare_split(
                        probe_scope, parent_ref, {"as_of_date": _CUTOFF_DAY, "quantity": None}
                    )
                max_qty = int(probe["maximum_quantity"])
                if depth == 0:
                    max_take = max_qty - 2 * (rem_l1 - 1)
                    assert max_take >= 2
                    take = rng.randint(2, max_take)
                    rem_l1 -= 1
                else:
                    assert max_qty >= 1
                    take = rng.randint(1, max_qty)

                child_code, child_ref = _perform_split(
                    conn,
                    reader,
                    parent_code,
                    parent_ref,
                    take,
                    expected_required,
                    expected_available,
                    expected_days,
                    root_qty,
                    stats,
                )
                cards[child_code] = (child_ref, parent_code, depth + 1)
                direct_children[parent_code] += 1
                direct_children[child_code] = 0

            assert len(cards) == 7
            assert sum(1 for _r, _p, d in cards.values() if d == 0) == 1
            assert sum(1 for _r, _p, d in cards.values() if d == 1) == 3
            assert sum(1 for _r, _p, d in cards.values() if d == 2) == 3

            # Mid-tree real-weight manual quantity edit on a non-root card: clears origin_id to NULL
            if rng.random() < 0.35:
                _b, mats_now = _read_tree_state(conn)
                targets: List[Tuple[str, str, int, str, ExactQty, Optional[int]]] = [
                    (code, mat_id, aid, day, qty, origin)
                    for code in cards
                    if code != root_code
                    for mat_id, info in mats_now[code].items()
                    for aid, day, qty, origin in info["arrivals"]
                ]
                if targets:
                    t_code, t_mat, t_aid, t_day, t_old_qty, _t_origin = rng.choice(targets)
                    new_micro = t_old_qty.micro + rng.randint(1, 200_000)
                    new_exact = ExactQty(new_micro)
                    assert new_exact != t_old_qty
                    _edit_arrival_on_card(
                        conn,
                        reader,
                        t_code,
                        cards[t_code][0],
                        t_mat,
                        mat_refs[t_mat],
                        t_aid,
                        new_date=t_day,
                        new_qty_micro=new_micro,
                    )
                    # Oracle 5: explicit real-weight quantity edit MUST clear origin_id to NULL in DB
                    row_after = conn.execute(
                        "SELECT qty_micro, qty_rem, qty_den, origin_id FROM BatchMaterialArrivals WHERE id=?",
                        (t_aid,),
                    ).fetchone()
                    assert row_after is not None
                    assert row_after["origin_id"] is None
                    assert (
                        _exact_from_tri(
                            int(row_after["qty_micro"]), int(row_after["qty_rem"]), int(row_after["qty_den"])
                        )
                        == new_exact
                    )
                    _update_day_expected(expected_days[t_mat], t_day, t_old_qty, add=False)
                    _update_day_expected(expected_days[t_mat], t_day, new_exact, add=True)
                    initial_bags.pop(t_mat, None)
                    stats["manual_qty_clears_origin"] += 1
                    _assert_tree_conservation(conn, root_qty, expected_required, expected_available, expected_days)

            # In every 10th tree, add child-only MAT3 on one L2 leaf so unsplit exercises unreviewed display=None branch
            if tree_idx % 10 == 0 and "MAT3" not in expected_required:
                l2_leaf = next(code for code, (_r, _p, d) in cards.items() if d == 2)
                _apply_materials(
                    conn,
                    reader,
                    cards[l2_leaf][0],
                    {
                        "rows": [
                            {
                                "row_key": None,
                                "material_ref": mat_refs["MAT3"],
                                "required_quantity": 2.0,
                                "available_quantity": 2.0,
                                "operation_ref": None,
                                "arrivals": [],
                            }
                        ],
                        "removed_keys": [],
                    },
                )
                expected_required["MAT3"] = ExactQty(2_000_000)
                expected_available["MAT3"] = ExactQty(2_000_000)
                expected_days["MAT3"] = {}
                initial_bags.pop("MAT3", None)

            # Unsplit all 6 cards back to root in random valid leaf order, exercising date-shift preserving origin_id
            while len(cards) > 1:
                active_parents: Set[str] = {p for _r, p, _d in cards.values() if p is not None}
                leaves = [code for code in cards if code != root_code and code not in active_parents]
                leaf_code = rng.choice(leaves)
                leaf_ref, parent_code, _leaf_depth = cards[leaf_code]
                assert parent_code is not None
                parent_ref = cards[parent_code][0]

                shifted: List[Tuple[str, int, str]] = []
                remaining_l1_siblings = sum(
                    1 for code, (_r, p, _d) in cards.items() if p == root_code and code != leaf_code
                )
                if parent_code == root_code and remaining_l1_siblings >= 1:
                    _b, mats_now = _read_tree_state(conn)
                    for mat_id, c_info in mats_now[leaf_code].items():
                        if mat_id not in mats_now[parent_code]:
                            continue
                        p_origin_days = {
                            (d, o) for _aid, d, _q, o in mats_now[parent_code][mat_id]["arrivals"] if o is not None
                        }
                        for aid, day, qty, origin in c_info["arrivals"]:
                            if origin is not None and (day, origin) in p_origin_days and day != _ALT_SHIFT_DAY:
                                if rng.random() < 0.7:
                                    _edit_arrival_on_card(
                                        conn,
                                        reader,
                                        leaf_code,
                                        leaf_ref,
                                        mat_id,
                                        mat_refs[mat_id],
                                        aid,
                                        new_date=_ALT_SHIFT_DAY,
                                        new_qty_micro=None,
                                    )
                                    # Pure date shift omitting quantity MUST preserve exact qty and non-null origin_id
                                    row_after = conn.execute(
                                        "SELECT arrival_date, qty_micro, qty_rem, qty_den, origin_id "
                                        "FROM BatchMaterialArrivals WHERE id=?",
                                        (aid,),
                                    ).fetchone()
                                    assert row_after["arrival_date"] == _ALT_SHIFT_DAY
                                    assert row_after["origin_id"] == origin
                                    assert (
                                        _exact_from_tri(
                                            int(row_after["qty_micro"]),
                                            int(row_after["qty_rem"]),
                                            int(row_after["qty_den"]),
                                        )
                                        == qty
                                    )
                                    _update_day_expected(expected_days[mat_id], day, qty, add=False)
                                    _update_day_expected(expected_days[mat_id], _ALT_SHIFT_DAY, qty, add=True)
                                    shifted.append((mat_id, origin, day))
                                    stats["date_shift_preserved_origin"] += 1
                                    break

                _perform_unsplit(
                    conn,
                    reader,
                    parent_code,
                    parent_ref,
                    leaf_code,
                    leaf_ref,
                    expected_required,
                    expected_available,
                    expected_days,
                    root_qty,
                    stats,
                )
                del cards[leaf_code]

                # Restore shifted row on root back to orig_day so root holds duplicate (orig_day, origin_id) for next unsplit
                for mat_id, origin, orig_day in shifted:
                    _b, mats_now = _read_tree_state(conn)
                    candidates_rows = [
                        (aid, qty)
                        for aid, d, qty, o in mats_now[root_code][mat_id]["arrivals"]
                        if d == _ALT_SHIFT_DAY and o == origin
                    ]
                    assert len(candidates_rows) == 1
                    r_aid, r_qty = candidates_rows[0]
                    _edit_arrival_on_card(
                        conn,
                        reader,
                        root_code,
                        root_ref,
                        mat_id,
                        mat_refs[mat_id],
                        r_aid,
                        new_date=orig_day,
                        new_qty_micro=None,
                    )
                    _update_day_expected(expected_days[mat_id], _ALT_SHIFT_DAY, r_qty, add=False)
                    _update_day_expected(expected_days[mat_id], orig_day, r_qty, add=True)

            # Final root reconciliation
            final_batches, final_mats = _assert_tree_conservation(
                conn, root_qty, expected_required, expected_available, expected_days
            )
            assert set(final_batches) == {root_code}
            assert final_batches[root_code][0] == root_qty
            for mat_id in expected_required:
                non_null = [(d, o) for _i, d, _q, o in final_mats[root_code][mat_id]["arrivals"] if o is not None]
                assert len(non_null) == len(set(non_null))
            for mat_id, expected_bag in initial_bags.items():
                assert Counter((d, q) for _i, d, q, _o in final_mats[root_code][mat_id]["arrivals"]) == expected_bag
                stats["unbroken_lineage_restored_materials"] += 1

            _delete_root_batch(conn, root_code, root_ref)
            stats["trees"] += 1

    # Anti-vacuously-true hard hit assertions
    assert stats["trees"] == 200
    assert stats["multi_piece_splits"] > 0
    assert stats["first_cut_new_origins"] > 0
    assert stats["whole_moved_with_origin"] > 0
    assert stats["unbroken_lineage_restored_materials"] > 0
    assert stats["same_origin_merges"] > 0
    assert stats["whole_moved_returned"] > 0
    assert stats["manual_qty_clears_origin"] > 0
    assert stats["date_shift_preserved_origin"] > 0
    assert stats["unreviewed_unsplit_display_none"] > 0
    assert stats["reviewed_unsplit_display_status"] > 0
    assert stats["no_arrival_materials"] > 0
    assert stats["same_day_multi_arrivals"] > 0
    assert stats["future_arrivals_untouched"] > 0


def test_real_service_manual_edit_breaks_lineage_in_both_unsplit_orders(tmp_path: Path) -> None:
    """Real-service lineage break: split -> real-weight edit parent (clears origin_id) -> split again ->
    unsplit in both orders must never falsely merge the edited row with the old lineage."""
    for order_idx, unsplit_first in enumerate(("first", "second")):
        db_path = clone_schema_db(tmp_path / f"lineage_break_{order_idx}.db")
        with closing(open_test_connection(str(db_path))) as conn:
            tpl_ref, tpl_rev, mat_refs = _seed_catalog(conn)
            reader = WorkbenchBatchQueryService(conn, as_of=_AS_OF)
            root_ref, _op_ref = _create_root_batch(conn, "LB01", 9, tpl_ref, tpl_rev)
            _apply_materials(
                conn,
                reader,
                root_ref,
                {
                    "rows": [
                        {
                            "row_key": None,
                            "material_ref": mat_refs["MAT1"],
                            "required_quantity": 9.0,
                            "available_quantity": 0.0,
                            "operation_ref": None,
                            "arrivals": [{"arrival_date": "2026-10-05", "quantity": 9.0}],
                        }
                    ],
                    "removed_keys": [],
                },
            )
            exp_req = {"MAT1": ExactQty(9_000_000)}
            exp_avail = {"MAT1": ExactQty.ZERO}
            exp_days = {"MAT1": {"2026-10-05": ExactQty(9_000_000)}}
            local_stats: Dict[str, int] = defaultdict(int)

            c1_code, c1_ref = _perform_split(
                conn, reader, "LB01", root_ref, 3, exp_req, exp_avail, exp_days, 9, local_stats
            )
            _b, mats1 = _read_tree_state(conn)
            first_origin = mats1[c1_code]["MAT1"]["arrivals"][0][3]
            parent_arr_id = mats1["LB01"]["MAT1"]["arrivals"][0][0]
            assert first_origin is not None
            assert mats1["LB01"]["MAT1"]["arrivals"][0][3] == first_origin

            # Explicit real-weight quantity edit on parent half clears origin_id to NULL
            _edit_arrival_on_card(
                conn,
                reader,
                "LB01",
                root_ref,
                "MAT1",
                mat_refs["MAT1"],
                parent_arr_id,
                new_date="2026-10-05",
                new_qty_micro=6_500_000,
            )
            row_after_edit = conn.execute(
                "SELECT origin_id FROM BatchMaterialArrivals WHERE id=?", (parent_arr_id,)
            ).fetchone()
            assert row_after_edit["origin_id"] is None
            exp_days["MAT1"]["2026-10-05"] = ExactQty(9_500_000)

            # Second split establishes a brand new distinct origin_id on the edited parent row
            c2_code, c2_ref = _perform_split(
                conn, reader, "LB01", root_ref, 2, exp_req, exp_avail, exp_days, 9, local_stats
            )
            _b, mats2 = _read_tree_state(conn)
            second_origin = mats2[c2_code]["MAT1"]["arrivals"][0][3]
            assert second_origin is not None and second_origin != first_origin
            assert mats2["LB01"]["MAT1"]["arrivals"][0][3] == second_origin

            order = (
                ((c1_code, c1_ref), (c2_code, c2_ref))
                if unsplit_first == "first"
                else ((c2_code, c2_ref), (c1_code, c1_ref))
            )
            for child_code, child_ref in order:
                _perform_unsplit(
                    conn, reader, "LB01", root_ref, child_code, child_ref, exp_req, exp_avail, exp_days, 9, local_stats
                )

            _b, final_mats = _read_tree_state(conn)
            final_qtys = sorted(q for _aid, _d, q, _o in final_mats["LB01"]["MAT1"]["arrivals"])
            assert final_qtys == [ExactQty(3_000_000), ExactQty(6_500_000)]
