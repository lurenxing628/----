"""Public graph primitives; SQL keys stay inside the graph's private index."""

import json

from core.shared.strict_json import canonical_json

from .overview_facts import plain

KINDS = {
    "part": "part",
    "route": "part",
    "opType": "op_type",
    "equipment": "machine",
    "personnel": "operator",
    "material": "material",
    "supplier": "supplier",
    "calendar": "calendar",
}


def text(value):
    value = plain(value)
    if value is None:
        return "未填写"
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
    return str(value)


class MasterOverviewGraph:
    def __init__(self, facts):
        self.facts = facts
        self.entities, self.by_key, self.edges = [], {}, set()
        self._issue_index, self._link_keys = {}, set()

    def add(self, domain, key, code, label, *, category=None):
        ref = self.facts.ref(KINDS[domain], key)
        context = {"source": "production", "kind": KINDS[domain], "entity_ref": ref}
        if category is not None:
            context["category"] = "internal" if category == "both" else category
        if domain == "calendar":
            context = {"source": "production", "kind": "calendar", "month": text(code)[:7], "date": text(code)}
        entity = {
            "key": domain + ":" + ref,
            "ref": ref,
            "domain": domain,
            "business_code": text(code),
            "label": "" if label is None else text(label),
            "fields": [],
            "issues": [],
            "relations": [],
            "checks_complete": True,
            "inactive": False,
            "target": {"view": "process", "context": context},
        }
        self.entities.append(entity)
        self.by_key[(domain, key)] = entity
        return entity

    def field(self, entity, label, value, source, *, valid=None, required=True):
        filled = value is not None and value != ""
        state = "known" if filled else "missing"
        if valid is False and filled:
            state = "invalid"
        entity["fields"].append(
            {
                "label": label,
                "value": plain(value),
                "source": source,
                "state": state,
                "checked": required,
                "filled": filled and valid is not False,
            }
        )

    def issue(
        self,
        entity,
        rule,
        title,
        evidence,
        *,
        action="核对原始资料",
        stage=None,
        operation_ref=None,
        group_ref=None,
        related_ref=None,
    ):
        context = dict(entity["target"]["context"])
        if stage:
            context["stage"] = stage
        if operation_ref:
            context["template_operation_ref"] = operation_ref
        if group_ref:
            context["template_external_group_ref"] = group_ref
        signature = (entity["key"], rule, operation_ref, group_ref, related_ref)
        existing = self._issue_index.get(signature)
        if existing is not None:
            return existing
        ref = canonical_json(signature)
        item = {
            "key": "issue:" + ref,
            "issue_ref": ref,
            "entity_ref": entity["ref"],
            "domain": entity["domain"],
            "business_code": entity["business_code"],
            "label": entity["label"],
            "rule": rule,
            "title": title,
            "evidence": evidence,
            "action": action,
            "status": "attention",
            "target": {"view": "process", "context": context},
        }
        entity["issues"].append(item)
        self._issue_index[signature] = item
        return item

    def unknown(self, entity, label, source):
        entity["checks_complete"] = False
        entity["fields"].append(
            {"label": label, "value": None, "source": source, "state": "unknown", "checked": False, "filled": False}
        )

    def link(self, entity, other, label, source, reverse=None):
        marker = (entity["key"], other["key"], label)
        if marker in self._link_keys:
            return
        self._link_keys.add(marker)
        self.edges.add(tuple(sorted((entity["key"], other["key"]))))
        entity["relations"].append(
            {
                "key": other["key"],
                "ref": other["ref"],
                "domain": other["domain"],
                "business_code": other["business_code"],
                "label": other["label"],
                "relation": label,
                "source": source,
                "target": other["target"],
            }
        )
        if reverse:
            self.link(other, entity, reverse, source)

    def related(self, entity, domain, key, label, source, reverse, *, required=False, operation_ref=None, stage=None):
        if key is None:
            if required:
                self.issue(
                    entity,
                    source + ".unbound",
                    label + "未选",
                    "尚未设置关联，请选择对应记录。",
                    operation_ref=operation_ref,
                    stage=stage,
                )
            return
        self.link(entity, self.by_key[(domain, key)], label, source, reverse)

    def finalize(self):
        for entity in self.entities:
            if entity["target"].get("unavailable_reason"):
                for item in entity["issues"]:
                    item["target"]["unavailable_reason"] = entity["target"]["unavailable_reason"]
            checks = [row for row in entity["fields"] if row["checked"]]
            entity.update(
                filled_fields=sum(row["filled"] for row in checks),
                checked_fields=len(checks),
                issue_count=len(entity["issues"]),
                relation_count=len(entity["relations"]),
            )
            entity["status"] = (
                "inactive"
                if entity.pop("inactive")
                else "attention"
                if entity["issues"]
                else "checked"
                if entity["checks_complete"]
                else "unknown"
            )
            entity["summary"] = (
                (
                    entity["issues"][0]["title"]
                    + (" 等 {} 项".format(len(entity["issues"])) if len(entity["issues"]) > 1 else "")
                )
                if entity["issues"]
                else "暂无待维护项。"
                if entity["checks_complete"]
                else "部分检查尚未完成，请核对资料项。"
            )
        return self.entities
