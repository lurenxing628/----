"""Additional read-only facts for material batch preflight and complete exports."""

from __future__ import annotations

import json

from .base_repo import BaseRepository


class WorkbenchMaterialFileRepository(BaseRepository):
    def _capture_requirements(self, materials):
        requirements = {}
        if materials:
            for row in self.fetchall(
                "SELECT * FROM BatchMaterials WHERE material_id IN (SELECT value FROM json_each(?)) ORDER BY id",
                (json.dumps(list(materials)),),
            ):
                requirements.setdefault(row["material_id"], []).append(row)
        for code, row in materials.items():
            row["requirement_count"] = len(requirements.get(code, ()))
        return requirements

    def capture_by_codes(self, codes):
        """Capture current active material rows, requirements, and identity history for missing import codes."""
        requested_codes = list(codes)
        materials = {}
        histories = {}
        if requested_codes:
            for row in self.fetchall(
                "SELECT m.*, r.ref, r.revision FROM Materials AS m CROSS JOIN WorkbenchEntityRefs AS r "
                "ON r.kind='material' AND r.entity_key=m.material_id AND r.active=1 "
                "WHERE m.material_id IN (SELECT value FROM json_each(?))",
                (json.dumps(requested_codes),),
            ):
                materials[row["material_id"]] = row
            missing = [code for code in requested_codes if code not in materials]
            if missing:
                for row in self.fetchall(
                    "SELECT ref, entity_key, revision, active FROM WorkbenchEntityRefs WHERE kind='material' "
                    "AND entity_key IN (SELECT value FROM json_each(?)) ORDER BY entity_key, ref",
                    (json.dumps(missing),),
                ):
                    histories.setdefault(row["entity_key"], []).append(
                        {key: row[key] for key in ("ref", "revision", "active")}
                    )
        requirements = self._capture_requirements(materials)
        return {
            "materials": materials,
            "identity_history": histories,
            "requirements": requirements,
        }

    def capture_by_refs(self, refs):
        """Capture active material rows and requirements for bulk delete."""
        materials = {}
        if refs:
            for row in self.fetchall(
                "SELECT m.*, r.ref, r.revision "
                "FROM json_each(?) AS j "
                "CROSS JOIN WorkbenchEntityRefs AS r "
                "ON r.ref = j.value AND r.kind = 'material' AND r.active = 1 "
                "CROSS JOIN Materials AS m ON m.material_id = r.entity_key",
                (json.dumps(list(refs)),),
            ):
                materials[row["material_id"]] = row
        requirements = self._capture_requirements(materials)
        return {
            "materials": materials,
            "requirements": requirements,
        }
