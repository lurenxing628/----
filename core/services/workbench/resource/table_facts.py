"""Batch-loaded business cells, retaining whole relation combinations."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set

from core.models.enums import MERGE_MODE_LABELS
from core.models.workbench_identity import WorkbenchEntityIdentity
from core.services.workbench.facts.table_columns import index_columns
from core.services.workbench.facts.table_index import ResourceTableIndex
from data.repositories.workbench_resource_table_repo import WorkbenchResourceTableRepository

from .metrics import READ_FACTS, RESOURCE_KEYS, WorkbenchResourceMetricsService


def related_fact(kind: str, identity: WorkbenchEntityIdentity, record: Mapping[str, Any]) -> Dict[str, Any]:
    """引用方签进写状态与预检文档的一条关联资料：不含修订号的永久身份、显示名，以及选它时要核的那一列
    （工种看自制/外协归属，其余看是否停用）。备注、时间戳等只属于它自己的列不进来，改它们不使引用方的票过期；
    同号删除重建换了永久编号，改名改了显示名，都照样过期。"""
    checked = "category" if kind == "op_type" else "status"
    return {
        "identity": {"ref": identity.ref, "kind": identity.kind, "entity_key": identity.entity_key,
                     "active": identity.active},
        "record": {"name": record["name"], checked: record[checked]},
    }


def _change_relations(repo, roots, machine_authorizations):
    authorizations = repo.relation_rows("authorizations", (("operator_id", roots["operator"]),
        ("machine_id", roots["machine"] if machine_authorizations else ())))
    scopes = {
        "groups": (("machine_id", roots["machine"]),),
        "operator_profiles": (("operator_id", roots["operator"]),),
        "supplier_profiles": (("supplier_id", roots["supplier"]),),
        "policies": (("op_type_id", roots["op_type"]),),
        "skills": (("operator_id", roots["operator"]),),
        "machine_capabilities": (("machine_id", roots["machine"]),),
        "capabilities": (("supplier_id", roots["supplier"]),),
    }
    return {"authorizations": authorizations,
            **{name: repo.relation_rows(name, selections) for name, selections in scopes.items()}}


def _related_change_codes(data, roots):
    codes = {"op_type": set(), "machine_group": set(), "shift_profile": set()}
    for name in ("skills", "machine_capabilities", "capabilities"):
        codes["op_type"].update(row["op_type_id"] for row in data[name])
    codes["machine_group"].update(row["group_id"] for row in data["groups"] if row["machine_id"] in roots["machine"])
    codes["shift_profile"].update(row["shift_profile_id"] for row in data["operator_profiles"]
                                  if row["operator_id"] in roots["operator"] and row["shift_profile_id"] is not None)
    return codes


_EXPORT_RELATIONS = {
    "op_type": (("policies", "op_type_id"),),
    "machine": (
        ("groups", "machine_id"),
        ("machine_capabilities", "machine_id"),
        ("authorizations", "machine_id"),
    ),
    "operator": (
        ("operator_profiles", "operator_id"),
        ("skills", "operator_id"),
        ("authorizations", "operator_id"),
    ),
    "supplier": (
        ("supplier_profiles", "supplier_id"),
        ("capabilities", "supplier_id"),
    ),
}


def capture_export_facts(conn, logger, kind, codes) -> ResourceTableFacts:
    """Capture only the exported resource rows and direct relation rows consumed by file export."""
    repo = WorkbenchResourceTableRepository(conn, logger)
    data: Dict[str, List[Dict[str, Any]]] = {kind: repo.raw_rows(kind, codes) if codes else []}
    for name, column in _EXPORT_RELATIONS.get(kind, ()):
        data[name] = repo.relation_rows(name, ((column, codes),)) if codes else []
    metrics = WorkbenchResourceMetricsService(conn, logger, facts=data)
    return ResourceTableFacts(metrics, ())


def capture_scoped_export_facts(
    conn,
    logger,
    kind,
    codes,
    existing_facts: Optional[ResourceTableFacts] = None,
) -> ResourceTableFacts:
    """Reuse already loaded tables and cached groupings in ``existing_facts`` and load missing authorizations for ``codes``."""
    if existing_facts is None:
        return capture_export_facts(conn, logger, kind, codes)
    if kind in ("machine", "operator"):
        existing_facts.ensure_authorizations(
            "machine_id" if kind == "machine" else "operator_id",
            codes,
        )
    return existing_facts


_INDEX_RELATIONS = {
    "machine": (("groups", "machine_id"), ("machine_capabilities", "machine_id")),
    "operator": (("operator_profiles", "operator_id"), ("skills", "operator_id")),
    "supplier": (("supplier_profiles", "supplier_id"), ("capabilities", "supplier_id")),
}
_PROFILE_KINDS = {
    ("operator_profiles", "operator_id"): "operator",
    ("supplier_profiles", "supplier_id"): "supplier",
}


def capture_index_facts(
    conn,
    logger,
    kind: str,
    records: List[Dict[str, Any]],
    identity_rows: Sequence[Dict[str, Any]],
) -> ResourceTableFacts:
    """Build a narrow closure of ``identity_rows`` for non-``op_type`` table indexing and page/export reuse."""
    repo = WorkbenchResourceTableRepository(conn, logger)
    known = [
        WorkbenchEntityIdentity(row["ref"], kind, row["business_code"], row["revision"], True)
        for row in identity_rows
    ]
    codes = [row["business_code"] for row in identity_rows]
    data: Dict[str, List[Dict[str, Any]]] = {kind: records}
    for name, column in _INDEX_RELATIONS[kind]:
        data[name] = repo.relation_rows(name, ((column, codes),)) if codes else []
    if kind == "machine":
        op_type_ids = {row["op_type_id"] for row in data["machine_capabilities"]}
        group_ids = {row["group_id"] for row in data["groups"]}
        data["op_type"] = repo.raw_rows("op_type", op_type_ids) if op_type_ids else []
        data["machine_group"] = repo.raw_rows("machine_group", group_ids) if group_ids else []
    elif kind == "operator":
        op_type_ids = {row["op_type_id"] for row in data["skills"]}
        shift_ids = {
            row["shift_profile_id"]
            for row in data["operator_profiles"]
            if row["shift_profile_id"] is not None
        }
        data["op_type"] = repo.raw_rows("op_type", op_type_ids) if op_type_ids else []
        data["shift_profile"] = repo.raw_rows("shift_profile", shift_ids) if shift_ids else []
    elif kind == "supplier":
        op_type_ids = {row["op_type_id"] for row in data["capabilities"]}
        data["op_type"] = repo.raw_rows("op_type", op_type_ids) if op_type_ids else []
    metrics = WorkbenchResourceMetricsService(conn, logger, facts=data)
    return ResourceTableFacts(metrics, known)


def capture_page_facts(
    conn,
    logger,
    kind: str,
    rows: Sequence[Dict[str, Any]],
    existing_facts: Optional[ResourceTableFacts] = None,
) -> ResourceTableFacts:
    """Build page projection facts using strong-joined ``(ref, revision)`` from ``rows`` and reuse ``existing_facts``."""
    codes = [row["business_code"] for row in rows]
    if existing_facts is None:
        known = [
            WorkbenchEntityIdentity(row["ref"], kind, row["business_code"], row["revision"], True)
            for row in rows
        ]
        return capture_change_facts(conn, logger, refs=(), codes={kind: codes}, known_identities=known)
    related_codes: Dict[str, Set[str]] = {}
    if kind == "machine":
        related_codes["op_type"] = {
            item for code in codes for item in existing_facts.machine_types(code)
        }
        groups_map = existing_facts.raw_lookup("groups", "machine_id")
        related_codes["machine_group"] = {
            groups_map[code]["group_id"] for code in codes if code in groups_map
        }
    elif kind == "operator":
        existing_facts.ensure_authorizations("operator_id", codes)
        skills_by_op = existing_facts.grouped("skills", "operator_id")
        auths_by_op = existing_facts.grouped("authorizations", "operator_id")
        profiles_map = existing_facts.raw_lookup("operator_profiles", "operator_id")
        related_codes["op_type"] = {
            row["op_type_id"] for code in codes for row in skills_by_op[code]
        }
        machine_ids = {
            row["machine_id"] for code in codes for row in auths_by_op[code]
        }
        existing_facts.ensure_raw_rows("machine", machine_ids)
        related_codes["machine"] = machine_ids
        related_codes["shift_profile"] = {
            profiles_map[code]["shift_profile_id"]
            for code in codes
            if code in profiles_map and profiles_map[code]["shift_profile_id"] is not None
        }
    elif kind == "supplier":
        related_codes["op_type"] = {
            item for code in codes for item in existing_facts.supplier_types(code)
        }
    for rel_kind, values in related_codes.items():
        missing_codes = [code for code in sorted(values) if (rel_kind, code) not in existing_facts.identities]
        if missing_codes:
            existing_facts.add_identities(
                WorkbenchEntityIdentity.from_row(row)
                for row in existing_facts.repo.identities_by_codes(rel_kind, missing_codes)
            )
    return existing_facts


def capture_change_facts(
    conn,
    logger,
    *,
    refs,
    codes,
    selected_refs=(),
    selected_codes=None,
    machine_authorizations=False,
    known_identities: Sequence[WorkbenchEntityIdentity] = (),
    known_records: Optional[Mapping[str, Sequence[Dict[str, Any]]]] = None,
):
    """Feed the same state projections with only this command's or page's resource closure."""
    repo = WorkbenchResourceTableRepository(conn, logger)
    roots = {kind: set((codes or {}).get(kind, ())) for kind in RESOURCE_KEYS}
    current = list(known_identities)
    if refs:
        current.extend(WorkbenchEntityIdentity.from_row(row) for row in repo.identities_by_refs(refs))
    identities = {(item.kind, item.entity_key): item for item in current}
    for item in current:
        if item.kind in roots:
            roots[item.kind].add(item.entity_key)
    wanted = {kind: values | set((selected_codes or {}).get(kind, ())) for kind, values in roots.items()}
    for row in repo.identities_by_refs(selected_refs):
        item = WorkbenchEntityIdentity.from_row(row)
        if item.kind in wanted:
            wanted[item.kind].add(item.entity_key)
            identities[(item.kind, item.entity_key)] = item
    seeded_records = known_records or {}
    data = {
        kind: (
            list(seeded_records[kind])
            if kind in seeded_records
            else (repo.raw_rows(kind, values) if values else [])
        )
        for kind, values in wanted.items()
    }
    data.update(_change_relations(repo, roots, machine_authorizations))
    # 授权两端互为关联资料：人员的已授权设备、设备（读了它的授权时）的已授权人员都一并读进来。
    authorized = {"machine": {row["machine_id"] for row in data["authorizations"] if row["operator_id"] in roots["operator"]},
                  "operator": {row["operator_id"] for row in data["authorizations"] if row["machine_id"] in roots["machine"]}}
    for kind, values in authorized.items():
        additional = values - wanted[kind]
        if additional:
            data[kind].extend(repo.raw_rows(kind, additional))
            wanted[kind].update(additional)
    related = _related_change_codes(data, roots)
    for kind, values in related.items():
        missing = values - wanted[kind]
        if missing:
            data[kind].extend(repo.raw_rows(kind, missing))
            wanted[kind].update(missing)
    shifts = sorted(roots["shift_profile"] | related["shift_profile"])
    patterns = repo.page_relations("shift_profile", shifts)["pattern"] if shifts else {}
    data["shift_pattern"] = [row for code in shifts for row in patterns[code]]
    for kind, values in wanted.items():
        missing = [code for code in values if (kind, code) not in identities]
        if missing:
            identities.update(
                ((item.kind, item.entity_key), item)
                for row in repo.identities_by_codes(kind, missing)
                for item in (WorkbenchEntityIdentity.from_row(row),)
            )
    metrics = WorkbenchResourceMetricsService(conn, logger, facts={name: data[name] for name in READ_FACTS["op_type"]})
    return ResourceTableFacts(metrics, identities.values())


class ResourceTableFacts:
    def __init__(self, metrics, identities: Iterable[WorkbenchEntityIdentity]) -> None:
        self.metrics = metrics
        self.identities = {(item.kind, item.entity_key): item for item in identities}
        self.identities_by_ref = {item.ref: item for item in self.identities.values()}
        self._groups = {}
        self._raw_maps = {}
        self._auth_owners: Dict[str, Set[str]] = {}
        self.repo = WorkbenchResourceTableRepository(metrics.conn, metrics.logger)

    def add_identities(self, items: Iterable[WorkbenchEntityIdentity]) -> None:
        for item in items:
            self.identities[(item.kind, item.entity_key)] = item
            self.identities_by_ref[item.ref] = item

    def ensure_authorizations(self, owner_column: str, codes: Sequence[str]) -> None:
        loaded_owners = self._auth_owners.setdefault(owner_column, set())
        missing = [code for code in dict.fromkeys(codes) if code not in loaded_owners]
        if "authorizations" not in self.metrics.facts:
            self.metrics.facts["authorizations"] = (
                self.repo.relation_rows("authorizations", ((owner_column, missing),)) if missing else []
            )
        elif missing:
            existing = {
                (row["operator_id"], row["machine_id"]): row
                for row in self.metrics.facts["authorizations"]
            }
            for row in self.repo.relation_rows("authorizations", ((owner_column, missing),)):
                existing[(row["operator_id"], row["machine_id"])] = row
            self.metrics.facts["authorizations"] = [existing[key] for key in sorted(existing)]
            self._groups.pop(("authorizations", "operator_id"), None)
            self._groups.pop(("authorizations", "machine_id"), None)
        loaded_owners.update(missing)

    def ensure_raw_rows(self, kind: str, codes: Iterable[str]) -> None:
        key = RESOURCE_KEYS[kind]
        if kind not in self.metrics.facts:
            wanted = list(dict.fromkeys(codes))
            self.metrics.facts[kind] = self.repo.raw_rows(kind, wanted) if wanted else []
            return
        existing = self.metrics.kind_records(kind)
        missing = [code for code in dict.fromkeys(codes) if code not in existing]
        if missing:
            fetched = self.repo.raw_rows(kind, missing)
            self.metrics.facts[kind].extend(fetched)
            for row in fetched:
                existing[row[key]] = row

    def find_by_ref(self, kind, ref):
        item = self.identities_by_ref.get(ref)
        if item is None or item.kind != kind:
            return None
        return item

    def identity(self, kind, code):
        """分页、写命令与关联闭包都已把用到的编号连同身份一起读进来，直接按编号取。"""
        return self.identities[(kind, code)]

    def raw_lookup(self, name, key):
        """Index captured rows for single-state consumption without a full metric gate."""
        if name == "policies" and key == "op_type_id":
            return self.metrics.op_type_policies()
        if name in RESOURCE_KEYS and key == RESOURCE_KEYS[name]:
            return self.metrics.kind_records(name)
        profile_kind = _PROFILE_KINDS.get((name, key))
        if profile_kind is not None:
            if profile_kind not in self.metrics.profiles:
                self.metrics.load_facts([name])
                self.metrics.profiles[profile_kind] = {
                    row[key]: row for row in self.metrics.facts[name]
                }
            return self.metrics.profiles[profile_kind]
        lookup_key = (name, key)
        if lookup_key not in self._raw_maps:
            self.metrics.load_facts([name])
            self._raw_maps[lookup_key] = {row[key]: row for row in self.metrics.facts[name]}
        return self._raw_maps[lookup_key]

    def raw_record(self, kind, code):
        return self.raw_lookup(kind, RESOURCE_KEYS[kind])[code]

    def raw_related(self, kind, code):
        """这次读到的一条关联资料，按 ``related_fact`` 交给引用方。"""
        return related_fact(kind, self.identity(kind, code), self.raw_record(kind, code))

    def grouped(self, name, key):
        lookup_key = (name, key)
        if lookup_key not in self._groups:
            self.metrics.load_facts([name])
            grouped = defaultdict(list)
            for row in self.metrics.facts[name]:
                grouped[row[key]].append(row)
            self._groups[lookup_key] = grouped
        return self._groups[lookup_key]

    def shift_patterns(self, codes):
        if "shift_pattern" not in self.metrics.facts:
            return self.repo.page_relations("shift_profile", codes)["pattern"] if codes else {}
        grouped = self.grouped("shift_pattern", "profile_id")
        return {code: grouped[code] for code in codes}

    def supplier_types(self, code):
        return sorted({row["op_type_id"] for row in self.grouped("capabilities", "supplier_id")[code]})

    def machine_types(self, code):
        return sorted(row["op_type_id"] for row in self.grouped("machine_capabilities", "machine_id")[code])

    def index(self, query, identity_rows):
        rows, cells = {}, {}
        columns = index_columns(query.kind, query.category)
        records = self.metrics.kind_records(query.kind)
        statuses = None if query.kind == "op_type" else self.metrics.kind_statuses(query.kind)
        for item in identity_rows:
            code = item["business_code"]
            rows[code] = {"ref": item["ref"], "revision": item["revision"], "business_code": code}
            row = ResourceTableRow(self, code, records[code], None if statuses is None else statuses[code])
            cells[code] = {column.name: column.cell(row) for column in columns}
        return ResourceTableIndex(rows, cells)


def _machine_op_types(facts, code):
    return "op_type", facts.machine_types(code)


def _machine_group(facts, code):
    member = facts.raw_lookup("groups", "machine_id").get(code)
    return "machine_group", [member["group_id"]] if member else []


def _operator_skills(facts, code):
    return "op_type", [row["op_type_id"] for row in facts.grouped("skills", "operator_id")[code]]


def _operator_shift(facts, code):
    profile = facts.raw_lookup("operator_profiles", "operator_id").get(code)
    shift = profile["shift_profile_id"] if profile else None
    return "shift_profile", [shift] if shift is not None else []


def _supplier_op_types(facts, code):
    return "op_type", facts.supplier_types(code)


#: 表格关系列（整组关系作一个格子）指向哪类资料、哪几条。
_RELATION_CODES = {"op_type_ref": _machine_op_types, "group_ref": _machine_group, "skill_refs": _operator_skills,
                   "shift_profile_ref": _operator_shift, "op_type_refs": _supplier_op_types}


@dataclass(frozen=True)
class ResourceTableRow:
    """表格列定义读的一行资源：存储行、对外状态，以及按需从同一份已读事实里取的关系、能力和合并方式。"""

    facts: ResourceTableFacts
    code: str
    raw: Dict[str, Any]
    status: Optional[str]

    def relation_names(self, column) -> List[str]:
        kind, codes = _RELATION_CODES[column](self.facts, self.code)
        records = self.facts.metrics.kind_records(kind)
        return [records[key]["name"] for key in codes]

    def availability(self, metric):
        return self.facts.metrics.availability(self.code)[metric]

    def merge_mode_label(self):
        policy = self.facts.raw_lookup("policies", "op_type_id").get(self.code)
        return MERGE_MODE_LABELS[policy["default_merge_mode"]] if policy else None
