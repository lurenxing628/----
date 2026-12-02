"""File columns. Read-only columns are reference data, never written."""


from core.models.enums import (
    MERGE_MODE_LABELS,
    MERGE_MODE_VALUES,
    OP_TYPE_CATEGORY_LABELS,
    OP_TYPE_CATEGORY_VALUES,
    RESOURCE_ACTIVE_LABELS,
    RESOURCE_STATUS_LABELS,
)
from core.models.workbench_resource_action import action_kind
from core.models.workbench_resource_status import PUBLIC_STATUS_VALUES
from core.models.workbench_table_descriptor import (
    DEFAULT_IMPORT_BYTE_LIMIT,
    UPSERT_ONLY,
    instructions_text,
)

IMPORT_ROW_LIMIT = 2000
WRITABLE = {
    "op_type": ("business_code", "label", "category", "default_merge_mode", "remark"),
    "machine": ("business_code", "label", "status", "group_code", "op_type_codes"),
    "operator": ("business_code", "label", "status", "skill_codes", "shift_profile_code"),
    "supplier": ("business_code", "label", "status", "default_days", "op_type_codes"),
}
READONLY = {
    "op_type": ("default_hours", "created_at"),
    "machine": ("category", "remark", "team_code", "machine_authorizations", "created_at", "updated_at"),
    "operator": ("remark", "inactive_reason", "team_code", "skills_declared", "skill_details",
                 "machine_authorizations", "created_at", "updated_at"),
    "supplier": ("remark", "inactive_reason", "created_at"),
}
LABELS = {
    "business_code": "编号", "label": "名称", "status": "状态", "category": "归属或设备类别",
    "default_merge_mode": "外协周期策略", "remark": "备注",
    "group_code": "设备组编号", "skill_codes": "技能工种编号", "shift_profile_code": "班次编号",
    "default_days": "默认周期", "op_type_codes": "外协工种编号", "default_hours": "原默认工时（只读）",
    "inactive_reason": "停用原因（只读）", "team_code": "原班组编号（只读）",
    "skills_declared": "技能已声明（只读）", "skill_details": "原技能明细（只读）",
    "machine_authorizations": "原设备授权（只读）", "created_at": "创建时间（只读）", "updated_at": "更新时间（只读）",
}
MULTI_CODES = {"skill_codes", "op_type_codes"}
#: 可写的数字列：导入按数字读、按数比较。只读列（含原默认工时）导出时由 resource/file_projection 写成页面同一格的写法，导入时不读值；
#: 例外是人员“技能已声明”这一列的格子是否为空会参与解释（resource/file_input._declares_empty_skills）。
NUMERIC_FIELDS = {"default_days"}
NULLABLE = {"remark", "default_merge_mode", "group_code", "shift_profile_code"}
RELATIONS = {
    "machine": {"op_type_codes": ("op_type_refs", "op_type", "internal"), "group_code": ("group_ref", "machine_group", None)},
    "operator": {"skill_codes": ("skill_refs", "op_type", "internal"), "shift_profile_code": ("shift_profile_ref", "shift_profile", None)},
    "supplier": {"op_type_codes": ("op_type_refs", "op_type", "external")},
    "op_type": {},
}


REQUIRED = {kind: ("business_code",) for kind in WRITABLE}
ENUM_CODES = {
    "op_type": {"category": OP_TYPE_CATEGORY_VALUES, "default_merge_mode": MERGE_MODE_VALUES},
    "machine": {"status": PUBLIC_STATUS_VALUES["machine"]},
    "operator": {"status": PUBLIC_STATUS_VALUES["operator"]},
    "supplier": {"status": PUBLIC_STATUS_VALUES["supplier"]},
}
#: 文件里的状态一律写通用叫法（“可用”），页面上的叫法见 PAGE_STATUS_LABELS。
ENUM_LABELS = {"category": OP_TYPE_CATEGORY_LABELS, "default_merge_mode": MERGE_MODE_LABELS, "status": RESOURCE_STATUS_LABELS}
ENUMS = {kind: {field: tuple(ENUM_LABELS[field][code] for code in codes)
               for field, codes in fields.items()} for kind, fields in ENUM_CODES.items()}
#: 页面上人员显示「在岗」、供应商显示「启用」，和文件里的「可用」是同一个状态，导入两种叫法都认。
#: 导出和下拉仍写「可用」：模板的填写说明和说明书里的列说明都由这份表描述生成，改叫法要连说明书一起改。
PAGE_STATUS_LABELS = {kind: {RESOURCE_ACTIVE_LABELS[kind]: "active"} for kind in ("operator", "supplier")}


def status_words(kind):
    """提示里列出本表能填的状态，用中文业务词，页面叫法不同的括号注明，不给英文代号。"""
    page = {code: label for label, code in PAGE_STATUS_LABELS.get(kind, {}).items()}
    words = [ENUM_LABELS["status"][code] + ("（" + page[code] + "）" if code in page else "") for code in ENUM_CODES[kind]["status"]]
    return "、".join(words[:-1]) + "或" + words[-1]


DISPLAY_NAMES = {"op_type": "工种", "machine": "设备", "operator": "人员", "supplier": "供应商"}
SHEET_NAME = "资源"
_VALUE_HINTS = {
    "business_code": "这一类资料的编号，例如 M001；不填就不知道改哪一条",
    "label": "名称；新增时必须填，已有的留空保持原样",
    "status": "只填固定状态值；新增时必须填，已有的留空保持原样",
    "category": "填写自制、外协或自制和外协都可，与页面上的适用归属相同",
    "default_merge_mode": "填写分别设置或合并设置；要清除请填 \\N（大写）；归属改为自制时这一项随之清除",
    "remark": "随便写；要清除请填 \\N（大写）",
    "group_code": "设备组编号；要清除请填 \\N（大写）",
    "skill_codes": "多个工种编号用顿号分开，例如 OT1、OT2；留空保持，填清除表示移除全部技能（原来没登记技能的人见“技能已声明”列）",
    "shift_profile_code": "班次编号；要清除请填 \\N（大写）",
    # 新增供应商时域层强制要大于 0 的默认周期（core/models/workbench_supplier.py 的 create 校验），
    # 但这一列对已有供应商留空表示保持原样，所以列本身不是必填，必填只发生在新增那一行。
    "default_days": "默认周期天数，填大于 0、不超过 36500（100 年）的数字；新增供应商必须填，已有的留空保持原样",
    "op_type_codes": "多个工种编号用顿号分开，例如 OT1、OT2；留空保持，填清除表示移除全部承接工种",
}
#: 只读列的说明。备注和设备类别在工种表里可填、在别的表里只读，所以两份提示不能共用一句话，
#: 否则文件里的「填写说明」会教用户去填一列根本不会被导入的格子。
_READONLY_HINTS = {
    "remark": "导出时带出的备注，导入时不看这一列",
    "category": "导出时带出的设备类别，导入时不看这一列",
    "default_hours": "导出时带出的原默认工时，导入时不看这一列",
    "inactive_reason": "导出时带出的停用原因，导入时不看这一列",
    "team_code": "导出时带出的原班组编号，导入时不看这一列",
    # 导入器不读这一格的是或否，只看它是否为空来解释“技能工种编号”填的清除（resource/file_input.py 的
    # _declares_empty_skills）。规则只写在这里，“技能工种编号”和人员的通用规则指向这一列。
    "skills_declared": "导出时带出的技能声明标记。原来没登记技能的人，“技能工种编号”填“清除”时，保留“技能已声明”这一格原样"
                       "就仍算没登记；把这一格清空或删掉这一列再导入，就算明确登记为没有技能。",
    "skill_details": "导出时带出的原技能明细，导入时不看这一列",
    "machine_authorizations": "导出时带出的原设备授权，导入时不看这一列；设备授权要到人员详情里改",
    "created_at": "导出时带出的创建时间，导入时不看这一列",
    "updated_at": "导出时带出的更新时间，导入时不看这一列",
}
_ERROR_HINTS = {
    "business_code": "留空、有首尾空格、或同一份文件里出现了两次",
    "label": "新增时留空，或填了系统不接受的字符",
    "status": "新增时留空，或填了固定状态值以外的文字",
    "category": "填了" + "、".join(ENUM_LABELS["category"].values()) + "这三种以外的词",
    "default_merge_mode": "填了分别设置、合并设置以外的词",
    "remark": "填了 \\N 以外的清除写法",
    "group_code": "这个设备组编号在系统里找不到",
    "skill_codes": "列表里有空项、重复编号、引号不配对，或者工种编号找不到",
    "shift_profile_code": "这个班次编号在系统里找不到",
    "default_days": "新增供应商时留空、不大于 0、超过 36500、不是数字、或者带了单位和千分位逗号",
    "op_type_codes": "列表有空项或重复编号、引号不配对，或者工种编号找不到",
}
#: 四类资源的规则大同小异，但不能共用一份：工种表没有状态列也没有多值列，
#: 把"状态怎么填""多值列怎么分隔"贴到工种的填写说明上，用户会去找根本不存在的列。
_CODE_RULES = {
    "op_type": "归属和外协周期策略只填与页面相同的中文。",
    "machine": "状态只填可用、停机或停用。",
    "operator": "状态只填可用（在岗）、请假或停用。",
    "supplier": "状态只填可用（启用）、待复核或停用。",
}
_MULTI_RULE = "多个工种编号可用顿号、逗号、分号或换行分开，例如 OT1、OT2；留空保持，填清除表示移除全部。编号本身含分隔符时用双引号括起。"
_READONLY_RULES = {
    "op_type": "只读列仅供参考，不导入。",
    "machine": "只读列仅供参考，不导入；设备授权要到人员详情里改。",
    "operator": "只读列仅供参考，不导入（“技能已声明”例外，见这一列的说明）；设备授权要到人员详情里改，技能不会自动带出设备权限。",
    "supplier": "只读列仅供参考，不导入。",
}


def _general_rules(kind):
    rules = [
        "一次最多导入 " + str(IMPORT_ROW_LIMIT) + " 行。",
        "按编号增量更新：编号已有的更新，没有的新增，文件里没写的记录完全不动，不会被删除。",
        "更新已有资料时，可写项目留空会保留原值。可清空的列及填法见各列说明。",
        _CODE_RULES[kind],
    ]
    if MULTI_CODES & set(WRITABLE[kind]):
        rules.append(_MULTI_RULE)
    if kind == "machine":
        rules.append("设备仍是一台一行，可做的工种都填在可做工种编号这一列。")
    rules.append(_READONLY_RULES[kind])
    return tuple(rules)
_SAMPLE_ROWS = {
    "op_type": (("OT1", "车削", "自制", "", "常用工种"),
                ("OT9", "热处理", "外协", "合并设置", "外协")),
    "machine": (("M001", "车床 1 号", "可用", "G1", "OT1、OT2"),
                ("M002", "车床 2 号", "停机", "", "OT1")),
    "operator": (("OP001", "张三", "可用", "OT1", "SHIFT1"),
                 ("OP002", "李四", "请假", "OT1、OT2", "")),
    "supplier": (("S001", "某热处理厂", "可用", "2.5", "OT9"),
                 ("S002", "某表面处理厂", "待复核", "3", "清除")),
}


def file_columns(kind):
    action_kind(kind)
    return WRITABLE[kind] + READONLY[kind]


def table_descriptor(kind):
    """模板与填写说明生成器的唯一入口，12 张表统一形状。"""
    action_kind(kind)
    columns = []
    for item in public_columns(kind):
        key = item["key"]
        readonly = key in READONLY[kind]
        value_hint = _READONLY_HINTS[key] if readonly else _VALUE_HINTS[key]
        error_hint = "这一列不校验" if readonly else _ERROR_HINTS[key]
        relation = RELATIONS[kind].get(key)
        if relation and relation[1] == "op_type":
            source = ENUM_LABELS["category"][relation[2]]
            value_hint += "；适用归属为" + source + "或" + ENUM_LABELS["category"]["both"]
            error_hint += "，或工种归属不支持" + source
        columns.append({
            "key": key,
            "label": item["label"],
            "required": key in REQUIRED[kind],
            "readonly": readonly,
            "value_hint": value_hint,
            "error_hint": error_hint,
            "enum": ENUMS[kind].get(key) if not readonly else None,
            "nullable": key in NULLABLE,
        })
    return {
        "table_id": kind,
        "display_name": DISPLAY_NAMES[kind],
        "sheet_name": SHEET_NAME,
        "file_stem": DISPLAY_NAMES[kind],
        "columns": columns,
        "general_rules": _general_rules(kind),
        "sample_rows": _SAMPLE_ROWS[kind],
        "row_limit": IMPORT_ROW_LIMIT,
        "byte_limit": DEFAULT_IMPORT_BYTE_LIMIT,
        "modes": UPSERT_ONLY,
    }


def column_label(kind: str, key: str) -> str:
    if kind == "machine" and key == "op_type_codes":
        label = "可做工种编号"
    else:
        label = ("归属" if kind == "op_type" else "设备类别") if key == "category" else LABELS[key]
    if key in READONLY[kind] and "只读" not in label:
        label += "（只读）"
    return label


def public_columns(kind):
    return [{"key": key, "label": column_label(kind, key)} for key in file_columns(kind)]


def import_request(kind, file_format, mode, *, category):
    request = {"format": file_format, "mode": mode}
    if kind == "op_type":
        request["category"] = category
    return request


#: 预检响应里的那段提示，和说明表的通用规则同一份来源。四类资源各有自己的列，规则也各是一份。
INSTRUCTIONS = {kind: instructions_text(table_descriptor(kind)) for kind in WRITABLE}
