"""Render ledger reports without reinterpreting completion."""

from core.models.resource_identity import resource_display_label
from core.services.report.plan_labels import NOT_APPLICABLE_LABEL

#: 外协工序不占本厂设备、人员：计划与逐次报工的设备、人员都写“不适用”，不写成“未填写”。
NOT_APPLICABLE_RESOURCE = {"ref": None, "label": NOT_APPLICABLE_LABEL}


def build_resource_directory(resources, actual_resources):
    """逐次报工实际设备、人员的名称与业务编码目录；在 ``project_report_facts`` 中一次构建供本次请求复用。"""
    result = {}
    for kind, collection in (("machine", "machines"), ("operator", "operators")):
        result[kind] = {row["ref"]: row for row in resources[kind].values()}
        result[kind].update(
            (
                row["ref"],
                {
                    "ref": row["ref"],
                    "business_code": row["business_code"],
                    "label": resource_display_label(row["business_code"], row["label"]),
                    "available": row["available"],
                },
            )
            for row in actual_resources[collection]
        )
    return result


def choice_directory(resources, actual_resources):
    return {**build_resource_directory(resources, actual_resources), "batch": resources["batch"]}


def actual_resource(directory, kind, ref):
    """A report's actual resource from ``directory``, which holds every resource the window's effective reports
    record: a report only records an active ref of its kind and refs are deactivated, never deleted, so the ledger
    (``ExecutionLedgerReader.resources``) reads back a deleted resource's inactive ref too."""
    if ref is None:
        return {"ref": None, "label": "未填写"}
    return directory[kind][ref]


def _operation_record_common(operation):
    return {
        key: operation[key]
        for key in (
            "operation_ref",
            "batch_ref",
            "batch_label",
            "operation_label",
            "operation_source",
            "processing_hours_applicable",
            "supplier_ref",
            "supplier_label",
        )
    }


def _build_record_row(common, *, external: bool, directory, report, report_gaps, projection_index: int):
    row = {
        **report.to_dict(),
        **common,
        "projection_index": projection_index,
        "record_kind": "production_report",
        "record_kind_label": "逐次报工",
        "event_time": report.actual_end or report.actual_start,
        "data_quality": "incomplete" if report.report_ref in report_gaps else "complete",
    }
    for kind, actual_ref in (("machine", report.actual_machine_ref), ("operator", report.actual_operator_ref)):
        resource = NOT_APPLICABLE_RESOURCE if external else actual_resource(directory, kind, actual_ref)
        row.update({kind + "_ref": resource["ref"], kind + "_label": resource["label"]})
    return row


def project_record_row(operation, directory, report, report_gaps, projection_index: int):
    """物化单条命中的逐次报工展示行，供报工专题按页补全消费。"""
    return _build_record_row(
        _operation_record_common(operation),
        external=operation["operation_source"] == "external",
        directory=directory,
        report=report,
        report_gaps=report_gaps,
        projection_index=projection_index,
    )


def project_records(operation, directory, reports, report_gaps):
    common = _operation_record_common(operation)
    external = operation["operation_source"] == "external"
    return [
        _build_record_row(
            common,
            external=external,
            directory=directory,
            report=report,
            report_gaps=report_gaps,
            projection_index=index,
        )
        for index, report in enumerate(reports)
    ]
