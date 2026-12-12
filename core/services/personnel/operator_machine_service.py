from __future__ import annotations

from data.repositories.operator_machine_repo import OperatorMachineRepository


class OperatorMachineService:
    """人员-设备关联；所有入口先由 ``prepare_operator_machine_changes`` 算出差异，再在这里只写实际变化。"""

    def __init__(self, conn, logger=None):
        self.conn = conn
        self.repo = OperatorMachineRepository(conn, logger=logger)

    def apply_changes(self, changes) -> None:
        if not self.conn.in_transaction:
            raise RuntimeError("人员设备变更必须在写事务中应用。")
        for operator_id, machine_id in changes.removed:
            self.repo.remove(operator_id, machine_id)
        for link in changes.updated:
            self.repo.update_fields(link.operator_id, link.machine_id,
                                    skill_level=link.skill_level, is_primary=link.is_primary)
        for link in changes.added:
            self.repo.add(link.operator_id, link.machine_id,
                          skill_level=link.skill_level, is_primary=link.is_primary)
