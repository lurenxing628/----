"""Inject the opt-in isolated complex sample through production HTTP contracts."""

import json
import os
from pathlib import Path

from .sample_data import sample_blueprint
from .sample_exercise import exercise_sample
from .sample_http import BASE, SampleClient, SampleProgress

_KINDS = (
    ("op_types", "op_type"),
    ("machine_groups", "machine_group"),
    ("shift_profiles", "shift_profile"),
    ("machines", "machine"),
    ("operators", "operator"),
    ("suppliers", "supplier"),
    ("materials", "material"),
)
_RELATIONS = {
    "op_type_codes": ("op_type_refs", "op_type"),
    "group_code": ("group_ref", "machine_group"),
    "skill_codes": ("skill_refs", "op_type"),
    "shift_profile_code": ("shift_profile_ref", "shift_profile"),
}


class SampleInjector:
    def __init__(self, client, progress, blueprint):
        self.client, self.progress, self.blueprint = client, progress, blueprint
        self.refs = {kind: {} for _, kind in _KINDS}
        self.refs.update(part={}, batch={})
        self.operation_refs = {}
        self._global_calendar_months = {}

    def resource(self, kind, row):
        payload = {key: row[key] for key in ("business_code", "label", "fields")}
        if "relationships" in row:
            relations = {}
            for key, value in row["relationships"].items():
                field, target = _RELATIONS[key]
                relations[field] = (
                    [self.refs[target][code] for code in value] if isinstance(value, list) else self.refs[target][value]
                )
            payload["relationships"] = relations
        ref = self.client.create(kind, payload)
        self.refs[kind][row["business_code"]] = ref
        return {"ref": ref, "business_code": row["business_code"]}

    def permissions(self, row):
        ref = self.refs["operator"][row["operator_code"]]
        path = BASE + "/entities/operator/" + ref
        changes = [
            {
                "op": "add",
                "machine_ref": self.refs["machine"][code],
                "before_state": None,
                "after_state": {
                    "skill_level": "normal",
                    "is_primary": "yes" if index == 0 else "no",
                },
            }
            for index, code in enumerate(row["machine_codes"])
        ]
        return self.client.command_changes(path + "/machine-permissions/confirm", {"changes": changes})["result"]

    def part(self, row):
        collection = BASE + "/entities/part"
        payload = {key: row[key] for key in ("business_code", "label", "remark")}
        payload["route_raw"] = None
        ref = self.client.command_plain(BASE + "/process/parts/create", payload)["data"]["entity_ref"]
        self.refs["part"][row["business_code"]] = ref
        route = {
            "mode": "rows",
            "rows": [{"seq": op["seq"], "op_type_name": self._op_name(op["op_type_code"])} for op in row["operations"]],
        }
        preview = self.client.post(BASE + "/process/" + ref + "/route-preview", route)["data"]
        self.client.command_preview(BASE + "/process/" + ref + "/route_confirm", preview["preview_ref"])
        detail = self.client.document(collection + "/" + ref)
        operations = {op["sequence"]: op for op in detail["data"]["operations"] if op["status"] == "active"}
        source = {
            "operations": [
                {
                    "ref": operations[op["seq"]]["ref"],
                    "source": op["source"],
                    "op_type_ref": self.refs["op_type"][op["op_type_code"]],
                    "supplier_ref": self.refs["supplier"][op["supplier_code"]] if op["supplier_code"] else None,
                }
                for op in row["operations"]
            ],
            "discard_group_refs": [],
        }
        self._stage(ref, "source_confirm", source, detail)
        if row["groups"]:
            detail = self.client.document(collection + "/" + ref)
            groups = {
                "groups": [
                    {
                        "ref": None,
                        "operation_refs": [operations[seq]["ref"] for seq in group["sequences"]],
                        "supplier_ref": self.refs["supplier"][group["supplier_code"]],
                        "total_days": group["total_days"],
                    }
                    for group in row["groups"]
                ],
                "discard_group_refs": [group["ref"] for group in detail["data"]["external_groups"]],
            }
            self._stage(ref, "groups_confirm", groups, detail)
        detail = self.client.get(collection + "/" + ref)
        hours = {
            "expected_part_revision": detail["revision"],
            "operations": [
                dict(
                    ref=operations[op["seq"]]["ref"],
                    **(
                        {"setup_hours": op["setup_hours"], "unit_hours": op["unit_hours"]}
                        if op["source"] == "internal"
                        else {"external_days": op["external_days"]}
                    ),
                )
                for op in row["operations"]
            ],
            "groups": [{"ref": group["ref"], "total_days": group["total_days"]} for group in detail["external_groups"]],
        }
        self.client.command_plain(BASE + "/process/" + ref + "/hours_confirm", hours)
        return {"ref": ref, "operation_count": len(operations), "external_group_count": len(hours["groups"])}

    def _op_name(self, code):
        return next(row["label"] for row in self.blueprint["resources"]["op_types"] if row["business_code"] == code)

    def _stage(self, ref, action, value, detail):
        path = BASE + "/process/" + ref
        preview = self.client.post(
            path + "/stage-preview", {"action": action, "input": value, "source_stamp": detail["meta"]["source_stamp"]}
        )["data"]
        return self.client.command_preview(path + "/" + action, preview["preview_ref"])

    def batch(self, row):
        path = BASE + "/entities/batch"
        # 样例零件的工艺都已齐，建批命令同事务按模板生成工序。
        created = self.client.command_plain(
            path + "/create",
            {
                "business_code": row["business_code"],
                "part_ref": self.refs["part"][row["part_code"]],
                "fields": row["fields"],
            },
        )["data"]
        ref = created["entity_ref"]
        self.refs["batch"][row["business_code"]] = ref
        path += "/" + ref
        detail = self.client.get(path)
        self.operation_refs[row["business_code"]] = {str(op["sequence"]): op["ref"] for op in detail["operations"]}
        if row["materials"]:
            rows = [
                {
                    "row_key": None,
                    "material_ref": self.refs["material"][item["material_code"]],
                    "required_quantity": item["required_quantity"],
                    "available_quantity": item["available_quantity"],
                    "operation_ref": self.operation_refs[row["business_code"]][str(item["operation_seq"])]
                    if item["operation_seq"] is not None
                    else None,
                    "arrivals": item["arrivals"],
                }
                for item in row["materials"]
            ]
            self.client.command_plain(
                path + "/materials_update",
                {
                    "expected_batch_revision": detail["revision"],
                    "rows": rows,
                    "removed_keys": [],
                },
            )
        return {"ref": ref, "operation_count": created["operation_count"], "material_count": len(row["materials"])}

    def _global_calendar_basis(self, date_str):
        key = (date_str[:4], str(int(date_str[5:7])))
        cached = self._global_calendar_months.get(key)
        if cached is None or date_str not in cached["days"]:
            month = self.client.get(BASE + "/calendar/month?year=" + key[0] + "&month=" + key[1])
            cached = {
                "default_revision": month["default_revision"],
                "days": {
                    day["date"]: (
                        None
                        if day["calendar_ref"] is None or day["day_revision"] is None
                        else {"calendar_ref": day["calendar_ref"], "revision": day["day_revision"]}
                    )
                    for day in month["days"]
                },
            }
            self._global_calendar_months[key] = cached
        return {
            "expected_day": cached["days"].pop(date_str),
            "expected_default_revision": cached["default_revision"],
        }

    def calendar(self, row, operator=False):
        date = row["date"]
        if operator:
            path = BASE + "/entities/operator/" + self.refs["operator"][row["operator_code"]] + "/calendar"
            month = self.client.get(path + "/month?year=" + date[:4] + "&month=" + str(int(date[5:7])))
            day = next(item for item in month["days"] if item["date"] == date)
            expected_day = (
                None
                if day["calendar_ref"] is None or day["day_revision"] is None
                else {"calendar_ref": day["calendar_ref"], "revision": day["day_revision"]}
            )
            payload = {
                "date": date,
                "fields": row["fields"],
                "expected_operator_revision": month["operator_revision"],
                "expected_day": expected_day,
                "expected_default_revision": month["default_revision"],
            }
        else:
            path = BASE + "/calendar"
            payload = {"date": date, "fields": row["fields"], **self._global_calendar_basis(date)}
        return self.client.command_plain(path + "/upsert", payload)["result"]

    def downtime(self, row):
        path = BASE + "/entities/machine/" + self.refs["machine"][row["machine_code"]] + "/downtimes"
        return self.client.command_plain(path + "/create", row["fields"])["result"]

    def inject(self):
        for plural, kind in _KINDS:
            for row in self.blueprint["resources"][plural]:
                self.progress.step(
                    kind + ":" + row["business_code"], lambda row=row, kind=kind: self.resource(kind, row)
                )
        for row in self.blueprint["operator_machine_permissions"]:
            self.progress.step("permissions:" + row["operator_code"], lambda row=row: self.permissions(row))
        for name, method in (
            ("calendar_days", self.calendar),
            ("operator_calendar_days", lambda row: self.calendar(row, True)),
            ("machine_downtimes", self.downtime),
            ("parts", self.part),
            ("batches", self.batch),
        ):
            for index, row in enumerate(self.blueprint[name], 1):
                self.progress.step(name + ":" + str(index), lambda row=row, method=method: method(row))
        self.progress.report.update(
            state="seeded",
            counts={
                "batches": len(self.refs["batch"]),
                "operations": sum(len(value) for value in self.operation_refs.values()),
                "parts": len(self.refs["part"]),
                "resources": {kind: len(self.refs[kind]) for _, kind in _KINDS},
                "calendar_days": len(self.blueprint["calendar_days"]),
                "downtimes": len(self.blueprint["machine_downtimes"]),
            },
            refs=self.refs,
            operation_refs=self.operation_refs,
            schedule_window=self.blueprint["schedule_window"],
            blueprint=self.blueprint,
            exercise_state="not_run",
        )
        self.progress.save()
        return self.progress.report


def inject_sample(base_url, output, batch_count=100, operation_count=50):
    client = SampleClient(base_url)
    progress = SampleProgress(output, client)
    blueprint = sample_blueprint(batch_count, operation_count)
    return SampleInjector(client, progress, blueprint).inject()


def main(runtime_dir, *, data_root: str, sample_mode: bool) -> int:
    if not sample_mode:
        raise RuntimeError("请使用启用复杂样例入口，不能向正式数据注入样例。")
    runtime_dir = Path(runtime_dir).resolve()
    raw_data_root = str(data_root or "").strip()
    if not raw_data_root:
        raise RuntimeError("样例注入缺少独立数据目录，没有注入任何资料。")
    resolved_data_root = Path(raw_data_root).resolve()
    formal_data_root = (runtime_dir / "user-data").resolve()
    if os.path.normcase(str(resolved_data_root)) == os.path.normcase(str(formal_data_root)):
        raise RuntimeError("样例数据目录不能指向正式 user-data，没有注入任何资料。")
    report_path = resolved_data_root / "sample-acceptance.json"
    if report_path.exists():
        previous = json.loads(report_path.read_text(encoding="utf-8"))
        if previous.get("state") == "complete":
            return 0
        raise RuntimeError("上次样例注入未完成，已保留数据和记录。请查看 sample-acceptance.json，不会自动重试。")
    contract = json.loads((resolved_data_root / "logs" / "aps_runtime.json").read_text(encoding="utf-8"))
    expected_db = resolved_data_root / "db" / "aps.db"
    if (
        contract.get("sample_mode") is not True
        or os.path.normcase(os.path.abspath(contract["runtime_dir"])) != os.path.normcase(str(runtime_dir))
        or os.path.normcase(os.path.abspath(contract["db_path"])) != os.path.normcase(str(expected_db))
    ):
        raise RuntimeError("样例启动记录指向其他数据目录，没有注入任何资料。")
    base_url = "http://{}:{}".format(contract["host"], contract["port"])
    health = SampleClient(base_url).document("/system/health")
    if health.get("app") != "aps" or health.get("pid") != contract["pid"]:
        raise RuntimeError("样例后台与本目录启动记录对不上，没有注入任何资料。")
    try:
        exercise_sample(base_url, inject_sample(base_url, report_path), output=report_path)
    except FileExistsError as exc:
        raise RuntimeError(
            "已有样例准备记录，不会重复注入。请查看 sample-acceptance.json 或用 Start.cmd 打开已有样例。"
        ) from exc
    return 0
