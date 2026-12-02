"""Typed, lossless template-copy helpers. Business codes are never identities."""

import json

#: 模板工序（PartOperations）与批次工序（BatchOperations）共有、复制时照抄原值的列。
_SHARED_COLUMNS = ("seq", "op_type_id", "op_type_name", "source", "supplier_id", "setup_hours", "unit_hours", "ext_days")


def typed_value(value):
    if value is None:
        return ["null", None]
    if type(value) is bytes:
        return ["blob", value.hex()]
    if type(value) is float:
        return ["real", value.hex()]
    if type(value) is int:
        return ["integer", str(value)]
    if type(value) is str:
        return ["text", value]
    raise TypeError("Unsupported SQLite lineage value: " + type(value).__name__)


def snapshot(row):
    return json.dumps(
        {key: typed_value(value) for key, value in row.items()},
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def operation_code(batch_id, sequence, piece):
    return batch_id + "_" + str(sequence).zfill(2) + ("_" + piece if piece is not None else "")


def copy_payload(row, batch_id, *, from_template):
    """新批次工序要写入的全部列。模板没有分件和设备人员，按模板复制出的工序不分件、设备人员待指定；
    复制批次工序则保留原工序的分件和设备人员。"""
    piece = None if from_template else row["piece_id"]
    return {
        **{key: row[key] for key in _SHARED_COLUMNS},
        "op_code": operation_code(batch_id, row["seq"], piece),
        "batch_id": batch_id,
        "piece_id": piece,
        "machine_id": None if from_template else row["machine_id"],
        "operator_id": None if from_template else row["operator_id"],
    }
