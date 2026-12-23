from __future__ import annotations

import re


def build_numeric_names(names):
    numeric_names = {}
    for name in names:
        match = re.match(r"([0-9]+)(.+)$", name)
        if match:
            numeric_names.setdefault(match.group(2), []).append((match.group(1), name))
    return numeric_names


def compact_name_ambiguities(rows, numeric_names):
    issues = []
    for seq, name in rows:
        digits = str(seq)
        for prefix, registered in numeric_names.get(name, ()):
            remaining = digits[: -len(prefix)]
            if digits.endswith(prefix) and remaining and remaining.strip("0"):
                issues.append(
                    (
                        seq,
                        "工序号和数字开头的工种名可能混在一起，请加冒号明确“"
                        + remaining
                        + ": "
                        + registered
                        + "”或“"
                        + digits
                        + ": "
                        + name
                        + "”；原输入没有自动改写。",
                    )
                )
                break
    return issues
