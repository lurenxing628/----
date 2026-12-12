"""经办人与原因：三个入口共用一条“填了有效文字”的判定，上限、错误码和提示各留在本领域。

正式采用（排产候选、试调方案、定额校准）的原因选填：省略时准入补上本领域的缺省说明，回执与历史共用准入后的这一份。
"""

import pytest

from core.models.workbench_calibration_adoption import adoption_input as calibration_input
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_outsourcing_input import normalize_input as outsourcing_input
from core.models.workbench_run_adoption import adoption_input as run_input
from core.models.workbench_trial import save_and_adopt_input
from core.shared.filled_text import is_filled_text
from core.shared.refs import new_ref

NOT_FILLED = [None, 7, b"reason", "", " \t\n", "a\x00b"]
RUN_DEFAULT = "正式采用排产方案"
CALIBRATION_DEFAULT = "采用实绩中位数校准定额"


def _run(reason, operator):
    return run_input({"reason": reason, "declared_operator": operator}, default_reason=RUN_DEFAULT)


def _calibration(reason, operator):
    return calibration_input({"reason": reason, "declared_operator": operator})


def _outsourcing(reason, operator):
    return outsourcing_input(
        {"reason": reason, "declared_operator": operator, "outsourcing_ref": new_ref()},
        parsed_times={},
    )


RUN_MESSAGE = "采用原因或声明操作人为空、过长或含无效字符。"
CALIBRATION_MESSAGE = "请填写经办人（最多 100 字）；采用原因可以不填，填写时最多 2000 字。"
# 入口、原因上限、经办人上限、本领域按字段的提示。
ENTRIES = {
    "run_adoption": (_run, 1000, 100, {"reason": RUN_MESSAGE, "declared_operator": RUN_MESSAGE}),
    "calibration_adoption": (_calibration, 2000, 100,
                             {"reason": CALIBRATION_MESSAGE, "declared_operator": CALIBRATION_MESSAGE}),
    "outsourcing": (_outsourcing, 2000, 200, {"reason": "请填写有效的本次核实或更正原因，不能留空或使用非文字内容。",
                                              "declared_operator": "请填写有效的经办人，不能留空或使用非文字内容。"}),
}


@pytest.mark.parametrize("value", NOT_FILLED + ["x" * 6])
def test_filled_text_rejects_non_strings_blank_nul_and_over_limit(value):
    assert not is_filled_text(value, 5)


def test_filled_text_accepts_padded_text_up_to_the_limit():
    assert is_filled_text(" 张三 ", 4) and is_filled_text("x" * 4, 4)


@pytest.mark.parametrize("entry", sorted(ENTRIES))
def test_each_entry_keeps_its_own_limits_and_stores_stripped_text(entry):
    normalize, reason_limit, operator_limit, _messages = ENTRIES[entry]
    result = normalize(" " + "r" * (reason_limit - 2) + " ", " " + "o" * (operator_limit - 2) + " ")
    assert result["reason"] == "r" * (reason_limit - 2)
    assert result["declared_operator"] == "o" * (operator_limit - 2)
    assert normalize("r" * reason_limit, "o" * operator_limit)["reason"] == "r" * reason_limit


@pytest.mark.parametrize("entry", sorted(ENTRIES))
@pytest.mark.parametrize("field", ["reason", "declared_operator"])
def test_each_entry_rejects_not_filled_or_over_limit_with_its_own_message(entry, field):
    normalize, reason_limit, operator_limit, messages = ENTRIES[entry]
    limit = reason_limit if field == "reason" else operator_limit
    for value in NOT_FILLED + ["x" * (limit + 1)]:
        values = {"reason": "核对来料", "declared_operator": "张三", field: value}
        with pytest.raises(WorkbenchCommandRejected) as rejected:
            normalize(values["reason"], values["declared_operator"])
        assert (rejected.value.code, rejected.value.status, str(rejected.value)) == ("invalid_input", 422, messages[field])


# 采用入口与它的缺省说明：候选与试调共用一个准入，说明由调用方给出（两条说明的落库见各自的接口用例）；校准的说明归它自己的准入。
ADOPTIONS = {
    "run_adoption": (lambda value: run_input(value, default_reason=RUN_DEFAULT), RUN_DEFAULT),
    "calibration_adoption": (calibration_input, CALIBRATION_DEFAULT),
}


@pytest.mark.parametrize("entry", sorted(ADOPTIONS))
def test_adoption_without_reason_takes_its_own_default_note(entry):
    normalize, default = ADOPTIONS[entry]
    assert normalize({"declared_operator": " 张三 "}) == {"reason": default, "declared_operator": "张三"}


@pytest.mark.parametrize("entry", sorted(ADOPTIONS))
@pytest.mark.parametrize("value", [
    {"confirm": True, "reason": "核对来料", "declared_operator": "张三"},
    {"confirm": True, "declared_operator": "张三"},
    {"reason": "核对来料"},
])
def test_adoption_rejects_the_retired_confirm_key_and_a_missing_operator(entry, value):
    normalize, _default = ADOPTIONS[entry]
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        normalize(value)
    assert (rejected.value.code, rejected.value.status) == ("invalid_input", 400)


@pytest.mark.parametrize(("value", "status", "message"), [
    ({"name": "方案", "declared_operator": "张三", "confirm": True}, 400, None),
    ({"name": " ", "declared_operator": "张三", "reason": "x" * 1001}, 422, "试调方案名称请填 1 至 120 个字。"),
    ({"name": "方案", "declared_operator": " ", "reason": "核对来料"}, 422, RUN_MESSAGE),
    ({"name": "方案", "declared_operator": "张三", "reason": "x" * 1001}, 422, RUN_MESSAGE),
])
def test_save_and_adopt_checks_its_key_set_then_the_name_then_the_shared_adoption_fields(value, status, message):
    """一步保存并采用只验一次自己的键集（多带键 400），再验方案名称，经办人与原因走试调与候选采用同一份逐字段准入
    （同一提示与上限）。"""
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        save_and_adopt_input(value)
    assert (rejected.value.code, rejected.value.status) == ("invalid_input", status)
    assert message is None or str(rejected.value) == message


def test_save_and_adopt_without_reason_takes_the_trial_adoption_default_note():
    assert save_and_adopt_input({"name": " 方案 ", "declared_operator": " 张三 "}) == {
        "name": "方案", "reason": "正式采用试调方案", "declared_operator": "张三"}
