"""Exact instance reads; raw SQL expressions bypass host DATE converters.

Judgement (missing identities, drift, membership rules, row caps) belongs to
core.services.workbench.outsourcing.source; this module only returns what is stored.
"""

import json

from core.models.workbench_outsourcing import MEMBER_KEYS, OPERATION_REVISION_KEYS

# Fixed legacy source table, key column and the stored columns the source rules read, per identity
# kind; never derived from caller input. Operation rows carry exactly the receipt evidence columns.
SOURCE_TABLES = {
    "batch": ("Batches", "batch_id", ("batch_id", "part_no", "part_name")),
    "supplier": ("Suppliers", "supplier_id", ("supplier_id", "name")),
    "part": ("Parts", "part_no", ("part_no", "part_name")),
    "operation": ("BatchOperations", "id", MEMBER_KEYS + OPERATION_REVISION_KEYS),
}

_EXTERNAL_OP_ORDER = "o.batch_id COLLATE NOCASE, o.piece_id COLLATE NOCASE, o.seq, o.id"

_TARGET_ROW_COLUMNS = (
    "r.ref AS operation_ref, o.op_code, o.op_type_name, o.seq, o.piece_id, "
    "o.batch_id, batch.part_name AS batch_part_name, b.ref AS batch_ref, "
    "part.part_no, part.part_name, p.ref AS part_ref, "
    "o.supplier_id, supplier.name AS supplier_name, s.ref AS supplier_ref, "
    "m.outsourcing_ref"
)

_TARGET_ROW_JOINS = (
    "CROSS JOIN Batches batch ON batch.batch_id=o.batch_id "
    "CROSS JOIN WorkbenchEntityRefs b ON b.kind='batch' AND b.active=1 AND b.entity_key=batch.batch_id "
    "CROSS JOIN Parts part ON part.part_no=batch.part_no "
    "CROSS JOIN WorkbenchEntityRefs p ON p.kind='part' AND p.active=1 AND p.entity_key=part.part_no "
    "LEFT JOIN Suppliers supplier ON supplier.supplier_id=o.supplier_id "
    "LEFT JOIN WorkbenchEntityRefs s ON s.kind='supplier' AND s.active=1 AND s.entity_key=supplier.supplier_id "
    "LEFT JOIN WorkbenchOutsourcingMembers m ON m.operation_ref=r.ref "
)

_TARGET_IDENTITY_SELECT = (
    "SELECT " + _TARGET_ROW_COLUMNS + " "
    "FROM BatchOperations o "
    "CROSS JOIN WorkbenchPlanSourceRefs r ON r.active=1 AND r.source_key=CAST(o.id AS TEXT) "
    + _TARGET_ROW_JOINS
)

_CHECKED_OPERATION_SELECT = (
    "SELECT o.source, " + _TARGET_ROW_COLUMNS + " "
    "FROM WorkbenchPlanSourceRefs r "
    "CROSS JOIN BatchOperations o ON o.id=CAST(r.source_key AS INTEGER) "
    + _TARGET_ROW_JOINS
)

_TARGET_SEARCH_JOINS = (
    "CROSS JOIN Batches batch ON batch.batch_id=o.batch_id "
    "CROSS JOIN Parts part ON part.part_no=batch.part_no "
    "LEFT JOIN Suppliers supplier ON supplier.supplier_id=o.supplier_id "
)

_TARGET_SEARCH_PREDICATE = (
    "AND ("
    "instr(lower(o.op_code),lower(?))>0 OR "
    "instr(lower(o.op_type_name),lower(?))>0 OR "
    "instr(lower(o.batch_id),lower(?))>0 OR "
    "instr(lower(batch.part_no),lower(?))>0 OR "
    "instr(lower(COALESCE(part.part_name,'')),lower(?))>0 OR "
    "instr(lower(COALESCE(o.supplier_id,'')),lower(?))>0 OR "
    "instr(lower(COALESCE(supplier.name,'')),lower(?))>0 OR "
    "instr(lower(COALESCE(o.piece_id,'')),lower(?))>0)"
)


class WorkbenchOutsourcingSourceFacts:
    """Exact, caller-owned source facts captured within one outsourcing transaction."""

    def __init__(self):
        self._entities = {}
        self._batch_parts = {}
        self._operations = {}
        self._memberships = {}
        self._routes = {}

    def active_entity(self, ref, kind):
        return self._entities.get((ref, kind))

    def batch_part(self, batch_ref):
        return self._batch_parts[batch_ref]

    def operation(self, ref):
        return self._operations.get(ref)

    def memberships(self, operation_refs):
        """Stored member rows of these already-sorted unique operation refs."""
        return [
            self._memberships[ref]
            for ref in operation_refs
            if ref in self._memberships
        ]

    def route_rows(self, batch_id, piece_id):
        return self._routes[(batch_id, piece_id)]

    def record_batch(self, identity, batch_row, part_identity, part_row):
        self._entities[(identity["ref"], "batch")] = {"identity": identity, "row": batch_row}
        self._batch_parts[identity["ref"]] = {"identity": part_identity, "row": part_row}

    def record_supplier(self, identity, supplier_row):
        self._entities[(identity["ref"], "supplier")] = {"identity": identity, "row": supplier_row}

    def record_operation(self, identity, op_row, batch_ref):
        self._operations[identity["ref"]] = {"identity": identity, "row": op_row, "batch_ref": batch_ref}


_OP_COLUMNS = SOURCE_TABLES["operation"][2]
_OP_SELECT_COLS = ",".join('+source."' + key + '" AS "op_' + key + '"' for key in _OP_COLUMNS)

_CAPTURE_ENTITIES_SQL = (
    "WITH requested(value) AS (SELECT value FROM json_each(?)) "
    "SELECT r.ref, r.kind, r.entity_key, r.revision, r.active, "
    '+b."batch_id" AS batch_id, +b."part_no" AS batch_part_no, +b."part_name" AS batch_part_name, '
    "pr.ref AS part_ref, pr.entity_key AS part_entity_key, pr.revision AS part_revision, pr.active AS part_active, "
    '+p."part_no" AS part_no, +p."part_name" AS part_name, '
    "NULL AS supplier_id, NULL AS supplier_name "
    "FROM requested AS j "
    "CROSS JOIN WorkbenchEntityRefs AS r "
    "ON r.ref = j.value AND r.active = 1 AND r.kind = 'batch' "
    'CROSS JOIN "Batches" AS b ON b."batch_id" = r.entity_key '
    "CROSS JOIN WorkbenchEntityRefs AS pr INDEXED BY idx_workbench_refs_active_key "
    'ON pr.kind = \'part\' AND pr.active = 1 AND pr.entity_key = +b."part_no" '
    'CROSS JOIN "Parts" AS p ON p."part_no" = pr.entity_key '
    "UNION ALL "
    "SELECT r.ref, r.kind, r.entity_key, r.revision, r.active, "
    "NULL AS batch_id, NULL AS batch_part_no, NULL AS batch_part_name, "
    "NULL AS part_ref, NULL AS part_entity_key, NULL AS part_revision, NULL AS part_active, "
    "NULL AS part_no, NULL AS part_name, "
    '+s."supplier_id" AS supplier_id, +s."name" AS supplier_name '
    "FROM requested AS j "
    "CROSS JOIN WorkbenchEntityRefs AS r "
    "ON r.ref = j.value AND r.active = 1 AND r.kind = 'supplier' "
    'CROSS JOIN "Suppliers" AS s ON s."supplier_id" = r.entity_key'
)

_CAPTURE_OPERATIONS_SQL = (
    "SELECT r.ref, r.source_key, r.active, "
    + _OP_SELECT_COLS
    + ", br.ref AS op_batch_ref "
    "FROM json_each(?) AS j "
    "CROSS JOIN WorkbenchPlanSourceRefs AS r "
    "ON r.ref = j.value AND r.active = 1 "
    'CROSS JOIN "BatchOperations" AS source ON source."id" = CAST(r.source_key AS INTEGER) '
    "CROSS JOIN WorkbenchEntityRefs AS br INDEXED BY idx_workbench_refs_active_key "
    'ON br.kind = \'batch\' AND br.active = 1 AND br.entity_key = +source."batch_id"'
)


class WorkbenchOutsourcingSourceRepository:
    def __init__(self, conn):
        self.conn = conn

    def active_entity(self, ref, kind):
        """Active entity identity and its stored source row in one joined lookup; None when absent or retired."""
        table, column, columns = SOURCE_TABLES[kind]
        selected = ",".join('+s."' + key + '" AS "src_' + key + '"' for key in columns)
        row = self.conn.execute(
            "SELECT r.ref, r.kind, r.entity_key, r.revision, r.active, "
            + selected
            + ' FROM WorkbenchEntityRefs r CROSS JOIN "'
            + table
            + '" s ON s."'
            + column
            + '"=r.entity_key WHERE r.ref=? AND r.kind=? AND r.active=1',
            (ref, kind),
        ).fetchone()
        if row is None:
            return None
        return {
            "identity": {key: row[key] for key in ("ref", "kind", "entity_key", "revision", "active")},
            "row": {key: row["src_" + key] for key in columns},
        }

    def _capture_entities(self, facts: WorkbenchOutsourcingSourceFacts, unique_refs) -> None:
        if not unique_refs:
            return
        for row in self.conn.execute(_CAPTURE_ENTITIES_SQL, (json.dumps(unique_refs),)):
            identity = {key: row[key] for key in ("ref", "kind", "entity_key", "revision", "active")}
            if row["kind"] == "batch":
                part_identity = {
                    "ref": row["part_ref"],
                    "kind": "part",
                    "entity_key": row["part_entity_key"],
                    "revision": row["part_revision"],
                    "active": row["part_active"],
                }
                facts.record_batch(
                    identity,
                    {
                        "batch_id": row["batch_id"],
                        "part_no": row["batch_part_no"],
                        "part_name": row["batch_part_name"],
                    },
                    part_identity,
                    {
                        "part_no": row["part_no"],
                        "part_name": row["part_name"],
                    },
                )
            else:
                facts.record_supplier(
                    identity,
                    {
                        "supplier_id": row["supplier_id"],
                        "name": row["supplier_name"],
                    },
                )

    def _capture_operations(self, facts: WorkbenchOutsourcingSourceFacts, op_refs_json: str) -> None:
        for row in self.conn.execute(_CAPTURE_OPERATIONS_SQL, (op_refs_json,)):
            identity = {"ref": row["ref"], "source_key": row["source_key"], "active": row["active"]}
            op_row = {col: row["op_" + col] for col in _OP_COLUMNS}
            facts.record_operation(identity, op_row, row["op_batch_ref"])

    def capture(self, targets, *, include_routes=False, include_memberships=False):
        """Read every dependency once for these targets in the caller's current transaction.

        No lookup on the result reads SQLite.
        """
        if not self.conn.in_transaction:
            raise RuntimeError("Outsourcing source capture requires a caller-owned snapshot")
        facts = WorkbenchOutsourcingSourceFacts()
        unique_entity_refs = list(
            dict.fromkeys(
                target[key]
                for target in targets
                for key in ("batch_ref", "supplier_ref")
                if target[key] is not None
            )
        )
        unique_op_refs = list(dict.fromkeys(ref for target in targets for ref in target["operation_refs"]))
        self._capture_entities(facts, unique_entity_refs)
        op_refs_json = json.dumps(unique_op_refs) if unique_op_refs else None
        if op_refs_json is not None:
            self._capture_operations(facts, op_refs_json)
        if include_memberships and op_refs_json is not None:
            for row in self.conn.execute(
                "SELECT operation_ref, outsourcing_ref "
                "FROM WorkbenchOutsourcingMembers "
                "WHERE operation_ref IN (SELECT value FROM json_each(?))",
                (op_refs_json,),
            ):
                facts._memberships[row["operation_ref"]] = {
                    "operation_ref": row["operation_ref"],
                    "outsourcing_ref": row["outsourcing_ref"],
                }
        if include_routes:
            for target in targets:
                if len(target["operation_refs"]) < 2:
                    continue
                op = facts.operation(target["operation_refs"][0])
                if op is not None:
                    row = op["row"]
                    key = row["batch_id"], row["piece_id"]
                    if key not in facts._routes:
                        facts._routes[key] = self.route_rows(*key)
        return facts

    def route_rows(self, batch_id, piece_id):
        """Actual operation order for one piece, including shared batch operations."""
        return [
            row[0]
            for row in self.conn.execute(
                "SELECT id FROM BatchOperations "
                "WHERE batch_id=? AND (? IS NULL OR piece_id IS ? OR piece_id IS NULL) ORDER BY seq,id",
                (batch_id, piece_id, piece_id),
            )
        ]

    def target_page(self, batch_id, query: str, *, number: int, size: int):
        """Paginated external operation rows: slice o.id via idx_wb_outsourcing_external_ops, then LEFT JOIN."""
        batch_where = (
            " AND o.batch_id=? COLLATE NOCASE AND o.batch_id=?"
            if batch_id is not None
            else ""
        )
        params: tuple = (batch_id, batch_id) if batch_id is not None else ()
        if query:
            from_where = (
                "FROM BatchOperations o "
                + _TARGET_SEARCH_JOINS
                + "WHERE o.source='external'"
                + batch_where
                + " "
                + _TARGET_SEARCH_PREDICATE
            )
            filter_params = params + (query,) * 8
        else:
            from_where = "FROM BatchOperations o WHERE o.source='external'" + batch_where
            filter_params = params
        total = self.conn.execute("SELECT COUNT(*) " + from_where, filter_params).fetchone()[0]
        offset = (number - 1) * size
        if total == 0 or offset >= total:
            return [], total
        page_ids = [
            row[0]
            for row in self.conn.execute(
                "SELECT o.id "
                + from_where
                + " ORDER BY "
                + _EXTERNAL_OP_ORDER
                + " LIMIT ? OFFSET ?",
                filter_params + (size, offset),
            )
        ]
        rows = self.conn.execute(
            _TARGET_IDENTITY_SELECT
            + "WHERE o.id IN (SELECT value FROM json_each(?)) ORDER BY "
            + _EXTERNAL_OP_ORDER,
            (json.dumps(page_ids),),
        ).fetchall()
        return [dict(row) for row in rows], total

    def target_rows_by_operation_refs(self, operation_refs):
        """Batch lookup of active operations by permanent operation_ref, regardless of source or page filter."""
        if not operation_refs:
            return {}
        rows = self.conn.execute(
            _CHECKED_OPERATION_SELECT
            + "WHERE r.active=1 AND r.ref IN (SELECT value FROM json_each(?))",
            (json.dumps(list(operation_refs)),),
        ).fetchall()
        return {row["operation_ref"]: dict(row) for row in rows}

    def unregistered_operation_rows(self, limit: int):
        """Up to limit + 1 unregistered external operations ordered by idx_wb_outsourcing_external_ops."""
        rows = self.conn.execute(
            "SELECT r.ref AS operation_ref, o.op_code, o.op_type_name, s.ref AS supplier_ref "
            "FROM BatchOperations o "
            "CROSS JOIN WorkbenchPlanSourceRefs r ON r.active=1 AND r.source_key=CAST(o.id AS TEXT) "
            "LEFT JOIN WorkbenchOutsourcingMembers m ON m.operation_ref=r.ref "
            "LEFT JOIN Suppliers supplier ON supplier.supplier_id=o.supplier_id "
            "LEFT JOIN WorkbenchEntityRefs s ON s.kind='supplier' AND s.active=1 AND s.entity_key=supplier.supplier_id "
            "WHERE o.source='external' AND m.outsourcing_ref IS NULL "
            "ORDER BY " + _EXTERNAL_OP_ORDER + " LIMIT ?",
            (limit + 1,),
        ).fetchall()
        return [dict(row) for row in rows]
