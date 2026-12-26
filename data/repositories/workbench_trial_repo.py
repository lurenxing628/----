"""Trial-only reads/writes. The command service owns the outer transaction, receipt and every ruling."""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from core.models.workbench_load_limits import MAX_WINDOW_OPERATIONS
from core.models.workbench_trial import BASE_KIND_BY_INPUT_KEY
from core.models.workbench_trial_codec import dump, load_object
from core.models.workbench_trial_scenario_archive import EncodedScenario
from core.shared.refs import new_ref


def _public_arrangement(value):
    return {
        "machine_ref": value["machine_ref"],
        "machine_code": value["machine_id"],
        "operator_ref": value["operator_ref"],
        "operator_code": value["operator_id"],
        "start": value["start"],
        "end": value["end"],
    }


@dataclass(frozen=True)
class EncodedDraft:
    """A new draft encoded once before the write lock (``encode_draft``): its base, stored admission, validation and
    rows as ``WorkbenchTrialRepository.create`` inserts them."""

    base_kind: str
    base_ref: str
    name: str
    admission_json: str
    validation_json: str
    created_at: str
    #: ``(row_ref, task_ref, operation_ref, source_task_ref, source_row_ref, ordinal, original_json, current_json)``
    rows: Tuple[Tuple[Any, ...], ...]


def encode_draft(admission, rows, checked, *, name: str, created_at: str) -> EncodedDraft:
    """Encode a new draft (``admission`` already in its stored form) for ``WorkbenchTrialRepository.create``."""
    key, value = next(iter(admission["input"]["base"].items()))
    return EncodedDraft(
        BASE_KIND_BY_INPUT_KEY[key],
        value,
        name,
        dump(admission),
        dump(checked),
        created_at,
        tuple(
            (
                row["row_ref"],
                row["task_ref"],
                row["operation_ref"],
                row["source_task_ref"],
                row["source_row_ref"],
                index,
                dump(row["original"]),
                dump(row["current"]),
            )
            for index, row in enumerate(rows)
        ),
    )


#: One stored change as ``WorkbenchTrialRepository.change_rows`` reads it: ``(change_ref, task_ref, before_json,
#: after_json, validation_json, recorded_at, local_operator)``.
ChangeRow = Sequence[Any]


def public_change_history(rows: Sequence[ChangeRow]) -> List[Dict[str, Any]]:
    """The public history of the changes ``rows`` (``WorkbenchTrialRepository.change_rows``), decoded with no read
    transaction open: each change's original evidence with the established public arrangement fields, its own and its
    cascaded rows'; a check repeated across changes is decoded once."""
    result: List[Dict[str, Any]] = []
    validations: Dict[str, Any] = {}
    for change_ref, task_ref, before_json, after_json, validation_json, recorded_at, local_operator in rows:
        if validation_json not in validations:
            validations[validation_json] = load_object(validation_json)
        before_doc: Dict[str, Any] = load_object(before_json)
        after_doc: Dict[str, Any] = load_object(after_json)
        result.append(
            {
                "change_ref": change_ref,
                "task_ref": task_ref,
                "before": _public_arrangement(before_doc["arrangement"]),
                "after": _public_arrangement(after_doc["arrangement"]),
                "validation": validations[validation_json],
                "recorded_at": recorded_at,
                "local_operator": local_operator,
                "cascaded": [
                    {
                        "task_ref": before_row["task_ref"],
                        "before": _public_arrangement(before_row["arrangement"]),
                        "after": _public_arrangement(after_row["arrangement"]),
                    }
                    for before_row, after_row in zip(before_doc["cascaded"], after_doc["cascaded"])
                ],
            }
        )
    return result


@dataclass(frozen=True)
class EncodedChange:
    """One arrangement change (with any cascaded rows) encoded before the write lock (``encode_change``)."""

    #: ``(current_json, row_ref)`` of each changed row, the dragged row first.
    rows: Tuple[Tuple[str, str], ...]
    task_ref: str
    before_json: str
    after_json: str
    validation_json: str


def encode_change(changed_rows: Sequence[Any], checked) -> EncodedChange:
    """Encode the rows ``plan_edit`` changed (the dragged row first, then its cascaded successors) and their check."""
    primary, *cascaded = changed_rows
    before_payload = {
        "arrangement": primary.before,
        "cascaded": [{"task_ref": item.row["task_ref"], "arrangement": item.before} for item in cascaded],
    }
    after_payload = {
        "arrangement": primary.after,
        "cascaded": [{"task_ref": item.row["task_ref"], "arrangement": item.after} for item in cascaded],
    }
    return EncodedChange(
        tuple((dump(item.after), item.row["row_ref"]) for item in changed_rows),
        primary.row["task_ref"],
        dump(before_payload),
        dump(after_payload),
        dump(checked),
    )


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

    def draft_rows(self, draft_ref):
        """All WorkbenchTrialRows of one draft in stored ordinal order (JSON columns undecoded)."""
        return [
            dict(raw)
            for raw in self.conn.execute(
                "SELECT * FROM WorkbenchTrialRows WHERE draft_ref=? ORDER BY ordinal LIMIT ?",
                (draft_ref, MAX_WINDOW_OPERATIONS + 1),
            )
        ]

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

    def create(self, draft: EncodedDraft, request_key, actor):
        """Insert one editing draft and its rows; returns the head's ``{"draft_ref", "revision", "status"}`` as
        written."""
        self._transaction()
        ref = new_ref()
        head = dict(
            self.conn.execute(
                """INSERT INTO WorkbenchTrialDrafts
            (draft_ref,name,base_kind,base_ref,admission_json,row_count,revision,status,
             validation_json,created_at,updated_at,local_operator,request_key)
            VALUES (?,?,?,?,?,?,1,'editing',?,?,?,?,?) RETURNING draft_ref,revision,status""",
                (
                    ref,
                    draft.name,
                    draft.base_kind,
                    draft.base_ref,
                    draft.admission_json,
                    len(draft.rows),
                    draft.validation_json,
                    draft.created_at,
                    draft.created_at,
                    actor,
                    request_key,
                ),
            ).fetchone()
        )
        self.conn.executemany(
            """INSERT INTO WorkbenchTrialRows
            (row_ref,task_ref,draft_ref,operation_ref,source_task_ref,source_row_ref,ordinal,
             original_json,current_json) VALUES (?,?,?,?,?,?,?,?,?)""",
            [
                (row_ref, task_ref, ref, operation_ref, source_task_ref, source_row_ref, ordinal, original, current)
                for row_ref, task_ref, operation_ref, source_task_ref, source_row_ref, ordinal, original, current in draft.rows
            ],
        )
        return head

    def change(self, head, change: EncodedChange, request_key, actor, now) -> int:
        """Record one arrangement change (with any cascaded rows) and advance the editing draft head once."""
        self._transaction()
        self.conn.executemany(
            "UPDATE WorkbenchTrialRows SET current_json=? WHERE row_ref=? AND draft_ref=?",
            [(current_json, row_ref, head["draft_ref"]) for current_json, row_ref in change.rows],
        )
        revision = self.conn.execute(
            """UPDATE WorkbenchTrialDrafts SET status=?,revision=revision+1,
               validation_json=?,updated_at=? WHERE draft_ref=? RETURNING revision""",
            (head["status"], change.validation_json, now, head["draft_ref"]),
        ).fetchone()[0]
        self.conn.execute(
            """INSERT INTO WorkbenchTrialChanges
            (change_ref,draft_ref,task_ref,revision,before_json,after_json,validation_json,
             recorded_at,local_operator,request_key) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                new_ref(),
                head["draft_ref"],
                change.task_ref,
                revision,
                change.before_json,
                change.after_json,
                change.validation_json,
                now,
                actor,
                request_key,
            ),
        )
        return revision

    def discard(self, draft_ref: str, now: str) -> int:
        """Mark an editing draft discarded without reading or rewriting its archived JSON payloads."""
        self._transaction()
        return self.conn.execute(
            """UPDATE WorkbenchTrialDrafts SET status='discarded',revision=revision+1,
               updated_at=? WHERE draft_ref=? RETURNING revision""",
            (now, draft_ref),
        ).fetchone()[0]

    def save(
        self,
        *,
        draft_ref: str,
        draft_revision: int,
        scenario_ref: str,
        name: str,
        encoded: EncodedScenario,
        resources_json: str,
        saved_at: str,
        request_key: str,
        actor: str,
    ) -> None:
        """Persist compact scenario metadata, save-time resources and the scenario's task rows without closing the draft
        (``draft_ref`` at ``draft_revision``): each row keeps its current arrangement and save-time payload, its original
        is its draft row's (``source_row_ref``), which never changes once written."""
        self._transaction()
        self.conn.execute(
            """INSERT INTO WorkbenchTrialScenarios
            (scenario_ref,draft_ref,name,revision,snapshot_json,resources_json,saved_at,local_operator,request_key)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                scenario_ref,
                draft_ref,
                name,
                draft_revision,
                encoded.header,
                resources_json,
                saved_at,
                actor,
                request_key,
            ),
        )
        self.conn.executemany(
            """INSERT INTO WorkbenchTrialScenarioRows
            (row_ref,task_ref,scenario_ref,source_row_ref,ordinal,operation_ref,current_json,payload_json)
            VALUES (?,?,?,?,?,?,?,?)""",
            [
                (
                    row.row_ref,
                    row.task_ref,
                    scenario_ref,
                    row.source_row_ref,
                    row.ordinal,
                    row.operation_ref,
                    row.current_json,
                    row.payload_json,
                )
                for row in encoded.rows
            ],
        )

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

    def change_rows(self, draft_ref: str, *, through_revision: Optional[int]) -> List[ChangeRow]:
        """One draft's recorded changes in revision order (all of them, or through ``through_revision``), as stored:
        ``public_change_history`` decodes them once the caller's read transaction ends."""
        if through_revision is None:
            cursor = self.conn.execute(
                """SELECT change_ref,task_ref,before_json,after_json,validation_json,
                recorded_at,local_operator FROM WorkbenchTrialChanges WHERE draft_ref=? ORDER BY revision""",
                (draft_ref,),
            )
        else:
            cursor = self.conn.execute(
                """SELECT change_ref,task_ref,before_json,after_json,validation_json,
                recorded_at,local_operator FROM WorkbenchTrialChanges
                WHERE draft_ref=? AND revision<=? ORDER BY revision""",
                (draft_ref, through_revision),
            )
        return cursor.fetchall()

    def _transaction(self):
        if not self.conn.in_transaction:
            raise RuntimeError("Trial writes require the caller's transaction")
