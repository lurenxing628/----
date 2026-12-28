"""Current-day material projection; dated arrivals never require a write-on-read."""


def project_batch_material_view(batch, availability, by_material, diagnosis):
    requirements = []
    for row in availability.requirements[batch["batch_id"]]:
        item = diagnosis["requirements"][row["id"]]
        mat = by_material[row["material_id"]]
        required = item["required"]
        available = item["available"]
        requirements.append(
            {
                "material_ref": mat["ref"],
                "business_code": row["material_id"],
                "label": mat["name"],
                "unit": mat["unit"],
                "required_quantity": required.to_display_float(),
                "required_quantity_fraction": required.fraction_text(),
                "available_quantity": None if available is None else available.to_display_float(),
                "available_quantity_fraction": None if available is None else available.fraction_text(),
                "ready_status": item["status"],
            }
        )
    return diagnosis["status"], requirements
