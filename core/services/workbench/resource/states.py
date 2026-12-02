"""Shared private resource facts and identity checks, without public token handling."""

from dataclasses import asdict, dataclass
from typing import Optional

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_identity import WorkbenchEntityIdentity
from data.repositories.workbench_resource_dependencies import counted_references

from .file_input import check_selected_record
from .file_projection import resource_export_state
from .metrics import RESOURCE_KEYS
from .table_states import resource_table_states


@dataclass
class ResourceChange:
    action: str
    business_code: str
    identity: Optional[WorkbenchEntityIdentity]
    fields: dict
    related: dict


class ResourceChangePreparation:
    """One operation's captured resource rows, identities and complete current states."""

    def __init__(self, facts, *, name_reader, names: dict):
        self.facts = facts
        self._states = {}
        self._names = names
        self._name_reader = name_reader
        self._references = {}

    def identity(self, kind, ref):
        identity = self.find_by_ref(kind, ref)
        if identity is None:
            raise WorkbenchCommandRejected("entity_not_found", "这条资源已经删除了，请刷新后重新选择。", 404)
        return identity

    def find_by_ref(self, kind, ref):
        return self.facts.find_by_ref(kind, ref)

    def identity_by_code(self, kind, code):
        return self.facts.identity(kind, code)

    def current(self, kind, identity):
        current = self.identity(kind, identity.ref)
        if current != identity:
            raise WorkbenchCommandRejected("stale_write", "资源或相关资料已经变了，请刷新后重新核对。")
        return current

    def find_identity(self, kind, code):
        return self.identity_by_code(kind, code) if (kind, code) in self.facts.identities else None

    def raw(self, kind, code):
        return self.facts.raw_lookup(kind, RESOURCE_KEYS[kind]).get(code)

    def states(self, kind, codes):
        current = self._states.setdefault(kind, {})
        pending = sorted(set(codes) - set(current))
        if pending:
            # 这次命令已读出引用证据就按它数，与证据同一份；否则查一次引用计数。
            references = self._references.get(kind)
            counts = None if references is None else {code: counted_references(kind, references[code]) for code in pending}
            if kind == "op_type":
                dependencies = self.facts.repo.assigned_counts(kind, pending) if counts is None else counts
                profiles = self.facts.raw_lookup("policies", "op_type_id")
                current.update({code: {"identity": asdict(self.identity_by_code(kind, code)),
                    "record": self.facts.raw_record(kind, code), "profile": profiles.get(code),
                    "dependencies": dependencies[code]} for code in pending})
            else:
                current.update(resource_table_states(self.facts, kind, pending, dependencies=counts))
        return {code: current[code] for code in codes}

    def capture_references(self, repo, kind, codes):
        self._references[kind] = repo.references_many(kind, codes)
        return self._references[kind]

    def state(self, kind, code):
        return self.states(kind, [code])[code]

    def selected_record(self, kind, identity, *, category=None) -> None:
        raw = self.facts.raw_record(kind, identity.entity_key)
        check_selected_record(kind, raw, category=category)

    def name_owner(self, kind, name):
        owners = self._names.setdefault(kind, {})
        if name not in owners:
            owners.update(self._name_reader(kind, [name]))
        return owners[name]

    def authorizations(self, kind, code):
        key = "machine_id" if kind == "machine" else "operator_id"
        return self.facts.grouped("authorizations", key)[code]

    def export_state(self, kind, code):
        return resource_export_state(self.facts, kind, code)
