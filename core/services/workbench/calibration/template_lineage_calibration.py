"""One evaluation per instance and one sample group per exact template identity."""

from collections import defaultdict
from fractions import Fraction
from typing import Dict

from core.models.workbench_calibration import CalibrationCandidate, issue

from .method import build_suggestion, public_suggestion, summarize_samples
from .samples import project_instance_lineage, review_sample, review_state_sample, template_snapshot_text


def _merge_exclusion_reasons(first, second):
    counts, messages = defaultdict(int), {}
    for row in first + second:
        code = row["code"]
        counts[code] += row["count"]
        messages[code] = row["message"]
    return [{"code": code, "message": messages[code], "count": count} for code, count in sorted(counts.items())]


def _build_template_rows(templates, samples_by_template, unbound, exact_unit_hours, *, as_of):
    unbound_summaries = {key: summarize_samples(values, exact_unit_hours) for key, values in unbound.items()}
    empty = summarize_samples([], exact_unit_hours)
    rows = []
    generated_at = as_of.isoformat(timespec="seconds")
    for template in templates:
        template_samples = samples_by_template.get(template.operation_ref, [])
        summary = summarize_samples(template_samples, exact_unit_hours)
        missing = unbound_summaries.get(template.part_no, empty)
        summary.fields["candidate_count"] += missing.fields["candidate_count"]
        summary.fields["excluded_count"] += missing.fields["excluded_count"]
        if missing.fields["exclusion_reasons"]:
            summary.fields["exclusion_reasons"] = _merge_exclusion_reasons(
                summary.fields["exclusion_reasons"], missing.fields["exclusion_reasons"]
            )
        rows.append(build_suggestion(template, summary, generated_at=generated_at))
    constraints = (
        [issue("template_lineage_missing", "部分完工记录未关联工艺模板，未参与校准。")]
        if any(unbound.values())
        else []
    )
    return rows, constraints


def project_state_calibration(templates, instances, *, as_of):
    """全部模板的公开建议行（列表、筛选与导出共用，定额按小时）、样本与来源限制。"""
    by_ref = {row.operation_ref: row for row in templates}
    samples_by_template, unbound = defaultdict(list), defaultdict(list)
    samples_by_ref = {}
    exact_unit_hours: Dict[str, Fraction] = {}
    for row in instances:
        sample, exact_ratio = review_state_sample(
            row, by_ref=by_ref, as_of=as_of, has_effective_pause=bool(row["has_effective_pause"])
        )
        samples_by_ref[sample["sample_ref"]] = sample
        if exact_ratio is not None:
            exact_unit_hours[sample["sample_ref"]] = exact_ratio
        if sample["template_operation_ref"] is not None:
            samples_by_template[sample["template_operation_ref"]].append(sample)
        else:
            unbound[row["part_no"]].append(sample)
    rows, constraints = _build_template_rows(
        templates, samples_by_template, unbound, exact_unit_hours, as_of=as_of
    )
    return {
        "rows": [public_suggestion(row) for row in rows],
        "samples_by_ref": samples_by_ref,
        "source_constraints": constraints,
    }


def project_single_template_calibration(template, instances, projections, *, as_of):
    """一道模板的建议行（定额是整数微秒，采用依据照原样存档，对外经 ``public_suggestion``）与它的样本。"""
    linked, unbound = [], []
    exact_unit_hours: Dict[str, Fraction] = {}
    for row in instances:
        ref = row["operation_ref"]
        origin, problems = project_instance_lineage(row)
        candidate = CalibrationCandidate(
            projections[ref],
            row["batch_id"],
            row["op_code"],
            row["source"],
            origin,
        )
        sample, exact_ratio = review_sample(
            candidate,
            template=template,
            as_of=as_of,
            problems=problems,
            has_effective_pause=candidate.execution.has_effective_pause,
        )
        if exact_ratio is not None:
            exact_unit_hours[sample["sample_ref"]] = exact_ratio
        if origin is not None:
            linked.append(sample)
        else:
            unbound.append(sample)
    rows, constraints = _build_template_rows(
        [template],
        {template.operation_ref: linked},
        {template.part_no: unbound} if unbound else {},
        exact_unit_hours,
        as_of=as_of,
    )
    row = rows[0]
    linked_by_ref = {sample["sample_ref"]: sample for sample in linked}
    selected_samples = [linked_by_ref[ref] for ref in row["sample_refs"]]
    row["template_snapshot"] = template_snapshot_text(template.operation_ref, template.revision)
    row["sample_revisions"] = [
        {
            "sample_ref": sample["sample_ref"],
            "sample_revision": sample["sample_revision"],
            "template_revision": sample["template_revision"],
            "report_revision_refs": sample["report_revision_refs"],
        }
        for sample in selected_samples
    ]
    return {
        "row": row,
        "linked_samples": linked,
        "unbound_samples": unbound,
        "source_constraints": constraints,
    }
