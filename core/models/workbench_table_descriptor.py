"""12 张导入表共用的表描述协议，以及「填写说明」表的内容生成。

各家族的列目录模块各自导出 `table_descriptor(kind)`，形状由这里定死；用户说明书里的列说明由
`python -m tools.generate_table_docs --write` 从这些描述生成，`--check` 核对两者一致。
模板和导出文件里的第二张表只由这里生成一份，不让各家族各写一段说明文字，避免同一条规则
在说明表、弹窗提示、用户文档里各写各的。

这里只产出数据，不碰 openpyxl；怎么落到工作簿里见 `core/services/common/excel_instruction_sheet.py`。
"""

from typing import Any, Dict, List, Sequence, Tuple

#: 第二张工作表的固定名字。读取器一律只读第一张，所以这个名字不参与导入判定，只给用户看。
INSTRUCTION_SHEET = "填写说明"

#: 资源、物料、关系文件和两种日历导入里，一格只填了空格时的共同提示。纯空格和真正的空格子在文件里看不出区别，
#: 不替用户猜；必填编号等列也会走到这里，所以只让人删掉空格、按本列说明填，不说“留空保持原样”。
WHITESPACE_ONLY_CELL_MESSAGE = "这一格只填了空格。请删除空格，按这一列的填写说明填写。"

#: 上传文件本体的默认大小上限。多数表用它，批次和报工在自己的列目录里给更小的值。
#: `web/bootstrap/app_config.py` 的 EXCEL_MAX_UPLOAD_BYTES 从这里取，不再各写一份：
#: 原来说明书写"统一 16MB"，而批次实际是 10MB、报工是 8MB，三处各说各的。
DEFAULT_IMPORT_BYTE_LIMIT = 16 * 1024 * 1024

#: 写入方式（导入模式）。只有批次这一张表让用户选，其余一律按编号增量更新。
#: 说明书里"三种导入模式"曾被写到人员和日历头上，那两处根本没有这个选项。
UPSERT_ONLY = ("已有的就更新，没有的就新增",)

#: 上传和下载的文件格式。工艺、资源、物料、关系和两种日历这 10 张表只收这两种；批次和报工只收 XLSX，不用它。
#: 必须是 tuple：顺序就是响应里 formats 的顺序，请求里传来列表或对象时成员判断也不会出错。
#: 读取器和写出器按"csv / 其余就是 xlsx"分派，以后加格式要连读写实现一起加。
FILE_FORMATS = ("csv", "xlsx")

#: 换到新库：新版本程序不升级迁移旧版本的库，要在新的空目录建新库，再把旧库导出的表导进去。每张表的文件能不能这样带到
#: 新库，由表描述的 ``carry_over`` 说明（``label`` 是总览表里的一格，``rule`` 是完整规则）；说明书总览的「换到新库」列、
#: 各表规则和模板「填写说明」都从这里出，不在别处另写。
CARRY_OVER_HEADING = "换到新库"
_REBUILD_LABEL = "可以，按编号重建"
_REBUILD_RULE = "新版本程序在新的空文件夹建了新库后，可以把旧库导出的这张表导入新库，按文件里的编号重建；文件里用到的其他资料要先导入新库。"
#: 现场报工：任务编号和工序永久编号是生成这份文件的数据库自己生成的，别的库里没有，所以只能导回原库。
SOURCE_DATABASE_ONLY = {
    "label": "不能，只能导回原库",
    "rule": "这张表带不到新库。任务编号和工序永久编号只在生成这份文件的数据库里有效，报工文件只能导回仍保有这些计划任务的原库"
    "（同一个库重新排产、采用新计划后照样能导；原库恢复到不含这些计划任务的更早备份后就找不到这些任务了）。"
    "新库排产并采用计划后，请在新库重新下载模板填报。",
}


def carry_over_by_code(
    page_only_columns: Sequence[str] = (), *, label_note: str = "", extra_rule: str = ""
) -> Dict[str, str]:
    """能按编号在新库重建的表。共同的标签与规则在这里接好，各表只交自己的差异：

    - ``page_only_columns``：引用了没有导入模板、只能在页面上建的资料的列名（如设备组编号），由各家族从自己的引用声明推出；
      填了这些列的行，要先在新库页面上建好同编号并保持启用的记录（导入只认启用的关联资料）。
    - ``label_note``：总览表那一格括号里的一句前置条件；``extra_rule``：接在完整规则后面的本表前置约束。"""
    notes, rule = [], _REBUILD_RULE
    if page_only_columns:
        names = "、".join(page_only_columns)
        notes.append("填了" + names + "的先在页面建好")
        rule += (
            "文件里填了" + names + "的行：这类资料没有导入模板，要先在新库的页面上建好同编号并保持启用的记录再导入。"
        )
    if label_note:
        notes.append(label_note)
    return {"label": _REBUILD_LABEL + ("（" + "；".join(notes) + "）" if notes else ""), "rule": rule + extra_rule}


_HEADER = ("列名", "必填", "能填什么", "会报错的情况")
#: 只读列里唯一一个会在“技能工种编号”填“清除”且保留该列时参与导入解释的：人员的“技能已声明（只读）”
#: （规则写在它自己的列说明里，见 workbench_resource_file.py）。它的职责与表头批注不能说“不导入”“导入时不看”；其余只读列确实不参与导入。
_BLANK_READ_COLUMN = "skills_declared"


def extra_sheet_notice(sheet_count: int) -> List[Dict[str, str]]:
    """文件里还有别的工作表时的整批级告知。12 张表一律只读第一张，其余忽略但要说出来。

    不收紧成"多一张就拒绝"：用户手里第二张表放着自己备注的现有文件会突然导不进去，
    而模板和导出文件本身就带一张「填写说明」。
    """
    if sheet_count <= 1:
        return []
    return [
        {
            "code": "first_sheet_only",
            "message": "这个文件里有 " + str(sheet_count) + " 张工作表，只读了第一张，其余的没有导入。",
        }
    ]


def writable_columns(descriptor: Dict[str, Any]) -> List[Dict[str, Any]]:
    """用户真正要填的列。只读参考列不算，示例行也按这个宽度给。"""
    return [column for column in descriptor["columns"] if not column["readonly"]]


def enum_columns(descriptor: Dict[str, Any]) -> List[Tuple[int, Sequence[str]]]:
    """要挂下拉的列，返回在数据表里的 1 起列号。只读列不挂，它不该被改。"""
    return [
        (index, column["enum"])
        for index, column in enumerate(descriptor["columns"], 1)
        if column["enum"] is not None and not column["readonly"]
    ]


def _duty(column: Dict[str, Any]) -> str:
    if column["readonly"]:
        return "只读" if column["key"] == _BLANK_READ_COLUMN else "只读，不导入"
    return "必填" if column["required"] else "选填"


def cell_notes(descriptor: Dict[str, Any]) -> List[str]:
    """模板表头每一列的批注。只留一句示例值，规则一律去说明表看，避免同一段话贴满整行。
    “技能已声明（只读）”在“技能工种编号”填“清除”且保留该列时会参与解释，批注直接用它的列说明，不另写一句漏掉前提的。"""
    sample, position, notes = descriptor["sample_rows"][0], 0, []
    for column in descriptor["columns"]:
        if column["readonly"]:
            notes.append(
                (column["value_hint"] if column["key"] == _BLANK_READ_COLUMN else "这是只读列，导入时不看这一列。")
                + "规则见「"
                + INSTRUCTION_SHEET
                + "」表。"
            )
            continue
        value = sample[position]
        position += 1
        notes.append(
            ("示例：" + value + "。" if value else "这一列可以留空。") + "规则见「" + INSTRUCTION_SHEET + "」表。"
        )
    return notes


def instructions_text(descriptor: Dict[str, Any]) -> str:
    """预检响应里那一段提示。就是说明表的通用规则接起来，不另写一份。"""
    return "".join(descriptor["general_rules"])


def instruction_rows(descriptor: Dict[str, Any]) -> List[List[str]]:
    """「填写说明」表的全部行。列说明、通用规则、换到新库、完整示例四段，中间空行分隔。"""
    rows: List[List[str]] = [[descriptor["display_name"] + "导入填写说明"], list(_HEADER)]
    rows.extend(
        [column["label"], _duty(column), column["value_hint"], column["error_hint"]] for column in descriptor["columns"]
    )
    rows.append([])
    rows.append(["通用规则"])
    rows.extend([rule] for rule in descriptor["general_rules"])
    rows.append([])
    rows.append([CARRY_OVER_HEADING])
    rows.append([descriptor["carry_over"]["rule"]])
    rows.append([])
    rows.append(["示例：照下面这样填在第一张「" + descriptor["sheet_name"] + "」表里"])
    rows.append([column["label"] for column in writable_columns(descriptor)])
    rows.extend(list(sample) for sample in descriptor["sample_rows"])
    return rows
