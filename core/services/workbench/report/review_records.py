"""Render ledger reports without reinterpreting completion."""

from core.services.report.plan_labels import NOT_APPLICABLE_LABEL

#: 外协工序不占本厂设备、人员：计划与逐次报工的设备、人员都写“不适用”，不写成“未填写”。
NOT_APPLICABLE_RESOURCE = {"ref": None, "label": NOT_APPLICABLE_LABEL}


def build_resource_directory(resources, actual_resources):
    """逐次报工实际设备、人员的名称目录；在 ``project_report_facts`` 中一次构建供本次请求复用。"""
    result = {}
    for kind, collection in (("machine", "machines"), ("operator", "operators")):
        result[kind] = {row["ref"]: row for row in resources[kind].values()}
        result[kind].update((row["ref"], {key: row[key] for key in ("ref", "label", "available")})
                            for row in actual_resources[collection])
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


def project_records(operation, directory, reports, report_gaps):
    common = {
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
    external = operation["operation_source"] == "external"
    records = []
    for report in reports:
        row = {
            **report.to_dict(),
            **common,
            "projection_index": len(records),
            "record_kind": "production_report",
            "record_kind_label": "逐次报工",
            "event_time": report.actual_end or report.actual_start,
            "recorded_at_time_basis": "factory_local",
            "data_quality": "incomplete" if report.report_ref in report_gaps else "complete",
        }
        for kind, actual_ref in (("machine", report.actual_machine_ref), ("operator", report.actual_operator_ref)):
            resource = NOT_APPLICABLE_RESOURCE if external else actual_resource(directory, kind, actual_ref)
            row.update({kind + "_ref": resource["ref"], kind + "_label": resource["label"]})
        records.append(row)
    return records
