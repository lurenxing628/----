"""Service-side rulings over dashboard storage facts; the repository only reads and writes rows."""

from core.models.content import read_stored_json
from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.pagination import page_count


def read_stored(repo):
    """Decode every stored handling state's lightweight fields (full origin_json is loaded per page on demand)."""
    result = {}
    for row in repo.stored_rows():
        row["handling"] = read_stored_json(row.pop("handling_json"), dict)
        result[row["item_ref"]] = row
    return result


def read_history(repo, item_ref, number, size, *, total):
    pages = page_count(total, size)
    if number > pages:
        raise WorkbenchCommandRejected("invalid_input", "历史页码超过范围。", 400)
    rows = repo.history_rows(item_ref, size, (number - 1) * size) if total else ()
    public = []
    for row in rows:
        before, after = read_stored_json(row["before_json"], dict), read_stored_json(row["after_json"], dict)
        source = read_stored_json(row["source_json"], dict)
        public.append(
            {
                "history_ref": row["history_ref"],
                "sequence": row["sequence"],
                "action": row["action"],
                "before": before,
                "after": after,
                "reason": row["reason"],
                "local_operator": row["local_operator"],
                "recorded_at": row["recorded_at"],
                "receipt_ref": row["receipt_ref"],
                "source_snapshot": {
                    "snapshot_ref": row["history_ref"],
                    "as_of": row["recorded_at"],
                    "time_basis": "factory_local",
                    "source": source,
                },
            }
        )
    return {
        "items": public,
        "page": {
            "number": number,
            "size": size,
            "total": total,
            "pages": pages,
            "sort": [{"field": "sequence", "direction": "desc"}],
        },
    }
