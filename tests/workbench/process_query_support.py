"""Isolated templates with untouched batch facts for process read contracts."""

from datetime import datetime, timezone

from core.services.process.workflow_settlement import settle_part_workflows

# 种子工艺资料写完后按生产口径结算确认章所用的时刻。
SEEDED_AT = datetime(2026, 10, 18, tzinfo=timezone.utc)


def seed_process(conn):
    conn.executemany("INSERT INTO OpTypes(op_type_id,name,category) VALUES (?,?,?)", [
        ("PROC-IN", "车削", "internal"), ("PROC-Q", "检验", "internal"), ("PROC-EX", "热处理", "external")])
    conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us,status) VALUES ('PROC-S','热处理厂',280800000000,'active')")
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('PROC-S','PROC-EX')")
    conn.executemany(
        "INSERT INTO Parts(part_no,part_name,route_raw,route_parsed,remark) VALUES (?,?,?,?,?)",
        [
            ("PROC-001", "轴套", "10车削20热处理30检验", "yes", "旧备注必须保留"),
            ("PROC-002", "空路线", None, "no", None),
            ("PROC-003", "未归类", "10待归类", "yes", None),
            ("PROC-004", "只有历史工序", "10车削", "yes", None),
            ("PROC-%_", "字面查询", None, "no", None),
        ],
    )
    conn.execute("INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id,remark) VALUES ('PROC-G','PROC-001',20,20,'merged',583200000000,'PROC-S','保留合并规则')")
    conn.executemany("""INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,
        ext_group_id,setup_us,unit_us,status) VALUES (?,?,?,?,?,?,?,?,?,?,?)""", [
        ("PROC-001", 10, "PROC-IN", "车削", "internal", None, None, None, 1800000000, 450000000, "active"),
        ("PROC-001", 20, "PROC-EX", "热处理", "external", "PROC-S", 280800000000, "PROC-G", 0, 0, "active"),
        ("PROC-001", 30, "PROC-Q", "检验", "internal", None, None, None, 0, 0, "active"),
        ("PROC-003", 10, None, "待归类", None, None, None, None, None, None, "active"),
        ("PROC-004", 10, "PROC-IN", "车削", "internal", None, None, None, 6300000000, 1350000000, "deleted")])
    conn.execute("INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date) VALUES ('PROC-B','PROC-001','旧批次名称',17,'2026-10-01')")
    settle_part_workflows(conn, ["PROC-001", "PROC-002", "PROC-003", "PROC-004", "PROC-%_"], now=SEEDED_AT)
    conn.commit()


def ref_for(conn, kind="part", code="PROC-001"):
    return conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind=? AND entity_key=? AND active=1", (kind, code)).fetchone()[0]
