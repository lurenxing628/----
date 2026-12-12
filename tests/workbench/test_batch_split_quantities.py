"""拆批的数量与物料份额：拆批服务给出“可开工数量”（截至所选日全部用料够做几件）与“最多可拆数量”（原批至少留一件），留空
与填写都按后者核对；有料拆批按每条需求的十进制计量单位整份拆出，母批留余数，预检显示、写入与齐套用同一份分配，撤销按十进制
相加，任意合法撤销顺序（逐级、同级先撤旧卡）都回到原值。全部经公开预检、确认与详情回读。"""

from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal

import pytest

from core.services.workbench.facts.source_revisions import read_source_revisions
from tests.workbench.batch_split_support import save_materials, split, split_preview, unsplit, update_batch
from tests.workbench.batch_support import assert_error, batch_database, detail, post, ref_for, state
from tests.workbench.test_batch_unsplit import _materials, _requirement

_batch_fixture = batch_database
_TODAY = date.today().isoformat()


def _amount(value):
    """数量的十进制读取口径：落库 REAL 回读成浮点后按它的最短文本取十进制。"""
    return Decimal(str(value))


def _days(arrivals):
    """各日到料合计（同一天可以有多笔流水）。"""
    days = defaultdict(Decimal)
    for item in arrivals:
        days[item["arrival_date"]] += _amount(item["quantity"])
    return dict(days)


def _steel(client, ref):
    """详情里唯一一条钢板需求的（需求量、初始到料、各日到料合计）。"""
    row, = detail(client, ref)["data"]["materials"]["requirements"]
    return _amount(row["required_quantity"]), _amount(row["available_quantity"]), _days(row["arrivals"])


def _prepare(client, key, quantity, required, initial, arrivals=()):
    _materials(client.batch_conn, ("STEEL", "钢板"))
    update_batch(client, key + "-quantity-01", quantity=quantity)
    save_materials(client, ref_for(client), [_requirement(
        client, "STEEL", required_quantity=required, available_quantity=initial,
        arrivals=[{"arrival_date": _TODAY, "quantity": amount} for amount in arrivals])], key + "-materials-1")


def _split_conserved(client, source, key, quantity):
    """拆一刀：预检给的两份需求、初始到料、各日到料加起来正好是拆前原值，详情回读与预检同一份分配。"""
    before = _steel(client, source)
    plan, outcome = split(client, source, key, quantity=quantity)
    share, = plan["materials"]
    shown = [(_amount(share[side + "_required"]), _amount(share[side + "_available"]), _days(share[side + "_arrivals"]))
             for side in ("source", "child")]
    assert [_steel(client, ref) for ref in (source, outcome["child_ref"])] == shown
    (source_required, source_initial, source_days), (child_required, child_initial, child_days) = shown
    assert (source_required + child_required, source_initial + child_initial) == before[:2]
    assert {day: source_days.get(day, 0) + child_days.get(day, 0) for day in before[2]} == before[2]
    return outcome["child_ref"]


@pytest.mark.parametrize("quantity, required, initial, arrivals, steps", [
    # 7 件需 0.12，初始 0.01、当天另到 0.11：拆 1 件再撤销。
    (7, 0.12, 0.01, (0.11,), (("split", "main", 1, "a"), ("unsplit", "a"))),
    # 6 件需 0.7：主批拆 3 件、分卡再拆 1 件，先撤子卡再撤分卡。
    (6, 0.7, 0.7, (), (("split", "main", 3, "a"), ("split", "a", 1, "b"), ("unsplit", "b"), ("unsplit", "a"))),
    # 6 件需 0.2、初始 0.2：主批先拆 3 件、再拆 1 件，先撤第一张、再撤第二张。
    (6, 0.2, 0.2, (), (("split", "main", 3, "a"), ("split", "main", 1, "b"), ("unsplit", "a"), ("unsplit", "b"))),
    # 3 件需 1、当日到料 1：拆 1 件再撤销。
    (3, 1, 0, (1,), (("split", "main", 1, "a"), ("unsplit", "a"))),
    # 6 位小数 8 件需 0.833333：拆出分卡、子卡与第二张分卡，先撤子卡再撤首卡、最后撤次卡，十进制精确还原。
    (8, 0.833333, 0.833333, (), (
        ("split", "main", 2, "a"), ("split", "a", 1, "a1"), ("split", "main", 1, "b"),
        ("unsplit", "a1"), ("unsplit", "a"), ("unsplit", "b"))),
], ids=[
    "one-split",
    "nested-cards",
    "siblings-oldest-first",
    "thirds",
    "six-decimal-nested-siblings-oldest-first",
])
def test_split_shares_return_exactly_in_every_legal_unsplit_order(batch_client, quantity, required, initial, arrivals, steps):
    client = batch_client
    _prepare(client, "conserve", quantity, required, initial, arrivals)
    cards = {"main": ref_for(client)}
    original = _steel(client, cards["main"])
    assert original == (_amount(required), _amount(initial), {_TODAY: _amount(arrivals[0])} if arrivals else {})
    for index, step in enumerate(steps):
        key = "conserve-step-" + str(index).zfill(4)
        if step[0] == "split":
            _kind, source, count, card = step
            cards[card] = _split_conserved(client, cards[source], key, count)
        else:
            unsplit(client, cards[step[1]], key)
    assert _steel(client, cards["main"]) == original
    assert detail(client, cards["main"])["data"]["fields"]["quantity"] == quantity


def test_shares_that_cover_together_across_initial_and_dated_stock_still_read_ready(batch_client):
    """7 件需 2.37、初始 0.02、当天另到 2.37，拆 2 件：新卡的需求由初始到料与当天到料合起来覆盖，两批都显示齐套。"""
    client = batch_client
    _prepare(client, "cover", 7, 2.37, 0.02, (2.37,))
    child = _split_conserved(client, ref_for(client), "cover-split-0000001", 2)
    for ref in (ref_for(client), child):
        entity = detail(client, ref)["data"]
        assert (entity["fields"]["ready_status"], entity["display_ready_status"]) == ("yes", "yes"), entity["business_code"]


def test_a_blank_quantity_takes_the_most_that_can_be_split_and_both_numbers_are_given(batch_client):
    """原批 10 件、物料够 10 件：可开工 10 件，原批至少留一件，最多可拆 9 件；留空就拆 9 件，填 10 件被拒，拒绝说明两个数。
    分卡 9 件、料够 9 件，留空拆 8 件。"""
    client = batch_client
    _prepare(client, "blank", 10, 10, 10)
    main = ref_for(client)
    before = state(client)
    error = assert_error(split_preview(client, main, {"quantity": 10}), "constraint_conflict", 409)["error"]
    assert error["message"] == f"按 {_TODAY} 前的到料可开工 10 件；原批 10 件要至少留 1 件，最多可拆 9 件。"
    assert state(client) == before

    plan, outcome = split(client, main, "blank-split-main-0001")
    assert {key: plan[key] for key in ("startable_quantity", "maximum_quantity", "quantity", "remaining_quantity")} == {
        "startable_quantity": 10, "maximum_quantity": 9, "quantity": 9, "remaining_quantity": 1}
    plan, _outcome = split(client, outcome["child_ref"], "blank-split-card-0001")
    assert (plan["startable_quantity"], plan["maximum_quantity"], plan["quantity"]) == (9, 8, 8)


def test_without_materials_there_is_no_startable_quantity(batch_client):
    client = batch_client
    update_batch(client, "plain-quantity-000001", quantity=6)
    plan, _outcome = split(client, ref_for(client), "plain-split-00000001", quantity=2)
    assert (plan["has_materials"], plan["startable_quantity"], plan["maximum_quantity"]) == (False, None, 5)


def test_zero_child_required_share_points_at_quantity_and_larger_split_succeeds(batch_client):
    """2000 件需 0.001 拆 1 件按 6 位小数向下取整份额为 0，422 指向唯一可改的 quantity 字段；拆 2 件正常守恒拆分，
    且母批含晚于拆批日的分日到料、子卡未动用任何分日到料时不重写母批分日到料表。"""
    client, conn = batch_client, batch_client.batch_conn
    future_day = (date.today() + timedelta(days=1)).isoformat()
    _materials(conn, ("STEEL", "钢板"))
    update_batch(client, "zero-share-quantity-01", quantity=2000)
    main = ref_for(client)
    save_materials(
        client,
        main,
        [_requirement(
            client, "STEEL", required_quantity=0.001, available_quantity=0.001,
            arrivals=[{"arrival_date": future_day, "quantity": 0.005}],
        )],
        "zero-share-materials-1",
    )
    before = state(client)
    error = assert_error(split_preview(client, main, {"quantity": 1}), "invalid_input", 422)["error"]
    expected = "拆出数量过少，按比例分到的物料需求量为 0，请增加拆出数量。"
    assert error["message"] == expected
    assert error["fields"] == [{"path": "quantity", "message": expected}]
    assert state(client) == before

    rev_before = read_source_revisions(conn, ("batch_material_arrivals",))["batch_material_arrivals"]
    child = _split_conserved(client, main, "zero-share-split-001", 2)
    assert _steel(client, child) == (Decimal("0.000001"), Decimal("0.000001"), {})
    assert _steel(client, main) == (Decimal("0.000999"), Decimal("0.000999"), {future_day: Decimal("0.005")})
    assert read_source_revisions(conn, ("batch_material_arrivals",))["batch_material_arrivals"] == rev_before


def test_unsplit_merged_arrivals_over_200_remain_editable_losslessly_without_growing_past_stored(batch_client):
    """5 件需 199、连续 200 天每天到料 1 拆出 2 件再撤销后父批共有 201 笔到料流水：
    ① 省略 arrivals 改需求量 200 且 201 笔原样保留；② 带回 201 笔改其中 1 笔数量 200；
    ③ 试图再增至 202 笔返回 422 rows.0.arrivals。"""
    client, conn = batch_client, batch_client.batch_conn
    _materials(conn, ("STEEL", "钢板"))
    main = ref_for(client)
    base_day = date.today()
    dated_arrivals = [
        {"arrival_date": (base_day - timedelta(days=199 - offset)).isoformat(), "quantity": 1}
        for offset in range(200)
    ]
    save_materials(
        client,
        main,
        [_requirement(client, "STEEL", required_quantity=199, available_quantity=0, arrivals=dated_arrivals)],
        "over200-seed-mat-001",
    )
    _plan, child = split(client, main, "over200-split-card-1", as_of_date=_TODAY, quantity=2)
    unsplit(client, child["child_ref"], "over200-unsplit-0001")

    after_unsplit = detail(client, main)["data"]
    row, = after_unsplit["materials"]["requirements"]
    assert len(row["arrivals"]) == 201
    merged_multiset = Counter((item["arrival_date"], item["quantity"]) for item in row["arrivals"])

    # 1) 省略 arrivals 仅改需求量为 198：返回 200 且 201 笔原样保留。
    omit_resp = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [{
                "row_key": row["row_key"],
                "material_ref": row["material_ref"],
                "required_quantity": 198,
                "available_quantity": row["available_quantity"],
                "operation_ref": row["operation_ref"],
            }],
        },
        context=after_unsplit["write_context"],
        key="over200-omit-arr-001",
        ref=main,
    )
    assert omit_resp.status_code == 200, omit_resp.get_json()
    after_omit = detail(client, main)["data"]
    row_after_omit, = after_omit["materials"]["requirements"]
    assert row_after_omit["required_quantity"] == 198
    assert len(row_after_omit["arrivals"]) == 201
    assert Counter((item["arrival_date"], item["quantity"]) for item in row_after_omit["arrivals"]) == merged_multiset

    # 2) 带回全部 201 笔并修改其中 1 笔数量：返回 200 且无损保存。
    edited_arrivals = [dict(item) for item in row_after_omit["arrivals"]]
    edited_arrivals[0]["quantity"] = 2
    edit_resp = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [{
                "row_key": row_after_omit["row_key"],
                "material_ref": row_after_omit["material_ref"],
                "required_quantity": 198,
                "available_quantity": row_after_omit["available_quantity"],
                "operation_ref": row_after_omit["operation_ref"],
                "arrivals": edited_arrivals,
            }],
        },
        context=after_omit["write_context"],
        key="over200-edit-arr-001",
        ref=main,
    )
    assert edit_resp.status_code == 200, edit_resp.get_json()
    after_edit = detail(client, main)["data"]
    row_after_edit, = after_edit["materials"]["requirements"]
    assert len(row_after_edit["arrivals"]) == 201
    assert Counter((item["arrival_date"], item["quantity"]) for item in row_after_edit["arrivals"]) == Counter(
        (item["arrival_date"], item["quantity"]) for item in edited_arrivals
    )

    # 3) 试图往 201 笔再追加到 202 笔：422 指向 rows.0.arrivals。
    too_many = [*edited_arrivals, {"arrival_date": _TODAY, "quantity": 1}]
    assert len(too_many) == 202
    grow_resp = post(
        client,
        "materials_update",
        {
            "removed_keys": [],
            "rows": [{
                "row_key": row_after_edit["row_key"],
                "material_ref": row_after_edit["material_ref"],
                "required_quantity": 198,
                "available_quantity": row_after_edit["available_quantity"],
                "operation_ref": row_after_edit["operation_ref"],
                "arrivals": too_many,
            }],
        },
        context=after_edit["write_context"],
        key="over200-grow-arr-001",
        ref=main,
    )
    err = assert_error(grow_resp, "invalid_input", 422)["error"]
    assert err["message"] == "每条需求最多登记 200 次到料。"
    assert err["fields"] == [{"path": "rows.0.arrivals", "message": "每条需求最多登记 200 次到料。"}]
