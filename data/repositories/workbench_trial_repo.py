"""Trial-only reads/writes. The command service owns the outer transaction, receipt and every ruling."""

from core.models.workbench_load_limits import MAX_WINDOW_OPERATIONS
from core.models.workbench_trial_codec import dump, load_object
from core.models.workbench_trial_scenario_archive import EncodedScenario
from core.shared.refs import new_ref

HISTORY_REFERENCE_FORMAT = "trial-change-history-ref-v1"


def history_reference(draft_ref, revision):
    """Bind a command to the immutable change ledger at its committed revision."""
    return {"format": HISTORY_REFERENCE_FORMAT, "draft_ref": draft_ref, "through_revision": revision}


class WorkbenchTrialRepository:
    def __init__(self, conn):
        self.conn = conn

    def draft_scalar_header(self, draft_ref):
        """Scalar columns of one WorkbenchTrialDrafts row (no JSON archive columns), or None."""
        row = self.conn.execute(
            """SELECT draft_ref,base_kind,base_ref,row_count,revision,status,
                      created_at,updated_at,local_operator,request_key
               FROM WorkbenchTrialDrafts WHERE draft_ref=?""",
            (draft_ref,),
        ).fetchone()
        return None if row is None else dict(row)

    def draft_archives(self, draft_ref):
        """The stored JSON archive columns (admission_json, validation_json) of an admitted draft."""
        row = self.conn.execute(
            "SELECT admission_json,validation_json FROM WorkbenchTrialDrafts WHERE draft_ref=?",
            (draft_ref,),
        ).fetchone()
        return {"admission_json": row[0], "validation_json": row[1]}

    def draft_admission_header(self, draft_ref):
        """Scalar columns plus admission_json of one WorkbenchTrialDrafts row (no validation_json), or None."""
        row = self.conn.execute(
            """SELECT draft_ref,base_kind,base_ref,admission_json,row_count,revision,status,
                      created_at,updated_at,local_operator,request_key
               FROM WorkbenchTrialDrafts WHERE draft_ref=?""",
            (draft_ref,),
        ).fetchone()
        return None if row is None else dict(row)

    def draft_header_if_baseline_matches(self, draft_ref, latest_version):
        """单条 SQL 核对草稿准入记下的基准版本：版本匹配时返回草稿标量头与 ``admission_json``（不拉
        ``validation_json``，同版只查一次表），异版时不把大 ``admission_json`` 拉进 Python、直接返回 None。
        草稿由引用它的方案外键保证存在。"""
        row = self.conn.execute(
            """SELECT draft_ref,base_kind,base_ref,row_count,revision,status,
                      created_at,updated_at,local_operator,request_key,
                      CASE WHEN json_extract(admission_json,'$.baseline.version') IS ? THEN admission_json END AS admission_json
               FROM WorkbenchTrialDrafts WHERE draft_ref=?""",
            (latest_version, draft_ref),
        ).fetchone()
        if row["admission_json"] is None:
            return None
        return dict(row)

    def draft_rows(self, draft_ref):
        """All WorkbenchTrialRows of one draft in stored ordinal order (JSON columns undecoded)."""
        return [dict(raw) for raw in self.conn.execute(
            "SELECT * FROM WorkbenchTrialRows WHERE draft_ref=? ORDER BY ordinal LIMIT ?", (draft_ref, MAX_WINDOW_OPERATIONS + 1))]

    def create(self, admission, rows, checked, request_key, actor, now):
        self._transaction()
        ref = new_ref()
        key, value = next(iter(admission["input"]["base"].items()))
        admission_json = dump(admission)
        self.conn.execute("""INSERT INTO WorkbenchTrialDrafts
            (draft_ref,base_kind,base_ref,admission_json,row_count,revision,status,
             validation_json,created_at,updated_at,local_operator,request_key)
            VALUES (?,?,?,?,?,1,'editing',?,?,?,?,?)""",
            (ref, key, value, admission_json, len(rows), dump(checked), now, now, actor, request_key))
        stored_rows = []
        for index, row in enumerate(rows):
            original_json = dump(row["original"])
            stored_rows.append((row["row_ref"], row["task_ref"], ref, row["operation_ref"], row["source_task_ref"],
                                row["source_row_ref"], index, original_json, dump(row["current"])))
        self.conn.executemany("""INSERT INTO WorkbenchTrialRows
            (row_ref,task_ref,draft_ref,operation_ref,source_task_ref,source_row_ref,ordinal,
             original_json,current_json) VALUES (?,?,?,?,?,?,?,?,?)""",
            stored_rows)
        head = {"draft_ref": ref, "base_kind": key, "base_ref": value, "admission": admission,
                "row_count": len(rows), "revision": 1, "status": "editing",
                "validation": checked, "created_at": now, "updated_at": now, "local_operator": actor,
                "request_key": request_key}
        return head, [dict(row, draft_ref=ref, ordinal=index) for index, row in enumerate(rows)]

    def change(self, head, row, before, checked, request_key, actor, now) -> int:
        """Record one arrangement change and advance the editing draft head."""
        self._transaction()
        current_json, checked_json = dump(row["current"]), dump(checked)
        self.conn.execute("UPDATE WorkbenchTrialRows SET current_json=? WHERE row_ref=? AND draft_ref=?",
                          (current_json, row["row_ref"], head["draft_ref"]))
        revision = self._transition(head, head["status"], checked_json, now)
        self.conn.execute("""INSERT INTO WorkbenchTrialChanges
            (change_ref,draft_ref,task_ref,revision,before_json,after_json,validation_json,
             recorded_at,local_operator,request_key) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (new_ref(), head["draft_ref"], row["task_ref"], revision, dump(before),
             current_json, checked_json, now, actor, request_key))
        return revision

    def transition(self, head, status, checked, now) -> int:
        """Advance the editing draft head to ``status``."""
        self._transaction()
        return self._transition(head, status, dump(checked), now)

    def _transition(self, head, status: str, checked_json: str, now: str) -> int:
        return self.conn.execute(
            """UPDATE WorkbenchTrialDrafts SET status=?,revision=revision+1,
               validation_json=?,updated_at=? WHERE draft_ref=? RETURNING revision""",
            (status, checked_json, now, head["draft_ref"]),
        ).fetchone()[0]

    def save(self, head, snapshot, encoded: EncodedScenario, resources_json: str, request_key, actor, now):
        """Persist compact scenario metadata, save-time resources and permanent task bodies."""
        self._transaction()
        ref = snapshot["scenario_ref"]
        self.conn.execute("""INSERT INTO WorkbenchTrialScenarios
            (scenario_ref,draft_ref,name,revision,snapshot_json,resources_json,saved_at,local_operator,request_key)
            VALUES (?,?,?,?,?,?,?,?,?)""", (ref, head["draft_ref"], snapshot["name"], head["revision"],
            encoded.header, resources_json, now, actor, request_key))
        self.conn.executemany("""INSERT INTO WorkbenchTrialScenarioRows
            (row_ref,task_ref,scenario_ref,source_row_ref,payload_json) VALUES (?,?,?,?,?)""",
            [(row["row_ref"], row["task_ref"], ref, row["source_row_ref"], text)
             for row, text in zip(snapshot["tasks"], encoded.tasks)])
        self._transition(head, "saved", dump(snapshot["validation"]), now)

    def scenario_scalar_header(self, ref):
        """Scalar columns of one WorkbenchTrialScenarios row (no JSON archive columns), or None."""
        row = self.conn.execute(
            """SELECT scenario_ref,draft_ref,name,revision,saved_at,local_operator,request_key
               FROM WorkbenchTrialScenarios WHERE scenario_ref=?""",
            (ref,),
        ).fetchone()
        return None if row is None else dict(row)

    def scenario_adoption_history_header(self, ref):
        """Scalar columns of one WorkbenchTrialScenarios row plus its parent draft's current revision, or None."""
        row = self.conn.execute(
            """SELECT s.scenario_ref, s.draft_ref, s.name, s.revision,
                      s.saved_at, s.local_operator, s.request_key,
                      d.revision AS draft_revision
               FROM WorkbenchTrialScenarios AS s
               JOIN WorkbenchTrialDrafts AS d ON d.draft_ref = s.draft_ref
               WHERE s.scenario_ref = ?""",
            (ref,),
        ).fetchone()
        return None if row is None else dict(row)

    def scenario_archives(self, ref):
        """The stored JSON archive columns (snapshot_json, resources_json) of an admitted scenario."""
        row = self.conn.execute(
            "SELECT snapshot_json,resources_json FROM WorkbenchTrialScenarios WHERE scenario_ref=?",
            (ref,),
        ).fetchone()
        return {"snapshot_json": row[0], "resources_json": row[1]}

    def scenario_header(self, ref):
        """The whole WorkbenchTrialScenarios row of one scenario, or None."""
        row = self.conn.execute("SELECT * FROM WorkbenchTrialScenarios WHERE scenario_ref=?", (ref,)).fetchone()
        return None if row is None else dict(row)

    def iter_scenario_rows(self, ref):
        """Each permanent task row of one scenario in its source draft's ordinal order."""
        cursor = self.conn.execute(
            """SELECT sr.row_ref, sr.task_ref, sr.source_row_ref, sr.payload_json
               FROM WorkbenchTrialScenarioRows AS sr
               JOIN WorkbenchTrialRows AS r ON r.row_ref = sr.source_row_ref
               WHERE sr.scenario_ref = ?
               ORDER BY r.ordinal ASC""",
            (ref,),
        )
        return (dict(row) for row in cursor)

    def changes(self, draft_ref, *, through_revision):
        if through_revision is None:
            cursor = self.conn.execute("""SELECT change_ref,task_ref,before_json,after_json,validation_json,
                recorded_at,local_operator FROM WorkbenchTrialChanges WHERE draft_ref=? ORDER BY revision""", (draft_ref,))
        else:
            cursor = self.conn.execute("""SELECT change_ref,task_ref,before_json,after_json,validation_json,
                recorded_at,local_operator FROM WorkbenchTrialChanges
                WHERE draft_ref=? AND revision<=? ORDER BY revision""", (draft_ref, through_revision))
        result, validations = [], {}
        for row in cursor:
            if row[4] not in validations:
                validations[row[4]] = load_object(row[4])
            result.append({"change_ref": row[0], "task_ref": row[1], "before": load_object(row[2]), "after": load_object(row[3]),
                           "validation": validations[row[4]], "recorded_at": row[5], "local_operator": row[6]})
        return result

    def public_history(self, draft_ref, *, through_revision=None):
        """Original historical evidence, with the established public arrangement fields."""
        result = self.changes(draft_ref, through_revision=through_revision)
        for item in result:
            for side in ("before", "after"):
                item[side] = {key: item[side][key] for key in ("machine_ref", "operator_ref", "start", "end")}
        return result

    def _transaction(self):
        if not self.conn.in_transaction:
            raise RuntimeError("Trial writes require the caller's transaction")
