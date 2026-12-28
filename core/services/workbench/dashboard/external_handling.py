"""External disposition handling on the unified dashboard ledger."""

from core.shared.strict_json import clone_json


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


def _observation(ref, captured, gap, scoped_source, supplier_name):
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
        source_revision = {
            "latest_fact_ref": captured["latest"]["fact_ref"],
            "identity": scoped_source["identity"],
            "operations": scoped_source["revisions"]["operations"],
            "supplier_name": supplier_name,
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
    if gap_row is None:
        registered = entry["registered"]
        scoped = registered.scoped_source()
        supplier_name = registered.supplier["row"]["name"]
    else:
        scoped = None
        supplier_name = None
    return dict(_observation(outsourcing_ref, entry, gap_row, scoped, supplier_name), item_ref=item_ref)
