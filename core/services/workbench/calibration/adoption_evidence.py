"""Re-read canonical calibration facts; never accept client-supplied statistics.

Preview and confirmation take the same path: ``read_evidence_facts`` reads stored facts in the caller's transaction,
``build_evidence`` projects, encodes and size-checks them after it with no connection.
"""

from datetime import datetime
from typing import Any, Callable, Dict, NamedTuple, Optional

from core.models.workbench_calibration import (
    MAX_SAMPLES,
    MIN_SAMPLES,
    SUGGESTION_BELOW_PRECISION_CODE,
    issue,
)
from core.models.workbench_calibration_adoption import MAX_EVIDENCE_BYTES, CalibrationAdoptionEvidence
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_template_lineage import snapshot

from .adoption_policy import require_template
from .facts import CalibrationFacts, LoadedTemplate, project_single_template
from .samples import ensure_sample_reports


class EvidenceFacts(NamedTuple):
    template: Dict[str, Any]
    loaded: LoadedTemplate
    latest_adoption: Optional[Dict[str, Any]]
    as_of: datetime


def _source_revisions(detail):
    samples = detail["linked_samples"] + detail["unbound_samples"]
    return [
        {key: sample[key] for key in ("sample_ref", "sample_revision", "eligible", "exclusion_reasons")}
        for sample in sorted(samples, key=lambda row: row["sample_ref"])
    ]


def read_evidence_facts(conn, repo, template_ref, clock: Callable[[], datetime]) -> EvidenceFacts:
    """The stored facts behind one template's adoption evidence and the clock they are judged at."""
    as_of = clock()
    facts_reader = CalibrationFacts(conn)
    with facts_reader.read_snapshot() as ledger_scope:
        template, cal_template = require_template(repo, template_ref)
        loaded = facts_reader.load_single_template(ledger_scope, cal_template)
        return EvidenceFacts(template, loaded, repo.latest_adoption(template_ref), as_of)


def build_evidence(facts: EvidenceFacts, intent) -> CalibrationAdoptionEvidence:
    detail = project_single_template(facts.loaded, as_of=facts.as_of)
    row = detail["row"]
    suggestion = {
        key: value
        for key, value in row.items()
        if key not in ("generated_at", "blocked_reasons")
    }
    selected = {
        sample["sample_ref"]: sample
        for sample in detail["linked_samples"]
        if sample["selected"]
    }
    samples = [
        ensure_sample_reports(selected[ref], report_histories=detail["report_histories"])
        for ref in suggestion["sample_refs"]
    ]
    binding = {
        "schema_version": 2,
        "source": "production",
        "intent": intent,
        "template": snapshot(facts.template),
        "source_revisions": _source_revisions(detail),
        "source_constraints": detail["source_constraints"],
        "suggestion": suggestion,
        "latest_adoption": facts.latest_adoption,
    }
    method_blockers = [
        reason
        for reason in row["blocked_reasons"]
        if reason["code"] == SUGGESTION_BELOW_PRECISION_CODE
    ]
    blockers = _blockers(facts.template, suggestion, method_blockers)
    evidence = CalibrationAdoptionEvidence(
        facts.template,
        suggestion,
        samples,
        binding,
        facts.as_of.isoformat(timespec="seconds"),
        blockers,
    )
    encoded = evidence.audit_document()
    if len(encoded.encode("utf-8")) > MAX_EVIDENCE_BYTES:
        raise WorkbenchCommandRejected("query_too_large", "采用依据超过 8 MB，系统没有截断完工记录，请缩小范围后重试。", 413)
    return evidence


def _blockers(template, suggestion, method_blockers):
    blockers = []
    if template["source"] != "internal":
        blockers.append(issue("processing_basis_unconfirmed", "只有已确认按自制加工计算的模板才能采用。"))
    if suggestion["suggested_unit_hours"] is None or not MIN_SAMPLES <= suggestion["sample_count"] <= MAX_SAMPLES:
        blockers.append(issue("insufficient_samples", "这个模板版本下合格的整道完工记录不足 5 条，不能采用。"))
    blockers.extend(method_blockers)
    return blockers
