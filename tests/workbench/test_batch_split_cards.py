"""拆批按公司制度编号（Q/22SG.GC8.5-1-2018 6.2.2.2.8）：主批的分卡 -1/-2/-3、分卡的子卡 -A、子卡不再拆，层级只看拆批关系，
详情的拆批能力与拆批预检按同一个拆批门判；没有物料需求的批次按填的数量拆、齐套沿用原批；详情发布拆批关系与拆批、撤销拆批
两项能力，列表不发布。全部走公开路由。"""

from datetime import date

from core.infrastructure.transaction import TransactionManager
from core.models.batch import Batch
from core.services.workbench.batch.facts import BLOCKER_MESSAGES
from data.repositories.batch_material_stage_repo import BatchMaterialStageRepository
from data.repositories.batch_repo import BatchRepository
from tests.workbench.batch_split_support import (
    create_with_template_operations,
    reasons,
    split,
    split_preview,
    unsplit,
    update_batch,
)
from tests.workbench.batch_support import assert_error, batch_database, detail, list_data, ref_for, state

_batch_fixture = batch_database
_TODAY = date.today().isoformat()


def _rejected(client, ref, message, **payload):
    before = state(client)
    error = assert_error(split_preview(client, ref, payload), "constraint_conflict", 409)["error"]
    assert error["message"] == message
    assert state(client) == before


def _split_capability(client, ref):
    """详情发布的拆批能力位与阻断原因（None 表示可用）。"""
    entity = detail(client, ref)["data"]
    return entity["write_context"]["capabilities"]["batch.split_confirm"], reasons(entity).get("batch.split_confirm")


def _blocked_by_rule(client, ref, blocker):
    """层级不允许再拆：详情的拆批能力不可用，原因与拆批预检拒绝的是同一句。"""
    assert _split_capability(client, ref) == (False, BLOCKER_MESSAGES[blocker])
    _rejected(client, ref, BLOCKER_MESSAGES[blocker], quantity=1)


def test_main_batch_cards_take_the_first_free_number_up_to_three_and_a_number_frees_after_unsplit(batch_client):
    client = batch_client
    update_batch(client, "cards-quantity-000001", quantity=12)
    source = ref_for(client)
    codes = []
    for index in range(3):
        plan, outcome = split(client, source, "cards-split-00000" + str(index), quantity=1)
        assert (plan["child_code"], plan["child_tier"], plan["has_materials"], plan["can_confirm"]) == (
            "FREE-001-" + str(index + 1), "sub", False, True)
        assert outcome["child_ref"] == ref_for(client, key=plan["child_code"])
        codes.append(plan["child_code"])
    assert codes == ["FREE-001-1", "FREE-001-2", "FREE-001-3"]
    _blocked_by_rule(client, source, "split_cards_full")

    old_second = ref_for(client, key="FREE-001-2")
    unsplit(client, old_second, "cards-unsplit-000002")
    assert _split_capability(client, source) == (True, None)
    plan, outcome = split(client, source, "cards-split-again-02", quantity=1)
    assert plan["child_code"] == "FREE-001-2"
    assert outcome["child_ref"] == ref_for(client, key="FREE-001-2") != old_second


def test_a_card_splits_once_into_its_sub_card_a_and_a_sub_card_splits_no_further(batch_client):
    client = batch_client
    update_batch(client, "subcard-quantity-0001", quantity=12)
    _plan, card = split(client, ref_for(client), "subcard-split-card-01", quantity=4)
    plan, sub_card = split(client, card["child_ref"], "subcard-split-sub-001", quantity=2)
    assert (plan["source_code"], plan["child_code"], plan["child_tier"]) == ("FREE-001-1", "FREE-001-1-A", "child")
    assert sub_card["child_ref"] == ref_for(client, key="FREE-001-1-A")
    _blocked_by_rule(client, card["child_ref"], "split_sub_card_taken")
    _blocked_by_rule(client, sub_card["child_ref"], "split_child_card")

    unsplit(client, sub_card["child_ref"], "subcard-unsplit-sub-1")
    assert _split_capability(client, card["child_ref"]) == (True, None)


def test_a_rule_number_held_by_an_unrelated_batch_rejects_instead_of_skipping(batch_client):
    client, conn = batch_client, batch_client.batch_conn
    with TransactionManager(conn).transaction():
        BatchRepository(conn).create(Batch("FREE-001-1", "P1", quantity=2))
    _rejected(client, ref_for(client), "按制度这次应编为“FREE-001-1”，但这个批次号已被别的批次占用，没有拆分。请先处理那个批次的编号。",
              quantity=1)


def test_tiers_follow_split_relations_not_the_numbers_and_cards_keep_the_plan_code(batch_client):
    """旧式编号的拆批关系（FREE-001 → FREE-002）照样按关系判层级：FREE-002 是分卡，拆出子卡 FREE-002-A；主批照常从 -1 编起。"""
    client, conn = batch_client, batch_client.batch_conn
    create_with_template_operations(conn, Batch("FREE-002", "P1", part_name="part", quantity=5), "P1")
    with TransactionManager(conn).transaction():
        BatchMaterialStageRepository(conn).record_split("FREE-001", "FREE-002", 10, 5, _TODAY)
    plan, _outcome = split(client, ref_for(client, key="FREE-002"), "legacy-split-card-001", quantity=1)
    assert (plan["child_code"], plan["child_tier"]) == ("FREE-002-A", "child")
    plan, _outcome = split(client, ref_for(client), "legacy-split-main-001", quantity=1)
    assert (plan["child_code"], plan["child_tier"]) == ("FREE-001-1", "sub")

    create_with_template_operations(conn, Batch("JH01-P1", "P1", part_name="part", quantity=6, plan_code="JH01"), "P1")
    _plan, outcome = split(client, ref_for(client, key="JH01-P1"), "plan-code-split-0001", quantity=2)
    assert detail(client, outcome["child_ref"])["data"]["plan_code"] == "JH01"


def test_a_batch_without_materials_splits_by_the_entered_quantity_and_keeps_its_ready_flag(batch_client):
    client, conn = batch_client, batch_client.batch_conn
    update_batch(client, "nomat-fields-00000001", quantity=6, ready_status="yes", ready_date="2026-10-20")
    source = ref_for(client)
    before = state(client)
    for payload, message in (({}, "这个批次没有物料需求，请填写要拆出的数量。"),
                             ({"quantity": 6}, "拆出的数量要小于原批的 6 件。")):
        error = assert_error(split_preview(client, source, payload), "invalid_input", 422)["error"]
        assert error["fields"] == [{"path": "quantity", "message": message}]
    assert state(client) == before

    plan, outcome = split(client, source, "nomat-split-confirm-1", quantity=2)
    assert (plan["has_materials"], plan["materials"], plan["maximum_quantity"], plan["as_of_date"]) == (False, [], 5, _TODAY)
    assert (outcome["business_code"], outcome["quantity"], outcome["remaining_quantity"]) == ("FREE-001-1", 2, 4)
    child, parent = detail(client, outcome["child_ref"])["data"], detail(client, source)["data"]
    for entity, quantity in ((child, 2), (parent, 4)):
        assert (entity["fields"]["quantity"], entity["fields"]["ready_status"], entity["fields"]["ready_date"]) == (
            quantity, "yes", "2026-10-20")
    assert tuple(conn.execute(
        "SELECT original_quantity, split_quantity, allocation_date FROM BatchQuantitySplits WHERE child_batch_id='FREE-001-1'"
    ).fetchone()) == (6, 2, _TODAY)


def test_detail_publishes_split_lineage_and_both_capabilities_for_each_tier(batch_client):
    client, conn = batch_client, batch_client.batch_conn
    update_batch(client, "lineage-quantity-0001", quantity=12)
    main = ref_for(client)
    _plan, card = split(client, main, "lineage-split-card-01", quantity=4)
    _plan, sub_card = split(client, card["child_ref"], "lineage-split-sub-001", quantity=2)
    _plan, single = split(client, main, "lineage-split-single1", quantity=1)
    with TransactionManager(conn).transaction():
        BatchRepository(conn).create(Batch("EMPTY-001", "P1", quantity=3))

    entities = {code: detail(client, ref_for(client, key=code))["data"]
                for code in ("FREE-001", "FREE-001-1", "FREE-001-1-A", "FREE-001-2", "EMPTY-001", "B1")}
    card_ref, sub_ref, single_ref = card["child_ref"], sub_card["child_ref"], single["child_ref"]
    assert entities["FREE-001"]["split_lineage"] == {"tier": "main", "parent": None, "children": [
        {"ref": card_ref, "business_code": "FREE-001-1", "quantity": 4},
        {"ref": single_ref, "business_code": "FREE-001-2", "quantity": 1}]}
    # 卡的数量是拆出时的件数：FREE-001-1 拆出子卡后只剩 2 件，主批详情里仍记 4 件。
    assert entities["FREE-001-1"]["fields"]["quantity"] == 2
    assert entities["FREE-001-1"]["split_lineage"] == {"tier": "sub", "parent": {"ref": main, "business_code": "FREE-001"},
                                                       "children": [{"ref": sub_ref, "business_code": "FREE-001-1-A", "quantity": 2}]}
    assert entities["FREE-001-1-A"]["split_lineage"] == {"tier": "child", "parent": {"ref": card_ref, "business_code": "FREE-001-1"},
                                                         "children": []}
    assert entities["EMPTY-001"]["split_lineage"] == {"tier": "main", "parent": None, "children": []}

    expected = {
        # (拆批的阻断原因, 撤销拆批的阻断原因)；None 表示可用。
        "FREE-001": (None, "not_split_card"),
        "FREE-001-1": ("split_sub_card_taken", "card_has_sub_card"),
        "FREE-001-1-A": ("split_child_card", None),
        "FREE-001-2": ("single_piece", None),
        "EMPTY-001": ("no_operations", "not_split_card"),
        "B1": ("in_plan", "not_split_card"),
    }
    for code, (split_reason, unsplit_reason) in expected.items():
        capabilities, found = entities[code]["write_context"]["capabilities"], reasons(entities[code])
        for action, reason in (("batch.split_confirm", split_reason), ("batch.unsplit_confirm", unsplit_reason)):
            assert capabilities[action] is (reason is None), (code, action)
            assert found.get(action) == (None if reason is None else BLOCKER_MESSAGES[reason]), (code, action)

    # 列表摘要读不到“父批也是子批”，不发布这两项能力，也不发布它们的阻断原因。
    for row in list_data(client)["data"]["entities"]:
        context = row["write_context"]
        published = set(context["capabilities"]) | {item["action"] for item in context["blocked_reasons"]}
        assert not published & {"batch.split_confirm", "batch.unsplit_confirm"}, row["business_code"]
