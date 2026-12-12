"""Typed, lossless template-copy helpers. Business codes are never identities."""

import json

#: 模板工序（PartOperations）与批次工序（BatchOperations）共有、复制时照抄原值的列。
SHARED_COLUMNS = ("seq", "op_type_id", "op_type_name", "source", "supplier_id", "setup_hours", "unit_hours", "ext_days")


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


def template_copy_payload(row, batch_id, machine_id, operator_id):
    """按模板复制出的新批次工序要写入的全部列。模板没有分件，复制出的是整批工序；模板也没有设备人员，
    ``machine_id``、``operator_id`` 由调用方显式给出（可为空）。"""
    return {
        **{key: row[key] for key in SHARED_COLUMNS},
        "op_code": operation_code(batch_id, row["seq"], None),
        "batch_id": batch_id,
        "piece_id": None,
        "machine_id": machine_id,
        "operator_id": operator_id,
    }


def instance_copy_payload(row, batch_id):
    """复制批次工序得到的新工序要写入的全部列：照抄原工序的分件与设备人员。"""
    return {
        **{key: row[key] for key in SHARED_COLUMNS},
        "op_code": operation_code(batch_id, row["seq"], row["piece_id"]),
        "batch_id": batch_id,
        "piece_id": row["piece_id"],
        "machine_id": row["machine_id"],
        "operator_id": row["operator_id"],
    }
