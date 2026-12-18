"""openpyxl 单元格到业务值的翻译，七个文件读取器共用。

原来每个家族各写一份"这个格子能不能用、值是多少"：错误值的判定重复了七次，
而 Excel 的**数字格式**一次也没处理。后果是效率列被悄悄缩小 100 倍——用户把格子设成
百分比格式填 90%，Excel 存的是 0.9，读取层当成"效率 0.9%"写进库；0.9 又正好落在
0–200 的值域里，所以连报错都不会有。

取值口径：**按格子实际生效的显示格式认它是什么，按格子里的实际值取数**。百分比格式的格子
乘 100（存 0.9 读成 90），显示位数不参与取值：实际 99.5%、只显示成 100% 的格子读成 99.5。
这与 read_date 接受原生日期格子是同一条原则——尊重 Excel 的格式语义，而不是把存储值直接
当业务值。误设百分比格式的情况还原后基本都会撞上各列自己的值域上限（填 100 显示 10000%，
还原成 10000 超过 200 被拒），仍然 fail loud。

日期时间同一口径：百分比、日期时间和普通数字都按 serial_datetime_kind 认出的实际生效段区分，
不用 openpyxl 只看第一段格式的预转。

这里只做翻译，不产出面向用户的文案：各家族的措辞留在它们自己的 codec 里，那些目录在
tools/scan_ui_copy.py 的扫描范围内，core/services/common 不在。
"""

from __future__ import annotations

import math
import re
import zlib
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from typing import Any, Tuple, Type, cast
from xml.etree import ElementTree
from zipfile import BadZipFile

#: 数字格式里被引号包起来的部分是字面量文本，`\x` 是转义字符，`_.` / `*.` 是留白/填充修饰，都不表示百分比。
#: 例如 `0.00"%"` 显示一个百分号但并不把数值放大 100 倍。
_FORMAT_LITERALS = re.compile(r'\\.|"[^"]*"|[_*].')
_CONDITION = re.compile(r"\[(<=|>=|<>|<|>|=)\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\]")
#: 颜色、区域、条件这类方括号标签不显示内容；累计时长 [h]/[mm]/[ss] 显示时长，留给 serial_datetime_kind 认成 elapsed。
_BRACKET_TAG = re.compile(r"\[(?![hms]+\])[^\]]*\]", re.IGNORECASE)

#: 乘 100 会引入二进制浮点噪声（0.07 * 100 = 7.000000000000001），
#: 按 10 位小数收一下；业务上没有哪一列需要比这更细的精度。
_PERCENT_DECIMALS = 10

#: ECMA-376 §18.8.30 规定、openpyxl 3.0.10 的 BUILTIN_FORMATS 没收录的内置数字格式。中文版 Excel 的“年月日”
#: “时分”等格式在文件里只记编号、不带格式代码，openpyxl 读出来一律是 General；按编号还原成用户看到的格式。
_IMPLIED_BUILTIN_FORMATS = {
    **dict.fromkeys((27, 36, 50, 52, 57), 'yyyy"年"m"月"'),
    **dict.fromkeys((28, 29, 51, 53, 54, 58), 'm"月"d"日"'),
    30: 'm-d-yy',
    31: 'yyyy"年"m"月"d"日"',
    32: 'h"时"mm"分"',
    33: 'h"时"mm"分"ss"秒"',
    **dict.fromkeys((34, 55), '上午/下午h"时"mm"分"'),
    **dict.fromkeys((35, 56), '上午/下午h"时"mm"分"ss"秒"'),
    67: '0%',
    68: '0.00%',
    71: 'd/m/yyyy',
    72: 'd-mmm-yy',
    73: 'd-mmm',
    74: 'mmm-yy',
    75: 'h:mm',
    76: 'h:mm:ss',
    77: 'd/m/yyyy h:mm',
    78: 'mm:ss',
    79: '[h]:mm:ss',
    80: 'mm:ss.0',
    81: 'd/m/yy',
}


def xlsx_read_errors() -> Tuple[Type[Exception], ...]:
    """openpyxl 读取工作簿、行迭代与惰性样式属性时反映文件损坏的异常集合。"""
    # openpyxl 只在真正读 XLSX 时才导入，不进软件启动的导入链。
    from openpyxl.utils.exceptions import (
        CellCoordinatesException,
        InvalidFileException,
        ReadOnlyWorkbookException,
    )

    return (
        BadZipFile,
        OSError,
        ValueError,
        OverflowError,
        KeyError,
        IndexError,
        TypeError,
        ElementTree.ParseError,
        zlib.error,
        InvalidFileException,
        CellCoordinatesException,
        ReadOnlyWorkbookException,
    )


def open_readonly_xlsx_workbook(content: bytes) -> Any:
    """只读打开 XLSX，公式格读 Excel 保存的计算结果，数字格一律交出原数，由 serial_datetime_kind 按实际生效的那段格式认。

    没保存计算结果的公式格读出来是空的，和空格子分不出来，要由读取层按工作表 XML 另行认出。
    openpyxl 只看第一段格式就把数字预转成日期：``[<=1000]yyyy-mm-dd;0`` 里显示成数字的 3000000 超出日期范围，
    会被伪报成 #VALUE! 错误格。清空它的日期样式表，就不做这一步预转。打不开的文件由调用方按各自的边界拒绝。
    """
    # openpyxl 只在真正读 XLSX 时才导入，不进软件启动的导入链。
    from openpyxl import load_workbook

    wb: Any = load_workbook(BytesIO(content), read_only=True, data_only=True, keep_links=False)
    wb._date_formats = set()
    return wb


def is_error_value(cell: Any) -> bool:
    """这个格子显示的是 Excel 错误值（如 #DIV/0!，含公式算出并保存下来的错误），取不到实际值。"""
    return cell.data_type == "e"


def _matches_condition(op: str, threshold: float, value: float) -> bool:
    if op == "<=":
        return value <= threshold
    if op == ">=":
        return value >= threshold
    if op == "<>":
        return value != threshold
    if op == "<":
        return value < threshold
    if op == ">":
        return value > threshold
    return value == threshold


def _active_format_section(number_format: Any, value: float) -> str:
    """Excel 显示这个数时实际套用的那一段格式，字面量和方括号标签换成空格；没有可用的段就是空串。

    换成空格而不是删掉：``yyyy-mm-dd" ("ddd")" hh:mm`` 删掉字面量会把日号 ``dd`` 和星期 ``ddd`` 粘成一个词。
    """
    if not number_format:
        return ""
    text = _FORMAT_LITERALS.sub(" ", number_format)
    sections = text.split(";")[:3]
    conds = [_CONDITION.search(sec) for sec in sections[:2]]
    active_section = ""
    if any(conds):
        for idx, cond in enumerate(conds):
            if cond is not None and _matches_condition(cond.group(1), float(cond.group(2)), value):
                active_section = sections[idx]
                break
        else:
            for idx, sec in enumerate(sections):
                if idx >= len(conds) or conds[idx] is None:
                    active_section = sec
                    break
    elif value > 0:
        active_section = sections[0]
    elif value < 0:
        active_section = sections[1] if len(sections) >= 2 else sections[0]
    else:
        active_section = sections[2] if len(sections) >= 3 else sections[0]
    return _BRACKET_TAG.sub(" ", active_section)


def cell_number_format(cell: Any) -> Any:
    """格子在 Excel 里实际套用的数字格式。

    ``cell`` 是 open_readonly_xlsx_workbook 读出的格子。openpyxl 不认识的内置格式编号会读成 General，
    这时按格子样式里记的编号还原：真正的 General 只有编号 0；表里列出的中文/东亚日期时刻和百分比编号还原成对应格式，
    其余非零内置编号（如泰文数字 ``t0`` 的 59、分数的 69）都是显式设的数字格式，按普通数字格式 ``"0"`` 认。
    """
    fmt = cell.number_format
    if fmt == "General":
        num_fmt_id = cell.style_array.numFmtId
        if num_fmt_id:
            return _IMPLIED_BUILTIN_FORMATS.get(num_fmt_id, "0")
    return fmt


def serial_datetime_kind(number_format: Any, value: float) -> str:
    """数字格在 Excel 里按实际生效的那段格式显示成什么，九类互斥：

    ``percent`` 显示成百分比；``datetime`` 完整显示年月日和时分；``date`` 只显示日期（不含时刻）；
    ``clock`` 完整显示时分的纯时刻（含时、分，可带秒/上下午，不含年月日、星期或纪元）；
    ``partial_clock`` 残缺纯时刻（仅含时/分/秒/上下午但缺小时或分钟，例如 ``mm:ss``、``hh``、``ss``）；
    ``partial_datetime`` 同时含日期成分与时刻成分但缺项（例如缺年的 ``m/d h:mm``、缺分的 ``hh yyyy-mm-dd``）；
    ``elapsed`` 显示累计时长（段里有 ``[h]``/``[mm]``/``[ss]``），是一段时长，不是一天里的时刻；
    ``unsupported_temporal`` 仅显示星期或纪元（或星期/纪元配时刻而无年月日，如 ``ddd``/``aaaa``/``g``/``ddd h:mm``）；
    ``other`` 显示成普通数字、文本或 General。

    openpyxl 只看第一段格式决定要不要把数字转成 datetime，只填了日期的格子读出来又是午夜零点；
    按用户看到的那段格式区分，日期才不会被当成填了 00:00，时刻和日期也不会被当成数量或工时。
    按 Excel 的格式词法认：``m``/``mm`` 紧跟在小时后面或紧挨着秒才是分钟，否则是月；
    ``ddd``/``dddd`` 只显示星期，不算日号；``[h]``/``[mm]``/``[ss]`` 是累计时长，秒（含累计秒）后面的
    ``.000`` 是小数秒；``b`` 是佛历年，``g`` 是纪元名；``AM/PM``、``A/P``、中文版的 ``上午/下午`` 显示上下午，是时间成分，
    单独出现也不算数字；中文版的 ``aaa``/``aaaa`` 和 ``ddd``/``dddd`` 一样只显示星期。
    """
    section = _active_format_section(number_format, value).lower()
    if "%" in section:
        return "percent"
    if "general" in section or "#" in section or "?" in section:
        return "other"
    section, ampm_count = re.subn(r"am/pm|a/p|上午/下午", " ", section)
    section = re.sub(r"(\[s+\]|s+)\.0+", r"\1", section)
    if "0" in section:
        return "other"
    tokens = re.findall(r"\[[hms]+\]|y+|m+|d+|h+|s+|e+|b+|g+|a+|[a-z]+", section)
    parts = {"ampm"} if ampm_count else set()
    for idx, tok in enumerate(tokens):
        if tok.startswith("["):
            parts.add("elapsed")
        elif tok in ("aaa", "aaaa"):
            parts.add("weekday")
        elif tok[0] not in "ymdhsebg":
            return "other"
        elif tok[0] in ("y", "e", "b"):
            parts.add("year")
        elif tok[0] == "g":
            parts.add("era")
        elif tok[0] == "d":
            parts.add("day" if len(tok) <= 2 else "weekday")
        elif tok[0] == "h":
            parts.add("hour")
        elif tok[0] == "s":
            parts.add("second")
        elif len(tok) <= 2 and (
            (idx > 0 and tokens[idx - 1][0] == "h") or (idx + 1 < len(tokens) and tokens[idx + 1][0] == "s")
        ):
            parts.add("minute")
        else:
            parts.add("month")
    if "elapsed" in parts:
        return "elapsed"
    if not parts:
        return "other"
    has_date = bool(parts & {"year", "month", "day"})
    has_time = bool(parts & {"hour", "minute", "second", "ampm"})
    if {"year", "month", "day", "hour", "minute"}.issubset(parts):
        return "datetime"
    if has_date and not has_time:
        return "date"
    if parts <= {"hour", "minute", "second", "ampm"}:
        return "clock" if {"hour", "minute"}.issubset(parts) else "partial_clock"
    if has_date and has_time:
        return "partial_datetime"
    return "unsupported_temporal"


class ClockWithHiddenDate(time):
    """仅显示时刻但底层含日期的单元格值（继承 time：日期列按 time 拒绝、文本备注列按 str(time) 保真展示、班次时刻列按带隐藏日期拒绝）。"""


class PartialClock(time):
    """仅显示残缺时刻（缺少小时或分钟，如 mm:ss / hh / ss）的单元格值（继承 time：日期列按 time 拒绝、文本备注列按 str(time) 保真展示、班次时刻列按缺少时分拒绝）。"""


class ExcelCellDecodeError(ValueError):
    """单元格按生效的日期/时间格式换算或定型失败，仅携带结构化信息交由读取层格式化文案。"""

    def __init__(self, raw_value: Any, *, reason: str) -> None:
        self.raw_value = raw_value
        self.reason = reason
        super().__init__(reason)


#: Excel 只保 15 位有效数字：更长的数字格在 Excel 里已经失真，不当编号收。
_CODE_FLOAT_LIMIT = 10 ** 15


def code_cell_text(value: Any) -> str:
    """编号格的文字：文字原样（不去首尾空格，存量编号按原值精确匹配）；整数格写成整数文字，Excel 存成 ``1001.0``
    的整数在绝对值小于 10^15 时也一样；小数、更长的浮点、是否、日期时间抛 ``ExcelCellDecodeError(reason="not_code")``。

    各表在表头认出之后、按编号查库之前对自己的编号列调用，之后服务层只见到文字。"""
    if type(value) is str:
        return value
    if type(value) is int:
        return str(value)
    if type(value) is float and value.is_integer() and abs(value) < _CODE_FLOAT_LIMIT:
        return str(int(value))
    raise ExcelCellDecodeError(value, reason="not_code")


_DAY_MICROSECONDS = 86400 * 1_000_000


def excel_serial_second_tolerance(value: float) -> Decimal:
    """Excel 序列值在 IEEE-754 双精度与 openpyxl ``%.16g`` 写出下表示整秒的最大舍入容差（秒）。"""
    x = abs(float(value))
    ulp = math.ldexp(1.0, math.frexp(x)[1] - 53)
    return Decimal(86400) * (2 * Decimal.from_float(ulp) + Decimal(5).scaleb(Decimal(str(x)).adjusted() - 16))


def is_invalid_excel_date_serial(serial: Any, epoch: datetime) -> bool:
    """Excel 日期序列值域：至少为 1，且 1900 纪元下不存在序列 60（1900-02-29）。"""
    from openpyxl.utils.datetime import WINDOWS_EPOCH

    return serial < 1 or (epoch == WINDOWS_EPOCH and int(serial) == 60)


def _serial_day_and_time(value: float) -> Tuple[int, int]:
    """将非负 Excel 序列值拆成整日部分与日内微秒数；非零小数绝不进位成次日零点或抹回 00:00:00。"""
    serial_dec = Decimal(str(value))
    day_part = int(serial_dec)
    fraction = serial_dec - day_part
    if fraction == 0:
        return day_part, 0
    exact_seconds = fraction * 86400
    nearest_second = int(exact_seconds.to_integral_value(rounding=ROUND_HALF_UP))
    if 0 < nearest_second < 86400 and abs(exact_seconds - nearest_second) <= excel_serial_second_tolerance(value):
        return day_part, nearest_second * 1_000_000
    total_us = int((exact_seconds * 1_000_000).to_integral_value(rounding=ROUND_HALF_UP))
    if total_us <= 0:
        return day_part, 1
    if total_us >= _DAY_MICROSECONDS:
        return day_part, _DAY_MICROSECONDS - 1
    return day_part, total_us


def _decode_native_temporal(value: Any, number_format: Any, epoch: datetime) -> Any:
    """原生 ``<c t="d">`` ISO 日期时间格按工作簿纪元值域及显式套用的显示格式定型。"""
    from openpyxl.utils.datetime import from_excel, to_excel

    # Native date/time cells cannot contain pandas.NaT, the only nonnumeric return of to_excel.
    serial = cast(float, to_excel(value, epoch))
    if not number_format or number_format in ("General", "@"):
        if type(value) is not time and is_invalid_excel_date_serial(serial, epoch):
            raise ExcelCellDecodeError(value, reason="invalid_serial_date")
        return value
    kind = serial_datetime_kind(number_format, serial)
    if kind == "percent":
        return round(serial * 100, _PERCENT_DECIMALS)
    if kind == "other":
        return serial
    if kind == "unsupported_temporal":
        raise ExcelCellDecodeError(value, reason="weekday_or_era")
    if kind == "elapsed":
        if serial < 0:
            raise ExcelCellDecodeError(value, reason="out_of_range")
        return from_excel(serial, epoch, timedelta=True)
    if kind in ("clock", "partial_clock"):
        if serial < 0:
            raise ExcelCellDecodeError(value, reason="out_of_range")
        if isinstance(value, datetime):
            return ClockWithHiddenDate(value.hour, value.minute, value.second, value.microsecond)
        if type(value) is date:
            return ClockWithHiddenDate(0, 0)
        if kind == "partial_clock":
            return PartialClock(value.hour, value.minute, value.second, value.microsecond)
        return value
    if type(value) is time or is_invalid_excel_date_serial(serial, epoch):
        raise ExcelCellDecodeError(value, reason="invalid_serial_date")
    return value


def cell_value(value: Any, number_format: Any, *, epoch: datetime) -> Any:
    """按 Excel 实际生效的那段格式把已读出的原始单元格值还原成业务值（类型看显示格式，数值取格子里的实际值）。

    ``value`` 与 ``number_format`` 均已在 openpyxl 读取边界提取完毕，数字格交来的都是原数：
    显示成百分比的乘 100；显示成纯时刻（``clock``/``partial_clock``）的要求序列 ``>= 0``，含整日部分时优先返回
    ``ClockWithHiddenDate``，无隐藏日期时 ``clock`` 返回 ``time``、``partial_clock`` 返回 ``PartialClock``；
    显示成日期/日期时刻（``date``/``datetime``/``partial_datetime``）的要求序列 ``>= 1``（1900 纪元同时拒绝序列 60），
    按工作簿纪元 ``epoch`` 与十进制小数换算为 ``datetime``，不让微秒舍入吞掉隐藏时刻或进位次日；
    仅显示星期或纪元（``unsupported_temporal``）抛 ``ExcelCellDecodeError(reason="weekday_or_era")``；
    显示累计时长的要求序列 ``>= 0`` 并换成 ``timedelta``；超出范围的抛 ``ExcelCellDecodeError(reason="out_of_range")``；
    其余数字原样返回。

    bool 不走还原：Python 里 type(True) is bool 而不是 int，这里的 type 判断
    天然把它挡在外面，交给各家族自己去拒绝。
    """
    if isinstance(value, (datetime, date, time)):
        return _decode_native_temporal(value, number_format, epoch)
    if type(value) not in (int, float):
        return value
    kind = serial_datetime_kind(number_format, value)
    if kind == "percent":
        return round(value * 100, _PERCENT_DECIMALS)
    if kind == "other":
        return value
    if kind == "unsupported_temporal":
        raise ExcelCellDecodeError(value, reason="weekday_or_era")
    if isinstance(value, float) and not math.isfinite(value):
        raise ExcelCellDecodeError(value, reason="out_of_range")
    # openpyxl 只在真正读 XLSX 时才导入，不进软件启动的导入链。
    from openpyxl.utils.datetime import WINDOWS_EPOCH, from_excel

    if kind == "elapsed":
        if value < 0:
            raise ExcelCellDecodeError(value, reason="out_of_range")
        try:
            return from_excel(value, epoch, timedelta=True)
        except (OverflowError, ValueError) as exc:
            raise ExcelCellDecodeError(value, reason="out_of_range") from exc
    if kind in ("clock", "partial_clock"):
        if value < 0:
            raise ExcelCellDecodeError(value, reason="out_of_range")
        day_part, total_us = _serial_day_and_time(value)
        try:
            _ = epoch + timedelta(days=day_part)
        except OverflowError as exc:
            raise ExcelCellDecodeError(value, reason="out_of_range") from exc
        secs, us = divmod(total_us, 1_000_000)
        mins, sec = divmod(secs, 60)
        hour, minute = divmod(mins, 60)
        if day_part >= 1:
            return ClockWithHiddenDate(hour, minute, sec, us)
        if kind == "partial_clock":
            return PartialClock(hour, minute, sec, us)
        return time(hour, minute, sec, us)
    if is_invalid_excel_date_serial(value, epoch):
        raise ExcelCellDecodeError(value, reason="invalid_serial_date")
    day_part, total_us = _serial_day_and_time(value)
    if epoch == WINDOWS_EPOCH and day_part < 60:
        day_part += 1
    try:
        return epoch + timedelta(days=day_part, microseconds=total_us)
    except OverflowError as exc:
        raise ExcelCellDecodeError(value, reason="out_of_range") from exc
