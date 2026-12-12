"""Trial-only reads/writes. The command service owns the outer transaction, receipt and every ruling."""

from typing import Any, Dict, Optional, Tuple

from core.models.workbench_load_limits import MAX_WINDOW_OPERATIONS
from core.models.workbench_trial import BASE_KIND_BY_INPUT_KEY
from core.models.workbench_trial_codec import dump, load_object
from core.models.workbench_trial_scenario_archive import EncodedScenario
from core.shared.refs import new_ref


def _public_arrangement(value):
    return {key: value[key] for key in ("machine_ref", "operator_ref", "start", "end")}


class WorkbenchTrialRepository:
    def __init__(self, conn):
        self.conn = conn

    def draft_scalar_header(self, draft_ref):
        """Scalar columns of one WorkbenchTrialDrafts row (no JSON archive columns), or None."""
        row = self.conn.execute(
            """SELECT draft_ref,name,base_kind,base_ref,row_count,revision,status,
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

    def draft_admission_scalars(self, draft_ref: str) -> Optional[Tuple[Optional[str], Optional[int], Optional[str]]]:
        """单条 SQL 定点读取草稿准入记下的基准身份 ``(baseline_ref, baseline_version)`` 与参与本次试调的批次永久编号
        （JSON 数组文本），不把整份 ``admission_json`` 拉回 Python；准入正文不是合法 JSON 时返回 None。草稿由调用方
        已读到的标量头或引用它的方案外键保证存在。"""
        row = self.conn.execute(
            "SELECT json_extract(admission_json, '$.baseline.plan_ref'), "
            "json_extract(admission_json, '$.baseline.version'), "
            "json_extract(admission_json, '$.participating_batch_refs') "
            "FROM WorkbenchTrialDrafts WHERE draft_ref = ? AND json_valid(admission_json)",
            (draft_ref,),
        ).fetchone()
        return None if row is None else (row[0], row[1], row[2])

    def draft_refresh_scalars(
        self, draft_ref: str
    ) -> Optional[Tuple[Optional[str], Optional[str], Optional[str], Optional[int]]]:
        """单条 SQL 定点读取按现场刷新沿用的准入片段：来源身份与显示范围（JSON 对象文本）、派生来源的方案名称，以及
        建稿时沿用的净调数（``derivation.carried``，不是派生草稿时为 None），不把整份 ``admission_json`` 拉回 Python；
        准入正文不是合法 JSON 时返回 None。草稿由调用方已读到的标量头保证存在。"""
        row = self.conn.execute(
            "SELECT json_extract(admission_json, '$.source.identity'), "
            "json_extract(admission_json, '$.input.scope'), "
            "json_extract(admission_json, '$.derivation.from_name'), "
            "json_extract(admission_json, '$.derivation.carried') "
            "FROM WorkbenchTrialDrafts WHERE draft_ref = ? AND json_valid(admission_json)",
            (draft_ref,),
        ).fetchone()
        return None if row is None else (row[0], row[1], row[2], row[3])

    def draft_admission_header(self, draft_ref):
        """Scalar columns plus admission_json of one WorkbenchTrialDrafts row (no validation_json), or None."""
        row = self.conn.execute(
            """SELECT draft_ref,name,base_kind,base_ref,admission_json,row_count,revision,status,
                      created_at,updated_at,local_operator,request_key
               FROM WorkbenchTrialDrafts WHERE draft_ref=?""",
            (draft_ref,),
        ).fetchone()
        return None if row is None else dict(row)

    def latest_official_head(self) -> Dict[str, Any]:
        """最新正式计划的两列标量头 ``{"plan_ref", "version"}``，无正式计划时两值皆为 ``None``。"""
        row = self.conn.execute(
            "SELECT plan_ref, version FROM ScheduleHistory ORDER BY version DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return {"plan_ref": None, "version": None}
        return {"plan_ref": row[0], "version": row[1]}

    def draft_rows(self, draft_ref):
        """All WorkbenchTrialRows of one draft in stored ordinal order (JSON columns undecoded)."""
        return [dict(raw) for raw in self.conn.execute(
            "SELECT * FROM WorkbenchTrialRows WHERE draft_ref=? ORDER BY ordinal LIMIT ?", (draft_ref, MAX_WINDOW_OPERATIONS + 1))]

    def iter_draft_replay_rows(self, draft_ref):
        """Replay-needed columns of one draft's rows in stored ordinal order (JSON columns undecoded)."""
        cursor = self.conn.execute(
            """SELECT ordinal, operation_ref, original_json, current_json
               FROM WorkbenchTrialRows
               WHERE draft_ref = ?
               ORDER BY ordinal ASC
               LIMIT ?""",
            (draft_ref, MAX_WINDOW_OPERATIONS + 1),
        )
        return (dict(row) for row in cursor)

    def create(self, admission, rows, checked, request_key, actor, now, *, name=""):
        """Insert one editing draft (``admission`` already in its stored form) and its rows; returns the head's
        ``{"draft_ref", "revision", "status"}`` as written."""
        self._transaction()
        ref = new_ref()
        key, value = next(iter(admission["input"]["base"].items()))
        head = dict(self.conn.execute("""INSERT INTO WorkbenchTrialDrafts
            (draft_ref,name,base_kind,base_ref,admission_json,row_count,revision,status,
             validation_json,created_at,updated_at,local_operator,request_key)
            VALUES (?,?,?,?,?,?,1,'editing',?,?,?,?,?) RETURNING draft_ref,revision,status""",
            (ref, name, BASE_KIND_BY_INPUT_KEY[key], value, dump(admission), len(rows), dump(checked), now, now, actor,
             request_key)).fetchone())
        self.conn.executemany("""INSERT INTO WorkbenchTrialRows
            (row_ref,task_ref,draft_ref,operation_ref,source_task_ref,source_row_ref,ordinal,
             original_json,current_json) VALUES (?,?,?,?,?,?,?,?,?)""",
            [(row["row_ref"], row["task_ref"], ref, row["operation_ref"], row["source_task_ref"], row["source_row_ref"],
              index, dump(row["original"]), dump(row["current"])) for index, row in enumerate(rows)])
        return head

    def change(self, head, changed_rows, checked, request_key, actor, now) -> int:
        """Record one arrangement change (with any cascaded rows) and advance the editing draft head once."""
        self._transaction()
        primary, *cascaded = changed_rows
        checked_json = dump(checked)
        self.conn.executemany(
            "UPDATE WorkbenchTrialRows SET current_json=? WHERE row_ref=? AND draft_ref=?",
            [(dump(item.after), item.row["row_ref"], head["draft_ref"]) for item in changed_rows],
        )
        revision = self._transition(head, head["status"], checked_json, now)
        before_payload = {
            "arrangement": primary.before,
            "cascaded": [{"task_ref": item.row["task_ref"], "arrangement": item.before} for item in cascaded],
        }
        after_payload = {
            "arrangement": primary.after,
            "cascaded": [{"task_ref": item.row["task_ref"], "arrangement": item.after} for item in cascaded],
        }
        self.conn.execute("""INSERT INTO WorkbenchTrialChanges
            (change_ref,draft_ref,task_ref,revision,before_json,after_json,validation_json,
             recorded_at,local_operator,request_key) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (new_ref(), head["draft_ref"], primary.row["task_ref"], revision, dump(before_payload),
             dump(after_payload), checked_json, now, actor, request_key))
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
        """Persist compact scenario metadata, save-time resources and the scenario's task rows without closing the draft:
        each row keeps its current arrangement and save-time payload, its original is its draft row's (``source_row_ref``),
        which never changes once written."""
        self._transaction()
        ref = snapshot["scenario_ref"]
        self.conn.execute("""INSERT INTO WorkbenchTrialScenarios
            (scenario_ref,draft_ref,name,revision,snapshot_json,resources_json,saved_at,local_operator,request_key)
            VALUES (?,?,?,?,?,?,?,?,?)""", (ref, head["draft_ref"], snapshot["name"], head["revision"],
            encoded.header, resources_json, now, actor, request_key))
        self.conn.executemany("""INSERT INTO WorkbenchTrialScenarioRows
            (row_ref,task_ref,scenario_ref,source_row_ref,ordinal,operation_ref,current_json,payload_json)
            VALUES (?,?,?,?,?,?,?,?)""",
            [(row.row_ref, row.task_ref, ref, row.source_row_ref, row.ordinal, row.operation_ref,
              row.current_json, row.payload_json)
             for row in encoded.rows])

    def scenario_scalar_header(self, ref):
        """Scalar columns of one WorkbenchTrialScenarios row (no JSON archive columns), or None."""
        row = self.conn.execute(
            """SELECT scenario_ref,draft_ref,name,revision,saved_at,local_operator,request_key
               FROM WorkbenchTrialScenarios WHERE scenario_ref=?""",
            (ref,),
        ).fetchone()
        return None if row is None else dict(row)

    def scenario_replay_header(self, ref: str) -> Optional[Tuple[str, Optional[str], int, Optional[int]]]:
        """派生草稿要读的方案名称、它的根来源身份（``$.snapshot.base_identity`` 的 JSON 对象文本）、方案自身记下的
        草稿修订号，以及它保存时草稿建稿沿用的净调数（``$.snapshot.derivation.carried``，不是派生草稿时为 None），不把
        整份 ``snapshot_json`` 拉回 Python；方案不存在时返回 None，快照正文不是合法 JSON 时身份为 None。"""
        row = self.conn.execute(
            "SELECT name, CASE WHEN json_valid(snapshot_json) "
            "THEN json_extract(snapshot_json, '$.snapshot.base_identity') END, revision, "
            "CASE WHEN json_valid(snapshot_json) "
            "THEN json_extract(snapshot_json, '$.snapshot.derivation.carried') END "
            "FROM WorkbenchTrialScenarios WHERE scenario_ref = ?",
            (ref,),
        ).fetchone()
        return None if row is None else (row[0], row[1], row[2], row[3])

    def scenario_archives(self, ref):
        """The stored JSON archive columns (snapshot_json, resources_json) of an admitted scenario."""
        row = self.conn.execute(
            "SELECT snapshot_json,resources_json FROM WorkbenchTrialScenarios WHERE scenario_ref=?",
            (ref,),
        ).fetchone()
        return {"snapshot_json": row[0], "resources_json": row[1]}

    def scenario_snapshot_archive(self, ref: str) -> Dict[str, Any]:
        """Admitted scenario's ``snapshot_json`` plus SQL-measured ``resources_bytes`` (no scalar re-read or ``resources_json``)."""
        row = self.conn.execute(
            "SELECT snapshot_json, length(CAST(resources_json AS BLOB)) AS resources_bytes "
            "FROM WorkbenchTrialScenarios WHERE scenario_ref = ?",
            (ref,),
        ).fetchone()
        return {"snapshot_json": row[0], "resources_bytes": row[1]}

    def scenario_resources_json(self, ref: str) -> str:
        """Admitted scenario's ``resources_json`` text, read once only after adoption gates pass."""
        row = self.conn.execute(
            "SELECT resources_json FROM WorkbenchTrialScenarios WHERE scenario_ref = ?",
            (ref,),
        ).fetchone()
        return row[0]

    def scenario_header_without_resources(self, ref: str):
        """One WorkbenchTrialScenarios row with ``resources_json`` replaced by its UTF-8 byte length, or None."""
        row = self.conn.execute(
            """SELECT scenario_ref, draft_ref, name, revision, saved_at, local_operator, request_key,
                      snapshot_json,
                      length(CAST(resources_json AS BLOB)) AS resources_bytes
               FROM WorkbenchTrialScenarios WHERE scenario_ref = ?""",
            (ref,),
        ).fetchone()
        return None if row is None else dict(row)

    def iter_scenario_rows(self, ref):
        """Each permanent task row of one scenario in stored ordinal order, with its draft row's original
        (JSON columns undecoded)."""
        cursor = self.conn.execute(
            """SELECT sr.row_ref, sr.task_ref, sr.source_row_ref, sr.ordinal, sr.operation_ref,
                      tr.original_json AS original_json, sr.current_json, sr.payload_json
               FROM WorkbenchTrialScenarioRows sr
               JOIN WorkbenchTrialRows tr ON tr.row_ref = sr.source_row_ref
               WHERE sr.scenario_ref = ?
               ORDER BY sr.ordinal ASC""",
            (ref,),
        )
        return (dict(row) for row in cursor)

    def iter_scenario_replay_rows(self, ref):
        """Replay-needed columns of one scenario's rows in stored ordinal order, with their draft rows' originals
        (JSON columns undecoded)."""
        cursor = self.conn.execute(
            """SELECT sr.ordinal, sr.operation_ref, tr.original_json AS original_json, sr.current_json
               FROM WorkbenchTrialScenarioRows sr
               JOIN WorkbenchTrialRows tr ON tr.row_ref = sr.source_row_ref
               WHERE sr.scenario_ref = ?
               ORDER BY sr.ordinal ASC
               LIMIT ?""",
            (ref, MAX_WINDOW_OPERATIONS + 1),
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
            before_doc, after_doc = item["before"], item["after"]
            item["before"] = _public_arrangement(before_doc["arrangement"])
            item["after"] = _public_arrangement(after_doc["arrangement"])
            item["cascaded"] = [
                {
                    "task_ref": before_row["task_ref"],
                    "before": _public_arrangement(before_row["arrangement"]),
                    "after": _public_arrangement(after_row["arrangement"]),
                }
                for before_row, after_row in zip(before_doc["cascaded"], after_doc["cascaded"])
            ]
        return result

    def _transaction(self):
        if not self.conn.in_transaction:
            raise RuntimeError("Trial writes require the caller's transaction")
