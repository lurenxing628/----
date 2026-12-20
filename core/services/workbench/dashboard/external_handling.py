"""External disposition handling on the unified dashboard ledger."""

from core.models.workbench_dashboard import bounded
from core.shared.strict_json import clone_json
from data.repositories.workbench_dashboard_repo import WorkbenchDashboardRepository

from .policy import mapped_anchors


def _source(header):
    return {
        **clone_json(header["origin"]),
        "kind": "outsourcing_receipt",
        "target_kind": header["target_kind"],
        "outsourcing_ref": header["outsourcing_ref"],
        "time_basis": "factory_local",
        "tracking_basis": "manual_receipt_facts",
    }


def _navigation(ref, current):
    return [
        {
            "view": "outsourcing",
            "context": {"outsourcing_ref": ref} if current else {},
            "enabled": current,
            "reason": None if current else "外协来源暂时无法核对，请刷新重试。",
        }
    ]


def _observation(ref, captured, gap, scoped_source):
    header = captured["header"]
    source = _source(header)
    risk = dict(captured["risk"])
    if gap:
        source_revision = {
            "latest_fact_ref": captured["latest"]["fact_ref"],
            "target": header["target"],
            "gap_code": gap["code"],
        }
        current = False
    else:
        current = True
        source["receipt"] = clone_json(captured["receipt"])
        # Source identities and revisions already express this receipt's dependencies.
        source_revision = {
            "latest_fact_ref": captured["latest"]["fact_ref"],
            **scoped_source,
        }
    label = header["origin"]["batch"]["business_code"]
    operations = " / ".join(row["business_code"] for row in header["origin"]["operations"])
    return {
        "category": "external",
        "anchor_ref": ref,
        "subject": label + " · " + operations,
        "source": source,
        "risk": risk,
        "_guard": {"source_revision": source_revision},
        "navigation": _navigation(ref, current),
        "source_state": "current" if current else "not_currently_evaluated",
    }


def handling_counts(rows):
    """One category's handling counts over its stored dashboard items."""
    return {"handling_count": len(rows), "closed_count": sum(row["handling"]["status"] == "closed" for row in rows)}


def project_external_item(item_ref, outsourcing_ref, entry, saved):
    gap_row = entry["source_gap"]
    # 没有缺口的登记就是这次核对过来源的当前登记。
    awaiting = gap_row is None and entry["receipt"]["awaiting_return"]
    if not (awaiting or saved):
        return None
    scoped = None if gap_row is not None else entry["registered"].scoped_source()
    return dict(_observation(outsourcing_ref, entry, gap_row, scoped), item_ref=item_ref)


def external_identities(repo, receipts, stored_by_anchor):
    """Resolve full 5-column identities for list-eligible external receipts.

    Stored items reuse their already-loaded 5-column identity from ``stored_by_anchor``; only unhandled
    receipts currently awaiting return are batch-queried from ``WorkbenchDashboardItems``."""
    identities = {}
    missing_refs = []
    for ref, entry in receipts.items():
        saved_ident = stored_by_anchor.get(("external", ref))
        if saved_ident is not None:
            identities[ref] = saved_ident
        elif entry["source_gap"] is None and entry["receipt"]["awaiting_return"]:
            missing_refs.append(ref)
    if missing_refs:
        identities.update(mapped_anchors(repo.mappings("external", missing_refs), missing_refs))
    return identities


class DashboardExternalHandling:
    def __init__(self, conn):
        self.repo = WorkbenchDashboardRepository(conn)

    def read(self, receipts, stored, stored_by_anchor):
        """The receipts' handled observations and the external category's handling counts."""
        mappings = external_identities(self.repo, receipts, stored_by_anchor)
        observations = []
        for ref, mapped in mappings.items():
            saved = stored.get(mapped["item_ref"])
            projected = project_external_item(mapped["item_ref"], ref, receipts[ref], saved)
            if projected is not None:
                observations.append((projected, saved, mapped))
        handling = handling_counts([row for row in stored.values() if row["category"] == "external"])
        return bounded(observations), handling
