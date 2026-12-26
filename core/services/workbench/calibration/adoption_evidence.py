"""Re-read canonical calibration facts; never accept client-supplied statistics.

Preview and confirmation take the same path: ``read_evidence_facts`` streams narrow candidates in chunks inside
the caller's read transaction to build a bounded incremental digest plus full ledger facts only for the <=20
selected samples; ``build_evidence`` projects, encodes and size-checks them after it with zero SQL.
"""

import hashlib
from datetime import datetime
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from core.models.workbench_calibration import CalibrationTemplate
from core.models.workbench_calibration_adoption import MAX_EVIDENCE_BYTES, CalibrationAdoptionEvidence
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_template_lineage import snapshot
from core.services.execution.ledger_reader import project_loaded_fact_map
from core.shared.strict_json import canonical_json

from .adoption_policy import require_template
from .facts import CalibrationFacts
from .method import CalibrationIssue, CalibrationSuggestion, SampleAccumulator
from .samples import (
    EligibleSample,
    ensure_sample_reports,
    review_state_sample,
    template_snapshot_text,
)
from .template_lineage_calibration import build_single_template_suggestion, project_template_samples

_DIGEST_CHUNK_SIZE = 2000


class EvidenceFacts(NamedTuple):
    template: Dict[str, Any]
    cal_template: CalibrationTemplate
    suggestion: CalibrationSuggestion
    source_constraints: Tuple[CalibrationIssue, ...]
    candidate_digest: Dict[str, Any]
    selected_rows: List[Dict[str, Any]]
    selected_ledger: Optional[Dict[str, Any]]
    latest_adoption: Optional[Dict[str, Any]]
    as_of: datetime


def read_evidence_facts(conn, repo, template_ref, clock: Callable[[], datetime]) -> EvidenceFacts:
    """Stream all linked and same-part unbound candidates in stable operation_ref order to compute an incremental
    SHA-256 digest and exact suggestion summary, then load full ledger facts only for the <=20 selected samples."""
    facts_reader = CalibrationFacts(conn)
    with facts_reader.read_snapshot() as ledger_scope:
        template, cal_template = require_template(repo, template_ref)
        as_of = clock()
        by_ref = {cal_template.operation_ref: cal_template}
        linked_acc = SampleAccumulator()
        unbound_acc = SampleAccumulator()
        hasher = hashlib.sha256()
        for chunk in facts_reader.repo.iter_template_candidate_chunks(
            cal_template.part_no, cal_template.operation_ref, order_by="ref", chunk_size=_DIGEST_CHUNK_SIZE
        ):
            report_revisions = facts_reader.repo.candidate_report_revisions([row["operation_ref"] for row in chunk])
            for row in chunk:
                ref = row["operation_ref"]
                has_effective_pause = bool(row["has_effective_pause"])
                outcome, lineage, _ = review_state_sample(
                    row,
                    by_ref=by_ref,
                    as_of=as_of,
                    has_effective_pause=has_effective_pause,
                )
                if lineage is not None:
                    linked_acc.add(outcome)
                else:
                    unbound_acc.add(outcome)
                entry = {
                    "operation_ref": ref,
                    "source": row["source"],
                    "piece_id": row["piece_id"],
                    "batch_quantity": row["batch_quantity"],
                    "lineage": None
                    if lineage is None
                    else [
                        lineage.template_operation_ref,
                        lineage.template_revision,
                        lineage.evidence_ref,
                        lineage.source_eligible,
                        lineage.instance_modified,
                    ],
                    "has_effective_pause": has_effective_pause,
                    "eligible": isinstance(outcome, EligibleSample),
                    "exclusion_codes": []
                    if isinstance(outcome, EligibleSample)
                    else [item["code"] for item in outcome.exclusion_reasons],
                    "reports": report_revisions.get(ref, []),
                }
                hasher.update(canonical_json(entry).encode("utf-8"))
                hasher.update(b"\n")

        linked_summary = linked_acc.summarize()
        unbound_summary = unbound_acc.summarize() if unbound_acc.candidate_count else None
        suggestion, source_constraints = build_single_template_suggestion(cal_template, linked_summary, unbound_summary)
        selected_refs = suggestion.sample_refs
        if selected_refs:
            selected_rows = facts_reader.repo.template_candidate_rows_by_refs(
                cal_template.part_no, cal_template.operation_ref, selected_refs
            )
            facts_reader.ledger.seed_operations(ledger_scope, selected_rows)
            selected_ledger: Optional[Dict[str, Any]] = facts_reader.ledger.load(
                ledger_scope, selected_refs, include_history=True
            )
        else:
            selected_rows = []
            selected_ledger = None
        candidate_digest = {
            "algorithm": "sha256",
            "digest": hasher.hexdigest(),
            "linked_count": linked_acc.candidate_count,
            "unbound_count": unbound_acc.candidate_count,
        }
        return EvidenceFacts(
            template=template,
            cal_template=cal_template,
            suggestion=suggestion,
            source_constraints=source_constraints,
            candidate_digest=candidate_digest,
            selected_rows=selected_rows,
            selected_ledger=selected_ledger,
            latest_adoption=repo.latest_adoption(template_ref),
            as_of=as_of,
        )


def build_evidence(facts: EvidenceFacts) -> CalibrationAdoptionEvidence:
    if facts.selected_rows and facts.selected_ledger is not None:
        projections = project_loaded_fact_map(facts.selected_ledger).by_ref
        selected_by_ref, sample_revisions = project_template_samples(
            facts.cal_template,
            facts.selected_rows,
            projections,
            selected_refs=facts.suggestion.sample_refs,
            as_of=facts.as_of,
        )
        report_histories = facts.selected_ledger["reports"]
        samples = [
            ensure_sample_reports(selected_by_ref[ref], report_histories=report_histories)
            for ref in facts.suggestion.sample_refs
        ]
    else:
        sample_revisions = []
        samples = []

    suggestion = facts.suggestion.to_adoption_dict(
        template_snapshot=template_snapshot_text(facts.cal_template.operation_ref, facts.cal_template.revision),
        sample_revisions=sample_revisions,
    )
    binding = {
        "schema_version": 3,
        "source": "production",
        "template": snapshot(facts.template),
        "candidate_digest": facts.candidate_digest,
        "source_constraints": [item.to_dict() for item in facts.source_constraints],
        "suggestion": suggestion,
        "latest_adoption": facts.latest_adoption,
    }
    # 采纳资格直接复用 build_suggestion_record 产出的单一来源 blocked_reasons，不另算第二套阻断规则。
    evidence = CalibrationAdoptionEvidence(
        facts.template,
        suggestion,
        samples,
        binding,
        facts.as_of.isoformat(timespec="seconds"),
        [reason.to_dict() for reason in facts.suggestion.blocked_reasons],
    )
    encoded = evidence.audit_document()
    if len(encoded.encode("utf-8")) > MAX_EVIDENCE_BYTES:
        raise WorkbenchCommandRejected("query_too_large", "采用依据超过 8 MB，请缩小范围后重试。", 413)
    return evidence
