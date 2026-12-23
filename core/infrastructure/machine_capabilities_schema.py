"""设备能做的工种只存在这张表；一台设备一行一个工种，已登记设备可以一个工种都没有。"""


def objects():
    result = {
        "MachineOpTypes": """CREATE TABLE MachineOpTypes (
            machine_id TEXT NOT NULL REFERENCES Machines(machine_id) ON DELETE CASCADE,
            op_type_id TEXT NOT NULL REFERENCES OpTypes(op_type_id),
            PRIMARY KEY(machine_id, op_type_id))""",
        "idx_machine_op_types_type": "CREATE INDEX idx_machine_op_types_type ON MachineOpTypes(op_type_id)",
    }
    for event in ("INSERT", "UPDATE", "DELETE"):
        aliases = ("OLD", "NEW") if event == "UPDATE" else (("OLD",) if event == "DELETE" else ("NEW",))
        predicates = [
            f"(kind='{kind}' AND entity_key={alias}.{key})"
            for kind, key in (("machine", "machine_id"), ("op_type", "op_type_id"))
            for alias in aliases
        ]
        name = "wb_machine_types_" + event.lower()
        result[name] = f"""CREATE TRIGGER {name} AFTER {event} ON MachineOpTypes BEGIN
            UPDATE WorkbenchEntityRefs SET revision=revision+1 WHERE active=1 AND ({" OR ".join(predicates)});
        END"""
    return result
