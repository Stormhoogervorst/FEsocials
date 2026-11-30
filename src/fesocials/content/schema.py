from __future__ import annotations

# Het schema van een concept (sectie 5.5). `chart` is toegevoegd voor het grafiekformat:
# de datavraag en een beschrijving, nooit cijfers.
DRAFT_SCHEMA: dict = {
    "type": "object",
    "required": [
        "slot_date",
        "phase",
        "format",
        "author_persona",
        "hook",
        "post_text",
        "carousel_slides",
        "poll",
        "chart",
        "cta",
        "first_comment",
        "suggested_replies",
        "source_cluster_ids",
        "facts_used",
        "placeholders",
        "review",
    ],
    "properties": {
        "slot_date": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
        "phase": {"type": "string", "enum": ["discover", "trust", "buy"]},
        "format": {"type": "string", "enum": ["text", "carousel", "chart", "poll"]},
        "author_persona": {
            "type": "string",
            "enum": ["directie", "sales_partner", "techniek", "bedrijfspagina"],
        },
        "hook": {"type": "string", "minLength": 1},
        "post_text": {"type": "string", "minLength": 1},
        "carousel_slides": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["title", "text"],
                "properties": {"title": {"type": "string"}, "text": {"type": "string"}},
            },
        },
        "poll": {
            "type": ["object", "null"],
            "required": ["question", "options"],
            "properties": {
                "question": {"type": "string", "minLength": 1},
                "options": {
                    "type": "array",
                    "minItems": 2,
                    "maxItems": 4,
                    "items": {"type": "string", "minLength": 1},
                },
            },
        },
        "chart": {
            "type": ["object", "null"],
            "required": ["data_question", "description"],
            "properties": {
                "data_question": {"type": "string", "minLength": 1},
                "description": {"type": "string", "minLength": 1},
            },
        },
        "cta": {"type": ["string", "null"]},
        "first_comment": {"type": ["string", "null"]},
        "suggested_replies": {"type": "array", "items": {"type": "string"}},
        "source_cluster_ids": {"type": "array", "items": {"type": "string"}},
        "facts_used": {"type": "array", "items": {"type": "string"}},
        "placeholders": {"type": "array", "items": {"type": "string"}},
        "review": {
            "type": "object",
            "required": ["passed", "issues"],
            "properties": {
                "passed": {"type": "boolean"},
                "issues": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
}


def _kinds(spec: dict) -> list[str]:
    kind = spec.get("type")
    return list(kind) if isinstance(kind, list) else [kind] if kind else []


def _is(value: object, kind: str) -> bool:
    if kind == "object":
        return isinstance(value, dict)
    if kind == "array":
        return isinstance(value, list)
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "null":
        return value is None
    return True


def validate_schema(value: object, spec: dict = DRAFT_SCHEMA, path: str = "concept") -> list[str]:
    """Een kleine JSON-schemacontrole: type, required, enum, pattern, min/max, items, properties."""
    import re

    errors: list[str] = []
    kinds = _kinds(spec)
    if kinds and not any(_is(value, kind) for kind in kinds):
        return [f"{path}: verwacht {'/'.join(kinds)}"]
    if value is None:
        return errors
    if "enum" in spec and value not in spec["enum"]:
        errors.append(f"{path}: moet een van {spec['enum']} zijn")
    if isinstance(value, str):
        if len(value.strip()) < spec.get("minLength", 0):
            errors.append(f"{path}: is leeg")
        if "pattern" in spec and not re.match(spec["pattern"], value):
            errors.append(f"{path}: heeft niet het verwachte formaat")
    if isinstance(value, dict):
        for key in spec.get("required", []):
            if key not in value:
                errors.append(f"{path}.{key}: ontbreekt")
        for key, sub in spec.get("properties", {}).items():
            if key in value:
                errors.extend(validate_schema(value[key], sub, f"{path}.{key}"))
    if isinstance(value, list):
        if len(value) < spec.get("minItems", 0):
            errors.append(f"{path}: minstens {spec['minItems']} items")
        if "maxItems" in spec and len(value) > spec["maxItems"]:
            errors.append(f"{path}: hoogstens {spec['maxItems']} items")
        if "items" in spec:
            for index, item in enumerate(value):
                errors.extend(validate_schema(item, spec["items"], f"{path}[{index}]"))
    return errors
