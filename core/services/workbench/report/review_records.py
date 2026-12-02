"""Render ledger reports without reinterpreting completion."""


def resource_directory(facts):
    """逐次报工实际设备、人员的名称目录。工作区读了筛选选项时，选项目录就是按同一份资源建的这张表，直接用。"""
    return facts["choices"] or _resource_directory(facts["resources"], facts["ledger"]["resources"])


def choice_directory(resources, actual_resources):
    return {**_resource_directory(resources, actual_resources), "batch": resources["batch"]}


def _resource_directory(resources, actual_resources):
    result = {}
    for kind, collection in (("machine", "machines"), ("operator", "operators")):
        result[kind] = {row["ref"]: row for row in resources[kind].values()}
        result[kind].update((row["ref"], {key: row[key] for key in ("ref", "label", "available")})
                            for row in actual_resources[collection])
    return result


def actual_resource(directory, kind, ref):
    """A report's actual resource from ``directory``, which holds every resource the window's effective reports
    record: a report only records an active ref of its kind and refs are deactivated, never deleted, so the ledger
    (``ExecutionLedgerReader.resources``) reads back a deleted resource's inactive ref too."""
    if ref is None:
        return {"ref": None, "label": "未填写"}
    return directory[kind][ref]


def project_records(projection, operation, directory):
    common = {key: operation[key] for key in ("operation_ref", "batch_ref", "batch_label", "operation_label", "operation_source")}
    records = []
    incomplete_reports = {gap.get("report_ref") for gap in projection["data_gaps"] if gap.get("report_ref")}
    for report in projection["reports"]:
        records.append({**report, **common, "projection_index": len(records), "record_kind": "production_report",
            "record_kind_label": "逐次报工", "event_time": report["actual_end"] or report["actual_start"],
            "recorded_at_time_basis": "factory_local",
            "data_quality": "incomplete" if report["report_ref"] in incomplete_reports else "complete"})
    for row in records:
        for kind in ("machine", "operator"):
            resource = actual_resource(directory, kind, row["actual_" + kind + "_ref"])
            row.update({kind + "_ref": resource["ref"], kind + "_label": resource["label"]})
    return records
