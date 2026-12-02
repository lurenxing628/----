"""Current-day material projection; dated arrivals never require a write-on-read."""


def _public(amount):
    return None if amount is None else float(amount)


def project_batch_material_view(batch, availability, by_material, diagnosis):
    requirements = [
        {
            "material_ref": mat["ref"],
            "business_code": row["material_id"],
            "label": mat["name"],
            "unit": mat["unit"],
            "required_quantity": float(item["required"]),
            "available_quantity": _public(item["available"]),
            "ready_status": item["status"],
        }
        for row in availability.requirements[batch["batch_id"]]
        for item in (diagnosis["requirements"][row["id"]],)
        for mat in (by_material[row["material_id"]],)
    ]
    return diagnosis["status"], requirements
