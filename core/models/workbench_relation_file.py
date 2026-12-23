"""可操作设备关系文件的列目录。只读列是参考资料，不写入。文件只改列出的关系：“操作”留空就新增或更新，
填“删除”就删除这一条；没列出的关系一律不动。"""

from typing import Any, Dict, Optional, Tuple

from core.models.enums import SKILL_LEVEL_LABELS, YES_NO_LABELS
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_table_descriptor import (
    DEFAULT_IMPORT_BYTE_LIMIT,
    carry_over_by_code,
    instructions_text,
)

IMPORT_ROW_LIMIT = 2000
RELATION_KINDS = ("operator_machine",)

WRITABLE: Dict[str, Tuple[str, ...]] = {
    "operator_machine": ("operator_code", "machine_code", "skill_level", "is_primary", "action"),
}
READONLY: Dict[str, Tuple[str, ...]] = {
    "operator_machine": ("operator_label", "machine_label"),
}
REQUIRED: Dict[str, Tuple[str, ...]] = {
    "operator_machine": ("operator_code", "machine_code"),
}
#: 两端编号列。读文件时先转成文字（facts/file_source.code_text），再按编号查库。
CODE_FIELDS = frozenset(field for fields in REQUIRED.values() for field in fields)
LABELS: Dict[str, str] = {
    "operator_code": "工号",
    "machine_code": "设备编号",
    "skill_level": "技能等级",
    "is_primary": "主操设备",
    "action": "操作",
    "operator_label": "人员姓名",
    "machine_label": "设备名称",
}
#: 库里存的是英文代号，文件里给用户看的是中文，叫法取存储枚举的唯一词表。导出必须按这张表翻过去，
#: 否则格子里是 normal 而下拉给的是「普通」：用户点一下下拉就改了值，
#: 想照原样填回 normal 又会被 Excel 的数据校验拒掉。导入也按这张表反查，只认这里写出的中文。
EXPORT_LABELS: Dict[str, Dict[str, str]] = {"skill_level": SKILL_LEVEL_LABELS, "is_primary": YES_NO_LABELS}
#: “操作”列唯一能填的词；留空表示新增或更新。导出时这一列总是空格子，原样导回就是原样保存。
DELETE_ACTION = "删除"
#: 模板下拉的可选值：两列属性是上表的中文叫法，“操作”只有“删除”。
ENUMS: Dict[str, Tuple[str, ...]] = {
    **{key: tuple(labels.values()) for key, labels in EXPORT_LABELS.items()},
    "action": (DELETE_ACTION,),
}

SHEET_NAMES = {"operator_machine": "可操作设备"}
DISPLAY_NAMES = {"operator_machine": "可操作设备"}


_VALUE_HINTS = {
    "operator_code": "已存在的人员工号，例如 OP001",
    "machine_code": "已存在的设备编号，例如 M001",
    "skill_level": "初级 / 普通 / 熟练；留空保持原样，新增时按普通处理",
    "is_primary": "是 / 否；留空保持原样，新增时按否处理",
    "action": "留空表示新增或更新这条关系；填“删除”表示删除这条关系",
    "operator_label": "导出时带出的人员姓名，导入时不看这一列",
    "machine_label": "导出时带出的设备名称，导入时不看这一列",
}
_ERROR_HINTS = {
    "operator_code": "留空、填了小数或日期，或这个工号在系统里找不到",
    "machine_code": "留空、填了小数或日期、这个编号找不到，或同一份文件里这对组合重复出现",
    "skill_level": "填了初级 / 普通 / 熟练以外的词",
    "is_primary": "填了是 / 否以外的词",
    "action": "填了“删除”以外的词，或要删除的关系在系统里没有",
    "operator_label": "这一列不校验",
    "machine_label": "这一列不校验",
}
_GENERAL_RULES = (
    "一次最多导入 2000 行。",
    "文件里没有列出的关系不会被清除；要解除一条关系，在这一行的“操作”填“删除”，也可以到人员或设备详情里取消。",
    "“操作”填“删除”的行只认工号和设备编号，技能等级和主操设备不导入。",
    "一个人可以有多台主操设备；每一行只改这一台设备，不影响同一个人的其他设备。",
    "技能等级和主操设备留空表示保持原样，不是清除。",
    "只读列仅供参考，不导入。",
)
_SAMPLE_ROWS = (
    ("OP001", "M001", "熟练", "是", ""),
    ("OP001", "M002", "普通", "否", ""),
    ("OP002", "M001", "", "", DELETE_ACTION),
)


def relation_kind(kind: str) -> str:
    if type(kind) is not str or kind not in RELATION_KINDS:
        raise WorkbenchCommandRejected("entity_not_found", "此资料不支持文件操作。", 404)
    return kind


def file_columns(kind: str) -> Tuple[str, ...]:
    relation_kind(kind)
    return WRITABLE[kind] + READONLY[kind]


def public_columns(kind: str):
    result = []
    for key in file_columns(kind):
        label = LABELS[key]
        if key in READONLY[kind]:
            label += "（只读）"
        result.append({"key": key, "label": label})
    return result


def row_identity(values: Dict[str, Any]) -> Optional[str]:
    """预检行对用户显示的标识。关系表主键是两个编号的组合，没有单一编号。"""
    operator = values.get("operator_code")
    machine = values.get("machine_code")
    if type(operator) is not str or type(machine) is not str:
        return None
    return operator + " / " + machine


def table_descriptor(kind: str) -> Dict[str, Any]:
    """模板与填写说明生成器的唯一入口，12 张表统一形状。"""
    relation_kind(kind)
    columns = []
    for item in public_columns(kind):
        key = item["key"]
        columns.append(
            {
                "key": key,
                # 标签就是文件里真正的表头，读取器按它认列，不能和 public_columns 不一致。
                "label": item["label"],
                "required": key in REQUIRED[kind],
                "readonly": key in READONLY[kind],
                "value_hint": _VALUE_HINTS[key],
                "error_hint": _ERROR_HINTS[key],
                "enum": ENUMS.get(key),
                "nullable": False,
            }
        )
    return {
        "table_id": kind,
        "display_name": DISPLAY_NAMES[kind],
        "sheet_name": SHEET_NAMES[kind],
        "file_stem": DISPLAY_NAMES[kind],
        "columns": columns,
        "general_rules": _GENERAL_RULES,
        "carry_over": carry_over_by_code(),
        "sample_rows": _SAMPLE_ROWS,
        "row_limit": IMPORT_ROW_LIMIT,
        "byte_limit": DEFAULT_IMPORT_BYTE_LIMIT,
        "modes": ("已有的就更新，没有的就新增，“操作”填“删除”的就删除",),
    }


#: 预检响应里的那段提示，和说明表的通用规则同一份来源。
INSTRUCTIONS = instructions_text(table_descriptor("operator_machine"))
