"""导入文件表头的唯一匹配器：各表给自己的“合法表头 → 字段”，认列、报错和近似建议都在这里。"""

from difflib import get_close_matches
from typing import Any, Callable, List, Mapping, Optional

from core.models.workbench_resource_input import PYTHON38_ISSPACE_CHARS

#: 两个字的中文列名错一个字，相似度正好是 0.5；difflib 默认的 0.6 会漏掉这类最常见的笔误。
_SUGGESTION_CUTOFF = 0.5


def _header_text(value: Any) -> str:
    """表头格的文字：去首尾空白；空格子是空串。XLSX 表头格不是文字（数字、日期）时按它的写法原样点名。"""
    if value is None:
        return ""
    return value.strip(PYTHON38_ISSPACE_CHARS) if type(value) is str else str(value)


def _unknown(position: int, text: str, names: Mapping[str, Optional[str]]) -> str:
    if not text:
        return "表头第 " + str(position) + " 列是空的，没有导入。请照模板填上列名，或删掉这一列。"
    suggestions = get_close_matches(text, names, n=2, cutoff=_SUGGESTION_CUTOFF)
    hint = "是否想填：" + "、".join("“" + name + "”" for name in suggestions) + "？" if suggestions else ""
    return "表头第 " + str(position) + " 列“" + text + "”认不出，没有导入。" + hint + "请照模板里的列名填写。"


def match_headers(
    values,
    names: Mapping[str, Optional[str]],
    required: Mapping[str, str],
    *,
    error: Callable[..., Exception],
) -> List[Optional[str]]:
    """把文件第一行认成每一列的字段，返回的列表长度就是表头列数。

    ``names`` 是本表全部合法表头文字（含别名）到字段的映射，字段是 None 的列认得、但不导入（例如旧版导出的只读列）；
    ``required`` 是必须有的字段到它在模板里的列名。表头文字去首尾空白后精确匹配，不自动改名；末尾表头为空的列不算表头列，
    这些列下面填了东西，由各表按多余列报（``has_extra_columns``），全空就放行。认不出的列（含中间的空表头）、
    两列认成同一个字段、缺必须有的列都整份拒收：``error(message, row, field)`` 与 ``source_rows`` 的 ``error`` 同一签名。
    """
    texts = [_header_text(value) for value in values]
    while texts and not texts[-1]:
        texts.pop()
    fields: List[Optional[str]] = []
    seen = {}
    for position, text in enumerate(texts, 1):
        if text not in names:
            raise error(_unknown(position, text, names), 1, "headers")
        field = names[text]
        if field is not None:
            if field in seen:
                first, first_text = seen[field]
                raise error(
                    "表头第 "
                    + str(first)
                    + " 列“"
                    + first_text
                    + "”和第 "
                    + str(position)
                    + " 列“"
                    + text
                    + "”是同一列，没有导入。请删掉其中一列。",
                    1,
                    "headers",
                )
            seen[field] = (position, text)
        fields.append(field)
    missing = [label for field, label in required.items() if field not in seen]
    if missing:
        raise error(
            "表头缺少" + "、".join("“" + label + "”" for label in missing) + "列，没有导入。请照模板补上后重新上传。",
            1,
            "headers",
        )
    return fields
