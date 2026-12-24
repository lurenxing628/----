"""File columns. Read-only columns are reference data, never written."""

from core.models.enums import (
    MERGE_MODE_LABELS,
    MERGE_MODE_VALUES,
    OP_TYPE_CATEGORY_LABELS,
    OP_TYPE_CATEGORY_VALUES,
    OPERATOR_MAX_CONCURRENT_MACHINES_MAX,
)
from core.models.resource_capabilities import supports_source
from core.models.workbench_resource_action import ACTION_KINDS, action_kind
from core.models.workbench_resource_status import PUBLIC_STATUS_VALUES, table_status_label
from core.models.workbench_table_descriptor import (
    DEFAULT_IMPORT_BYTE_LIMIT,
    UPSERT_ONLY,
    carry_over_by_code,
    instructions_text,
)

IMPORT_ROW_LIMIT = 2000
WRITABLE = {
    "op_type": ("business_code", "label", "category", "default_merge_mode", "remark"),
    "machine": ("business_code", "label", "status", "group_code", "op_type_codes", "remark"),
    "operator": (
        "business_code",
        "label",
        "status",
        "max_concurrent_machines",
        "skill_codes",
        "shift_profile_code",
        "remark",
    ),
    "supplier": ("business_code", "label", "status", "default_days", "op_type_codes", "remark"),
}
READONLY = {
    "op_type": ("created_at",),
    "machine": ("category", "team_code", "machine_authorizations", "created_at", "updated_at"),
    "operator": (
        "inactive_reason",
        "team_code",
        "skills_declared",
        "skill_details",
        "machine_authorizations",
        "created_at",
        "updated_at",
    ),
    "supplier": ("inactive_reason", "created_at"),
}
LABELS = {
    "business_code": "编号",
    "label": "名称",
    "status": "状态",
    "max_concurrent_machines": "同时看机上限",
    "category": "归属或设备类别",
    "default_merge_mode": "外协周期策略",
    "remark": "备注",
    "group_code": "设备组编号",
    "skill_codes": "技能工种编号",
    "shift_profile_code": "班次编号",
    "default_days": "默认周期",
    "op_type_codes": "外协工种编号",
    "inactive_reason": "停用原因（只读）",
    "team_code": "原班组编号（只读）",
    "skills_declared": "技能已声明（只读）",
    "skill_details": "原技能明细（只读）",
    "machine_authorizations": "原设备授权（只读）",
    "created_at": "创建时间（只读）",
    "updated_at": "更新时间（只读）",
}
MULTI_CODES = {"skill_codes", "op_type_codes"}
#: 可写的数字列：导入按数字读、按数比较。只读列导出时由 resource/file_projection 写成页面同一格的写法，导入时不读值。
NUMERIC_FIELDS = {"default_days", "max_concurrent_machines"}
NULLABLE = {"remark", "default_merge_mode", "group_code", "shift_profile_code"}
RELATIONS = {
    "machine": {
        "op_type_codes": ("op_type_refs", "op_type", "internal"),
        "group_code": ("group_ref", "machine_group", None),
    },
    "operator": {
        "skill_codes": ("skill_refs", "op_type", "internal"),
        "shift_profile_code": ("shift_profile_ref", "shift_profile", None),
    },
    "supplier": {"op_type_codes": ("op_type_refs", "op_type", "external")},
    "op_type": {},
}
#: 填编号的列：本表编号和引用别的资料的编号列。读文件时先转成文字（facts/file_source.code_text），再按编号查库。
CODE_FIELDS = frozenset({"business_code"}.union(*RELATIONS.values()))


REQUIRED = {kind: ("business_code",) for kind in WRITABLE}
ENUM_CODES = {
    "op_type": {"category": OP_TYPE_CATEGORY_VALUES, "default_merge_mode": MERGE_MODE_VALUES},
    "machine": {"status": PUBLIC_STATUS_VALUES["machine"]},
    "operator": {"status": PUBLIC_STATUS_VALUES["operator"]},
    "supplier": {"status": PUBLIC_STATUS_VALUES["supplier"]},
}
#: 导出和下拉状态与页面一致（人员「在岗」、供应商「启用」、设备「可用」）。
ENUM_LABELS = {
    "category": OP_TYPE_CATEGORY_LABELS,
    "default_merge_mode": MERGE_MODE_LABELS,
}
_MERGE_MODE_CHOICE_LABELS = tuple(MERGE_MODE_LABELS[code] for code in MERGE_MODE_VALUES)
ENUMS = {
    kind: {
        field: (
            tuple(table_status_label(kind, code) for code in codes)
            if field == "status"
            else _MERGE_MODE_CHOICE_LABELS + ("清除",)
            if field == "default_merge_mode"
            else tuple(ENUM_LABELS[field][code] for code in codes)
        )
        for field, codes in fields.items()
    }
    for kind, fields in ENUM_CODES.items()
}


def status_words(kind):
    """提示里列出本表能填的状态，用与页面一致的中文业务词，不给英文代号。"""
    words = [table_status_label(kind, code) for code in ENUM_CODES[kind]["status"]]
    return "、".join(words[:-1]) + "或" + words[-1]


DISPLAY_NAMES = {"op_type": "工种", "machine": "设备", "operator": "人员", "supplier": "供应商"}
SHEET_NAME = "资源"
_VALUE_HINTS = {
    "business_code": "这一类资料的编号，例如 M001；不填就不知道改哪一条",
    "label": "名称；新增时必须填，已有的留空保持原样",
    "status": "只填固定状态值；新增时必须填，已有的留空保持原样",
    "max_concurrent_machines": f"同一时间最多同时操作几台设备，填 1 至 {OPERATOR_MAX_CONCURRENT_MACHINES_MAX} 的整数；新增留空默认 1，已有的留空保持原样",
    "category": "填写自制、外协或自制和外协都可，与页面上的适用归属相同",
    "default_merge_mode": "填写分别设置或合并设置；要清除请填“清除”；归属改为自制时这一项随之清除",
    "remark": "选填备注；要清除请填“清除”（文字本身就是“清除”时写 \\清除）",
    "group_code": "设备组编号；要清除请填“清除”",
    "skill_codes": "多个工种编号用顿号分开，例如 OT1、OT2；未登记留空（已有人员留空保持原样），明确无技能填“清除”，有技能填工种编号；导出时按同一规则写出",
    "shift_profile_code": "班次编号；要清除请填“清除”",
    # 新增供应商时域层强制要大于 0 的默认周期（core/models/workbench_supplier.py 的 create 校验），
    # 但这一列对已有供应商留空表示保持原样，所以列本身不是必填，必填只发生在新增那一行。
    "default_days": "默认周期天数，填大于 0、不超过 36500（100 年）的数字；新增供应商必须填，已有的留空保持原样",
    "op_type_codes": "多个工种编号用顿号分开，例如 OT1、OT2；留空保持，填“清除”表示移除全部承接工种",
}
#: 只读列的说明。设备类别在工种表里叫“归属”、可填，在设备表里只读，所以两份提示不能共用一句话，
#: 否则文件里的「填写说明」会教用户去填一列根本不会被导入的格子。
_READONLY_HINTS = {
    "category": "导出时带出的设备类别，导入时不看这一列",
    "inactive_reason": "导出时带出的停用原因，导入时不看这一列",
    "team_code": "导出时带出的原班组编号，导入时不看这一列",
    "skills_declared": "导出时带出的技能登记标记，导入时不看这一列",
    "skill_details": "导出时带出的原技能明细，导入时不看这一列",
    "machine_authorizations": "导出时带出的原设备权限，导入时不看这一列；设备权限要到人员或设备详情里改",
    "created_at": "导出时带出的创建时间，导入时不看这一列",
    "updated_at": "导出时带出的更新时间，导入时不看这一列",
}
_ERROR_HINTS = {
    "business_code": "留空、有首尾空格、填了小数或日期、或同一份文件里出现了两次",
    "label": "新增时留空，或填了系统不接受的字符",
    "status": "新增时留空，或填了固定状态值以外的文字",
    "max_concurrent_machines": f"不是 1 至 {OPERATOR_MAX_CONCURRENT_MACHINES_MAX} 的整数、填了小数或带单位和千分位逗号，或填了“清除”",
    "category": "填了" + "、".join(ENUM_LABELS["category"].values()) + "这三种以外的词",
    "default_merge_mode": "填了分别设置、合并设置、清除以外的词",
    "remark": "只填了空格",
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
    "operator": "状态只填在岗、请假或停用。",
    "supplier": "状态只填启用、待复核或停用。",
}
_MULTI_RULE = "多个工种编号可用顿号、逗号、分号或换行分开，例如 OT1、OT2；留空保持，填“清除”表示移除全部。编号本身含分隔符时用双引号括起。"
_READONLY_RULES = {
    "op_type": "只读列仅供参考，不导入。",
    "machine": "只读列仅供参考，不导入；设备权限要到人员或设备详情里改。",
    "operator": "只读列仅供参考，不导入；设备权限要到人员或设备详情里改，技能不会自动带出设备权限。",
    "supplier": "只读列仅供参考，不导入。",
}


def allowed_op_type_categories(category=None):
    """按工种分类入口与导入校验同一条 ``supports_source`` 规则派生允许的归属代号。"""
    if category is None:
        return OP_TYPE_CATEGORY_VALUES
    return tuple(code for code in OP_TYPE_CATEGORY_VALUES if supports_source(code, category))


def _op_type_category_facts(category):
    allowed = allowed_op_type_categories(category)
    labels = tuple(ENUM_LABELS["category"][code] for code in allowed)
    ext_labels = tuple(ENUM_LABELS["category"][code] for code in allowed if supports_source(code, "external"))
    internal_labels = tuple(ENUM_LABELS["category"][code] for code in allowed if not supports_source(code, "external"))
    return labels, ext_labels, internal_labels


def _op_type_code_rule(category):
    labels, ext_labels, internal_labels = _op_type_category_facts(category)
    default_label = ENUM_LABELS["category"][category]
    display_name = _OP_TYPE_CATEGORY_SPECS[category]["display_name"]
    merge_values = "或".join(_MERGE_MODE_CHOICE_LABELS)
    if internal_labels:
        merge_clause = (
            f"填{'或'.join(internal_labels)}时外协周期策略留空，"
            f"填{'或'.join(ext_labels)}时外协周期策略可填{merge_values}。"
        )
    else:
        merge_clause = f"外协周期策略可填{merge_values}。"
    return f"当前导入{display_name}：归属可填{'或'.join(labels)}（新增留空默认{default_label}）；{merge_clause}"


def _op_type_column_overrides(category):
    labels, ext_labels, internal_labels = _op_type_category_facts(category)
    joined = "或".join(labels)
    default_label = ENUM_LABELS["category"][category]
    display_name = _OP_TYPE_CATEGORY_SPECS[category]["display_name"]
    merge_enum = ENUMS["op_type"]["default_merge_mode"]
    merge_values = "或".join(_MERGE_MODE_CHOICE_LABELS)
    if internal_labels:
        merge_hint = (
            f"按每行实际归属决定：仅归属为{'或'.join(ext_labels)}的行可填写{merge_values}（要清除请填“清除”）；"
            f"归属为{'或'.join(internal_labels)}时留空，归属改为自制时这一项随之清除"
        )
        merge_error = (
            f"填了{'、'.join(merge_enum)}以外的词，或对归属为{'、'.join(internal_labels)}的行填写了外协周期策略"
        )
    else:
        merge_hint = f"按每行实际归属决定：归属为{'或'.join(ext_labels)}的行均可填写{merge_values}；要清除请填“清除”"
        merge_error = _ERROR_HINTS["default_merge_mode"]
    return {
        "category": (
            labels,
            f"填写{joined}（新增留空默认{default_label}），与当前{display_name}入口的适用归属相同",
            f"填了{'、'.join(labels)}这两种以外的词",
        ),
        "default_merge_mode": (merge_enum, merge_hint, merge_error),
    }


_OP_TYPE_CATEGORY_SPECS = {
    "internal": {
        "display_name": "自制工种",
        "sample_rows": (
            ("OT1", "车削", "自制", "", "常用自制工种"),
            ("OT2", "铣削", "自制和外协都可", "分别设置", "两用工种"),
        ),
    },
    "external": {
        "display_name": "外协工种",
        "sample_rows": (
            ("OT9", "热处理", "外协", "合并设置", "常用外协工种"),
            ("OT2", "铣削", "自制和外协都可", "分别设置", "两用工种"),
        ),
    },
}


def _general_rules(kind, *, category=None):
    code_rule = _op_type_code_rule(category) if kind == "op_type" and category is not None else _CODE_RULES[kind]
    rules = [
        "一次最多导入 " + str(IMPORT_ROW_LIMIT) + " 行。",
        "按编号增量更新：编号已有的更新，没有的新增，文件里没写的记录完全不动，不会被删除。",
        "更新已有资料时，可写项目留空会保留原值；可清除的列填“清除”即可清除（文字本身就是“清除”时请写 \\清除）。",
        code_rule,
    ]
    if kind == "operator":
        rules.append("多个工种编号可用顿号、逗号、分号或换行分开，例如 OT1、OT2；编号本身含分隔符时用双引号括起。")
        rules.append(
            "人员技能分三种情况：未登记留空（已有人员留空保持原样），明确无技能填“清除”，有技能填工种编号；导出文件按同一规则写出。"
        )
    elif MULTI_CODES & set(WRITABLE[kind]):
        rules.append(_MULTI_RULE)
    if kind == "machine":
        rules.append("设备仍是一台一行，可做的工种都填在可做工种编号这一列。")
    rules.append(_READONLY_RULES[kind])
    return tuple(rules)


_SAMPLE_ROWS = {
    "op_type": (("OT1", "车削", "自制", "", "常用工种"), ("OT9", "热处理", "外协", "合并设置", "外协")),
    "machine": (
        ("M001", "车床 1 号", "可用", "G1", "OT1、OT2", "主轴刚换过"),
        ("M002", "车床 2 号", "停机", "", "OT1", ""),
    ),
    "operator": (
        ("OP001", "张三", "在岗", "2", "OT1", "SHIFT1", "带新人"),
        ("OP002", "李四", "请假", "1", "OT1、OT2", "", ""),
    ),
    "supplier": (
        ("S001", "某热处理厂", "启用", "2.5", "OT9", "长期合作"),
        ("S002", "某表面处理厂", "待复核", "3", "清除", ""),
    ),
}


def file_columns(kind):
    action_kind(kind)
    return WRITABLE[kind] + READONLY[kind]


def table_descriptor(kind, *, category=None):
    """模板与填写说明生成器的唯一入口，12 张表统一形状。"""
    action_kind(kind)
    op_type_spec = _OP_TYPE_CATEGORY_SPECS[category] if kind == "op_type" and category is not None else None
    column_overrides = _op_type_column_overrides(category) if op_type_spec is not None else {}
    columns = []
    for item in public_columns(kind):
        key = item["key"]
        readonly = key in READONLY[kind]
        if key in column_overrides:
            enum_values, value_hint, error_hint = column_overrides[key]
        else:
            value_hint = _READONLY_HINTS[key] if readonly else _VALUE_HINTS[key]
            error_hint = "这一列不校验" if readonly else _ERROR_HINTS[key]
            relation = RELATIONS[kind].get(key)
            if relation and relation[1] == "op_type":
                source = ENUM_LABELS["category"][relation[2]]
                value_hint += "；适用归属为" + source + "或" + ENUM_LABELS["category"]["both"]
                error_hint += "，或工种归属不支持" + source
            enum_values = ENUMS[kind].get(key) if not readonly else None
        columns.append(
            {
                "key": key,
                "label": item["label"],
                "required": key in REQUIRED[kind],
                "readonly": readonly,
                "value_hint": value_hint,
                "error_hint": error_hint,
                "enum": enum_values,
                "nullable": key in NULLABLE,
            }
        )
    return {
        "table_id": kind,
        "display_name": op_type_spec["display_name"] if op_type_spec is not None else DISPLAY_NAMES[kind],
        "sheet_name": SHEET_NAME,
        "file_stem": DISPLAY_NAMES[kind],
        "columns": columns,
        "general_rules": _general_rules(kind, category=category),
        "carry_over": carry_over_by_code(_page_only_columns(kind)),
        "sample_rows": op_type_spec["sample_rows"] if op_type_spec is not None else _SAMPLE_ROWS[kind],
        "row_limit": IMPORT_ROW_LIMIT,
        "byte_limit": DEFAULT_IMPORT_BYTE_LIMIT,
        "modes": UPSERT_ONLY,
    }


def _page_only_columns(kind):
    """引用了没有文件导入的资源（不在 ACTION_KINDS 里，如设备组、班次）的列名：换到新库时这些记录要先在页面上建。"""
    return tuple(
        column_label(kind, key)
        for key, (_ref, target, _category) in RELATIONS[kind].items()
        if target not in ACTION_KINDS
    )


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


def header_fields(kind):
    """导入认的表头文字 → 字段：只认导出和模板写出的中文列名。"""
    return {column["label"]: column["key"] for column in public_columns(kind)}


def import_request(kind, file_format, mode, *, category):
    request = {"format": file_format, "mode": mode}
    if kind == "op_type":
        request["category"] = category
    return request


#: 预检响应里的那段提示，和说明表的通用规则同一份来源。四类资源各有自己的列，规则也各是一份。
INSTRUCTIONS = {kind: instructions_text(table_descriptor(kind)) for kind in WRITABLE}
_OP_TYPE_CATEGORY_INSTRUCTIONS = {
    category: instructions_text(table_descriptor("op_type", category=category)) for category in _OP_TYPE_CATEGORY_SPECS
}


def instructions_for(kind: str, category=None) -> str:
    if kind == "op_type" and category is not None:
        return _OP_TYPE_CATEGORY_INSTRUCTIONS[category]
    return INSTRUCTIONS[kind]
