"""Static enabled-resource counts, not calendar capacity or scheduled utilization."""

from collections import Counter, defaultdict
from typing import Any, Dict, Optional

from core.models.resource_capabilities import (
    machine_type_index,
    supports_source,
)
from core.models.workbench_resource_status import public_resource_status
from core.services.personnel.operator_qualification import OperatorQualificationService
from data.repositories.workbench_resource_metrics_repo import WorkbenchResourceMetricsRepository

AVAILABILITY_BASIS = "enabled_authorized_matching"
RESOURCE_KEYS = {
    "op_type": "op_type_id",
    "machine": "machine_id",
    "operator": "operator_id",
    "supplier": "supplier_id",
    "machine_group": "group_id",
    "shift_profile": "profile_id",
}
_INTERNAL = {"op_type", "machine_capabilities", "machine", "operator", "operator_profiles", "skills", "authorizations"}
_EXTERNAL = {"op_type", "supplier", "capabilities", "policies"}
READ_FACTS = {
    "machine": {"machine", "machine_capabilities", "op_type", "groups", "machine_group"},
    "operator": {
        "operator",
        "operator_profiles",
        "skills",
        "authorizations",
        "op_type",
        "machine",
        "shift_profile",
        "shift_pattern",
    },
    "supplier": _EXTERNAL,
    "machine_group": {"machine_group", "groups", "machine"},
    "shift_profile": {"shift_profile", "shift_pattern", "operator_profiles", "operator"},
}
READ_FACTS["op_type"] = set().union(_INTERNAL, _EXTERNAL, *READ_FACTS.values())
# 统计卡的口径说明，按它说明的计数键登记（工种页的能力计数，设备页的设备组数，人员页的技能登记数）。
_BASIS = {
    "linked_machines": "绑定所选自制工种的全部设备，含停机和停用的设备。",
    "available_operators": "启用、对匹配设备有授权、并符合技能资格规则的人数，同一人只算一次；没算班表和当前占用。",
    "without_machines": "所选自制工种里一台设备都没绑的工种数，不是说设备都占满了。",
    "available_suppliers": "启用并且能做所选外协工种的供应商数，同一家只算一次。",
    "skills": "已登记的人员与自制工种关系条数；旧的设备授权不算技能登记。",
    "groups": "筛选范围内设备实际绑定的不同设备组数。",
}


def _counts_basis(counts):
    """只说明这组统计实际返回的计数键。"""
    return {key: _BASIS[key] for key in counts if key in _BASIS}


class WorkbenchResourceMetricsService:
    def __init__(self, conn, logger=None, *, facts=None):
        """``facts`` supplies a command's captured resource closure; otherwise facts load from SQLite on first use."""
        self.conn, self.logger = conn, logger
        self.repo = WorkbenchResourceMetricsRepository(conn, logger=logger)
        self.facts = facts if facts is not None else {}
        self.records, self.profiles, self.statuses = {}, {}, {}
        self.policies = {}
        self._computed = set()
        self._availability: Dict[str, Optional[Dict[str, Any]]] = {}
        self.linked_machines = defaultdict(set)
        self.active_machines = defaultdict(set)
        self.available_operators = defaultdict(set)
        self.available_suppliers = defaultdict(set)

    def load_facts(self, names):
        missing = sorted(set(names) - set(self.facts))
        if missing:
            self.facts.update(self.repo.facts(missing))

    def kind_records(self, kind):
        if kind not in self.records:
            self.load_facts([kind])
            key = RESOURCE_KEYS[kind]
            self.records[kind] = {row[key]: row for row in self.facts[kind]}
        return self.records[kind]

    def kind_statuses(self, kind):
        if kind not in self.statuses:
            if kind == "operator":
                self.load_facts(["operator_profiles"])
                self.profiles[kind] = {row["operator_id"]: row for row in self.facts["operator_profiles"]}
            self.statuses[kind] = {
                code: public_resource_status(
                    kind, row["status"], row if kind == "supplier" else self.profiles.get(kind, {}).get(code)
                )
                for code, row in self.kind_records(kind).items()
            }
        return self.statuses[kind]

    def _active_qualifications(self):
        active = {code for code, status in self.kind_statuses("operator").items() if status == "active"}
        profiles = [
            {
                "operator_id": code,
                "skills_declared": self.profiles["operator"][code]["skills_declared"]
                if code in self.profiles["operator"]
                else None,
            }
            for code in self.records["operator"]
        ]
        # The planning service interprets the already captured qualification facts once.
        all_skills = OperatorQualificationService.project_facts(profiles, self.facts["skills"])
        return {code: all_skills[code] for code in active}

    def _internal_capacity(self):
        if "internal" in self._computed:
            return
        self.load_facts(_INTERNAL)
        for kind in ("op_type", "machine", "operator"):
            self.kind_records(kind)
        capabilities = machine_type_index(self.records["machine"].values(), self.facts["machine_capabilities"])
        active = {}
        for code, row in self.records["machine"].items():
            for work_type in capabilities[code]:
                self.linked_machines[work_type].add(code)
                if row["status"] == "active":
                    self.active_machines[work_type].add(code)
            if row["status"] == "active":
                active[code] = capabilities[code]
        skills = self._active_qualifications()
        for link in self.facts["authorizations"]:
            oid, mid = link["operator_id"], link["machine_id"]
            if oid in skills and mid in active:
                operator_skills = skills[oid]
                matched = active[mid] if operator_skills is None else (active[mid] & operator_skills)
                for work_type in matched:
                    self.available_operators[work_type].add(oid)
        self._computed.add("internal")

    def _external_capacity(self):
        if "external" in self._computed:
            return
        self.load_facts(_EXTERNAL)
        self.kind_records("op_type")
        self.kind_records("supplier")
        self.kind_statuses("supplier")
        for row in self.facts["capabilities"]:
            if self.statuses["supplier"][row["supplier_id"]] == "active":
                self.available_suppliers[row["op_type_id"]].add(row["supplier_id"])
        self._computed.add("external")

    def op_type_policies(self):
        if "policies" not in self._computed:
            self.load_facts(["policies"])
            self.policies = {row["op_type_id"]: row for row in self.facts["policies"]}
            self._computed.add("policies")
        return self.policies

    def op_type_records(self):
        self.load_facts(["op_type", "policies"])
        self.op_type_policies()
        return self.kind_records("op_type")

    def availability(self, code):
        if code not in self._availability:
            if not supports_source(self.kind_records("op_type")[code]["category"], "internal"):
                self._availability[code] = None
            else:
                self._internal_capacity()
                self._availability[code] = {
                    "machines": len(self.active_machines[code]),
                    "operators": len(self.available_operators[code]),
                    "basis": AVAILABILITY_BASIS,
                }
        return self._availability[code]

    def status_metrics(self, counts: Dict[str, int], *, scope: str = "filtered") -> Dict[str, Any]:
        """SQL 按对外状态数出的 ``counts``（``status_counts``）配上统计口径。"""
        return {"scope": scope, "counts": counts, "basis": _counts_basis(counts)}

    def op_type_metrics(self, codes, *, scope="filtered"):
        """工种的能力计数要按资格规则在内存里算，不走 SQL 状态计数。"""
        counts = self._work_type_counts(set(codes))
        return {"scope": scope, "counts": counts, "basis": _counts_basis(counts)}

    def _work_type_counts(self, codes):
        self.op_type_records()
        internal = {code for code in codes if supports_source(self.records["op_type"][code]["category"], "internal")}
        external = {code for code in codes if supports_source(self.records["op_type"][code]["category"], "external")}
        counts = {"total": len(codes), "internal": len(internal), "external": len(external)}
        if internal:
            self._internal_capacity()
        counts.update(self._internal_counts(internal))
        if external:
            self._external_capacity()
        counts["available_suppliers"] = len(set().union(*(self.available_suppliers[code] for code in external)))
        counts.update(self._policy_counts(external))
        return counts

    def _internal_counts(self, codes):
        return {
            "linked_machines": len(set().union(*(self.linked_machines[code] for code in codes))),
            "available_operators": len(set().union(*(self.available_operators[code] for code in codes))),
            "without_machines": sum(not self.linked_machines[code] for code in codes),
        }

    def _policy_counts(self, external):
        modes = Counter(
            self.policies[code]["default_merge_mode"] if code in self.policies else "unset" for code in external
        )
        return {"merged": modes["merged"], "separate": modes["separate"], "merge_mode_unset": modes["unset"]}

    def summary_metrics(self, status_counts):
        """``status_counts``：各类资料整库按对外状态的 SQL 计数；工种按自制、外协各算一组能力计数。"""
        groups = {kind: self.status_metrics(counts, scope="all") for kind, counts in status_counts.items()}
        for category in ("internal", "external"):
            groups[category + "_op_type"] = self._op_type_summary(category)
        return {"scope": "all", "groups": groups}

    def _op_type_summary(self, category):
        codes = [
            code for code, row in self.kind_records("op_type").items() if supports_source(row["category"], category)
        ]
        return self.op_type_metrics(codes, scope="all")
