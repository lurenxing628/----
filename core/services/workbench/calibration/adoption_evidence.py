"""Re-read canonical calibration facts; never accept client-supplied statistics.

Preview and confirmation take the same path: ``read_evidence_facts`` reads stored facts in the caller's transaction,
``build_evidence`` projects, encodes and size-checks them after it with no connection.
"""

from datetime import datetime
from typing import Any, Callable, Dict, NamedTuple, Optional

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


def _source_revisions(linked_samples, unbound_samples):
    samples = linked_samples + unbound_samples
    return [
        {key: sample[key] for key in ("sample_ref", "sample_revision", "eligible", "exclusion_reasons")}
        for sample in sorted(samples, key=lambda row: row["sample_ref"])
    ]


def read_evidence_facts(conn, repo, template_ref, clock: Callable[[], datetime]) -> EvidenceFacts:
    """The stored facts behind one template's adoption evidence and the clock they are judged at, read once inside
    the read snapshot right after the template's read pinned it."""
    facts_reader = CalibrationFacts(conn)
    with facts_reader.read_snapshot() as ledger_scope:
        template, cal_template = require_template(repo, template_ref)
        as_of = clock()
        loaded = facts_reader.load_single_template(ledger_scope, cal_template)
        return EvidenceFacts(template, loaded, repo.latest_adoption(template_ref), as_of)


def build_evidence(facts: EvidenceFacts) -> CalibrationAdoptionEvidence:
    cal, report_histories = project_single_template(facts.loaded, as_of=facts.as_of)
    suggestion = cal.suggestion.to_adoption_dict(
        template_snapshot=cal.template_snapshot,
        sample_revisions=cal.sample_revisions,
    )
    selected = {
        sample["sample_ref"]: sample
        for sample in cal.linked_samples
        if sample["selected"]
    }
    samples = [
        ensure_sample_reports(selected[ref], report_histories=report_histories)
        for ref in cal.suggestion.sample_refs
    ]
    binding = {
        "schema_version": 2,
        "source": "production",
        "template": snapshot(facts.template),
        "source_revisions": _source_revisions(cal.linked_samples, cal.unbound_samples),
        "source_constraints": [item.to_dict() for item in cal.source_constraints],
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
        [reason.to_dict() for reason in cal.suggestion.blocked_reasons],
    )
    encoded = evidence.audit_document()
    if len(encoded.encode("utf-8")) > MAX_EVIDENCE_BYTES:
        raise WorkbenchCommandRejected("query_too_large", "采用依据超过 8 MB，系统没有截断完工记录，请缩小范围后重试。", 413)
    return evidence
