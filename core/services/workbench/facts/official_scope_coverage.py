"""One operation coverage rule for adoption and archived resource pressure."""


def official_scope_coverage(official_operations, candidate_operations):
    """Compare operation identities supplied in the caller's identity system."""
    official, candidate = set(official_operations), set(candidate_operations)
    if official <= candidate:
        return {"covers_official_scope": True, "official_operation_count": len(official),
                "covered_official_operation_count": len(official), "missing_official_operations": []}
    missing = sorted(official - candidate)
    return {"covers_official_scope": False, "official_operation_count": len(official),
            "covered_official_operation_count": len(official) - len(missing), "missing_official_operations": missing}
