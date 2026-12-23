"""可操作设备关系的文件预检与确认。文件只改列出的关系，没有列出的关系一律不动。

每一行是一条显式请求：“操作”留空就新增或更新，技能等级和主操设备填了用文件值，留空保持原值，
新增按普通、非主操；“操作”填“删除”就删除这条关系。一个人可以有多台主操设备，改一行不牵动同一个人的其他设备。
修改前后与最终写入取人员、设备、文件三个写入方共用的差异原语。
"""

from typing import Any, Dict, List, Optional, Tuple

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_action_values import AtomicActionPreview
from core.models.workbench_command import WorkbenchCommandOutcome
from core.models.workbench_relation_file import (
    DELETE_ACTION,
    EXPORT_LABELS,
    LABELS,
    READONLY,
    REQUIRED,
    row_identity,
)
from core.models.workbench_resource_action import (
    action_row,
    reject_action_row,
    resource_refs,
)
from core.models.workbench_resource_file_source import PreparedImportSource
from core.models.workbench_resource_input import has_surrounding_py_space
from core.models.workbench_resource_query import ResourcePageRequest
from core.models.workbench_terms import MAINTENANCE_ENTRY_PATHS
from core.services.personnel.operator_machine_changes import LINK_FIELDS, prepare_operator_machine_changes
from core.services.personnel.operator_machine_service import OperatorMachineService
from data.repositories.operator_machine_repo import OperatorMachineRepository
from data.repositories.workbench_resource_file_repo import WorkbenchResourceFileRepository

from ..queries import WorkbenchResourceQueryService
from ..scope import ResourceFactScope
from .file_codec import read_relation_file

#: 导入只认导出写出的中文，反查同一张表。
_IMPORT_CODES = {key: {label: code for code, label in labels.items()} for key, labels in EXPORT_LABELS.items()}
_ENTITY_OF = {"operator_code": "operator", "machine_code": "machine"}
_ATTRIBUTES = (("skill_level", "技能等级"), ("is_primary", "主操设备"))


def _blocked(row) -> bool:
    """这一行是不是已经出错、不该再进入差异规划（出错的行照样按认出的编号显示现况）。

    预检行的初始状态就是 rejected（默认不放行），所以判据只能是错误列表，不能看 result。
    """
    return bool(row["errors"])


def _shown_link(operator, machine, link) -> Dict[str, str]:
    """预检行里一条关系的样子：两个编号加这条关系自己的属性。"""
    return {"operator_code": operator, "machine_code": machine, **link}


class WorkbenchRelationFileService:
    def __init__(self, conn, kind, logger=None, *, reader=None):
        self.conn, self.kind = conn, kind
        self.repo = WorkbenchResourceFileRepository(conn, logger)
        self.links = OperatorMachineRepository(conn, logger)
        self.domain = OperatorMachineService(conn, logger)
        self.tx = TransactionManager(conn)
        self.reader = reader if reader is not None else WorkbenchResourceQueryService(conn, "operator", logger)

    # ---------- 导入 ----------

    def _prepare_source(self, content, *, file_format, mode):
        request = {"format": file_format, "mode": mode, "scope": {}}
        source, notices = read_relation_file(self.kind, content, file_format)
        return PreparedImportSource.build(request, source, notices)

    def preview_import(self, content, *, file_format, mode):
        return self.preview_source(self._prepare_source(content, file_format=file_format, mode=mode))

    def preview_source(self, prepared):
        """按保留源重跑导入预检：文件不再读一遍，库里的现状在这次读事务里重新核对（剔错重检走这里）。"""
        with self.tx.transaction():
            return self._prepare_import(prepared)[0]

    def _prepare_import(self, prepared):
        request = prepared.request()
        source, notices = prepared.parsed()
        # 人员和设备两端都只是这次选中的资料：按编号捕获身份与关联资料，不当写入主体去读档案、技能和班次。
        # 两端编号在读文件时已转成文字；留空、\N 或这一格已报错的不参与查库。
        codes = {
            entity: {item["values"][field] for item in source if item["values"].get(field) is not None}
            for field, entity in _ENTITY_OF.items()
        }
        preparation = self.reader.preparation(selected_codes=codes)
        rows = [self._parse_row(item) for item in source]
        self._reject_duplicate_pairs(rows)
        found = [self._resolve_entities(row, preparation) for row in rows]
        # 同一事务里一次取回系统里认出的人员的全部现有授权：关联数（按人统计，不只看文件里这几行）、修改前与最终写入共用。
        operators = sorted({operator for operator, _machine in found if operator is not None})
        links = self.links.list_simple_rows_for_operators(operators)
        counts = dict.fromkeys(operators, 0)
        current = {}
        for link in links:
            counts[link["operator_id"]] += 1
            current[(link["operator_id"], link["machine_id"])] = {key: link[key] for key in LINK_FIELDS}
        # 只有合格的行进入差异规划；被拒的行按认出的工号给授权数、按认出的编号对给原关系，供对照修正。
        accepted = [row for row in rows if not _blocked(row)]
        keys = {row["row"]: (row["values"]["operator_code"], row["values"]["machine_code"]) for row in accepted}
        changes = prepare_operator_machine_changes(links, {keys[row["row"]]: row["input"] for row in accepted})
        for row, (operator, machine) in zip(rows, found):
            row["reference_count"] = None if operator is None else counts[operator]
            if row["row"] in keys:
                self._apply_diff(row, changes.diffs[keys[row["row"]]])
            elif (operator, machine) in current:  # 两端都认出、这条关系也在：被拒的行照样给原关系
                row["before"] = _shown_link(operator, machine, current[(operator, machine)])
        return AtomicActionPreview.build(self.kind + ".import", request, rows, notices, source=prepared), changes

    def _parse_row(self, source) -> Dict[str, Any]:
        row = action_row(source["row"])
        row["errors"] = list(source["errors"])
        values = source["values"]
        errored_fields = {item["field"] for item in row["errors"]}
        row["reference_fields"] = [key for key in READONLY[self.kind] if key in values]
        parsed: Dict[str, Any] = {}
        for key in REQUIRED[self.kind]:
            raw = values.get(key)
            if raw is not None:
                parsed[key] = raw
            elif key not in errored_fields:
                reject_action_row(row, "“" + LABELS[key] + "”不能留空，这一行没有导入。", field=key)
        row["business_code"] = row_identity(parsed)
        row["values"] = parsed
        # “操作”格没认出来（填了“删除”以外的字，或读文件时这一格已出错）：不知道这一行要新增、更新还是删除，动作留空。
        if "action" in values and values["action"] != DELETE_ACTION:
            reject_action_row(row, "“操作”只能留空或填“删除”。", field="action")
            return row
        if any(error["field"] == "action" for error in row["errors"]):
            return row
        # 这一行的请求放在 input 里（不对外）：删除是 None，只认工号和设备编号；新增或更新是填了的属性。
        if "action" in values:
            row.update(action="delete", input=None)
            return row
        row.update(action="upsert", input={})
        # 文件里只有填了 \N 才会带上值为 None 的列；这两列在库里不能为空，留空才表示保持原样。
        for key, label in _ATTRIBUTES:
            if key not in values:
                continue
            if values[key] is None:
                reject_action_row(row, label + "不能为空，不能用 \\N 清除；留空表示保持原样。", field=key)
            elif values[key] not in _IMPORT_CODES[key]:
                reject_action_row(
                    row, "“" + label + "”只能填：" + " / ".join(EXPORT_LABELS[key].values()) + "。", field=key
                )
            else:
                row["input"][key] = _IMPORT_CODES[key][values[key]]
        return row

    def _reject_duplicate_pairs(self, rows) -> None:
        seen: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for row in rows:
            values = row["values"]
            if "operator_code" in values and "machine_code" in values:
                pair = (values["operator_code"], values["machine_code"])
                seen.setdefault(pair, []).append(row)
        for repeated in seen.values():
            if len(repeated) > 1:
                numbers = ", ".join(str(item["row"]) for item in repeated)
                for item in repeated:
                    reject_action_row(
                        item,
                        "文件里有重复的工号和设备编号组合，这些行都没有导入：第 "
                        + numbers
                        + " 行。请去掉重复项后重新上传。",
                        field="machine_code",
                        code="duplicate_entry",
                    )

    def _resolve_entities(self, row, preparation) -> Tuple[Optional[str], Optional[str]]:
        """按这一行认出的编号在系统里找两端的人员与设备，返回找到的（工号, 设备编号），没认出或找不到的一端为 None；
        被拒的行也照找，供它显示现况。行还合格时两端都得找到，缺哪一端就在那一格拒绝；
        两端都在，以关联资料（``related_fact``）签进这一行的预检。"""
        found: Dict[str, Optional[str]] = dict.fromkeys(_ENTITY_OF.values())
        for key, entity in _ENTITY_OF.items():
            if key not in row["values"]:
                continue
            code = row["values"][key]
            if preparation.raw(entity, code) is not None:
                found[entity] = code
            elif not _blocked(row):
                message = (
                    "编号不能有首尾空格，请修正后重新导入。"
                    if has_surrounding_py_space(code)
                    else "系统里找不到这个编号，这一行没有导入。请先在「"
                    + MAINTENANCE_ENTRY_PATHS[entity]
                    + "」维护好再导入。"
                )
                reject_action_row(row, message, field=key)
        if not _blocked(row):
            expected = {entity: preparation.facts.raw_related(entity, code) for entity, code in found.items()}
            row["expected"] = expected
            row["values"]["operator_label"] = expected["operator"]["record"]["name"]
            row["values"]["machine_label"] = expected["machine"]["record"]["name"]
        return found["operator"], found["machine"]

    @staticmethod
    def _apply_diff(row, diff) -> None:
        """这一行的修改前后、结果与改动明细取共同差异；行里另带两个编号，供逐行预检对照。"""
        if row["action"] == "delete" and diff.before is None:
            reject_action_row(row, "系统里没有这条关系，不能删除。请核对工号和设备编号。", field="action")
            return
        operator, machine = diff.key
        row.update(
            before=None if diff.before is None else _shown_link(operator, machine, diff.before),
            after=None if diff.after is None else _shown_link(operator, machine, diff.after),
            result=diff.result,
            changes=diff.changes,
        )

    def confirm_import(self, preview):
        if not self.conn.in_transaction:
            raise RuntimeError("关系导入确认必须在外层工作台写事务中执行。")
        current, changes = self._prepare_import(preview.source)
        body = preview.check_current(current)
        rows = body["rows"]
        self.domain.apply_changes(changes)
        results = [
            {
                "row": row["row"],
                "business_code": row["business_code"],
                "result": "unchanged" if row["result"] == "unchanged" else "committed",
            }
            for row in rows
        ]
        changed = any(item["result"] == "committed" for item in results)
        return WorkbenchCommandOutcome(
            "committed" if changed else "unchanged", {"rows": results, "summary": body["summary"]}
        )

    # ---------- 导出 ----------

    def preview_export(self, scope: ResourceFactScope, selection, *, request, selected_refs=None):
        """Export arguments holding the validated operator request (and any explicit refs), with their row count."""
        if not self.conn.in_transaction:
            raise RuntimeError("关系导出预览必须在已验证的查询快照事务中执行。")
        if selection == "selected":
            refs = resource_refs(selected_refs, allow_empty=True)
            codes = [identity.entity_key for identity in self.reader.resolve_refs(refs)]
            return {"request": request, "selected_refs": refs}, scope.repo.operator_authorization_count(codes=codes)
        if selection == "all":
            effective = ResourcePageRequest(kind="operator")
            return {"request": effective}, scope.repo.operator_authorization_count()
        if not request.column_filters:
            return {"request": request}, scope.repo.operator_authorization_count(request)
        codes = scope.filter_keys(request)
        return {"request": request}, scope.repo.operator_authorization_count(codes=codes)

    @staticmethod
    def _reusable_facts(scope: ResourceFactScope, *, request, selected_refs):
        if selected_refs is not None:
            return None
        return scope.table_facts_for(request)

    def _links_for(self, codes, *, facts=None) -> List[Dict[str, Any]]:
        if not codes:
            return []
        if facts is not None:
            facts.ensure_authorizations("operator_id", codes)
            grouped = facts.grouped("authorizations", "operator_id")
            return [link for code in sorted(set(codes)) for link in grouped[code]]
        return self.links.list_simple_rows_for_operators(codes)

    def _rows_for(self, scope: ResourceFactScope, codes, *, request, selected_refs) -> List[Dict[str, Any]]:
        facts = self._reusable_facts(scope, request=request, selected_refs=selected_refs)
        links = self._links_for(codes, facts=facts)
        if not links:
            return []
        rows = []
        for link in links:
            # 导出写中文：文件里的下拉和填写说明都是中文，格子里却留英文代号的话，
            # 用户点一下下拉就改了值，想照原样填回 normal 又会被数据校验拒掉。
            # 库里两列只存规范代号（值域约束），直接下标。
            # “操作”留空：原样导回就是按原值更新，什么也不变。
            rows.append(
                {
                    "operator_code": link["operator_id"],
                    "machine_code": link["machine_id"],
                    "skill_level": EXPORT_LABELS["skill_level"][link["skill_level"]],
                    "is_primary": EXPORT_LABELS["is_primary"][link["is_primary"]],
                    "action": "",
                }
            )
        if facts is not None:
            operators = facts.metrics.kind_records("operator")
            facts.ensure_raw_rows("machine", [row["machine_code"] for row in rows])
            machines = facts.metrics.kind_records("machine")
        else:
            operators = self.repo.raw_many("operator", [row["operator_code"] for row in rows])
            machines = self.repo.raw_many("machine", [row["machine_code"] for row in rows])
        for row in rows:
            row["operator_label"] = operators[row["operator_code"]]["name"]
            row["machine_label"] = machines[row["machine_code"]]["name"]
        return rows

    def export_rows(self, scope: ResourceFactScope, *, request, selected_refs=None):
        """在已验证的读快照里读完整份导出行；编码文件交给 write_relation_file，在读事务结束后做。"""
        if not self.conn.in_transaction:
            raise RuntimeError("关系导出必须在已验证的查询快照事务中执行。")
        if selected_refs is None:
            codes = scope.filter_keys(request)
        else:
            codes = [identity.entity_key for identity in self.reader.resolve_refs(selected_refs)]
        return self._rows_for(scope, codes, request=request, selected_refs=selected_refs)
