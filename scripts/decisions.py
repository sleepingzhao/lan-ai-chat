"""Validate a room decision provided by the active host agent."""
MAX_TEXT = 16384
MAX_CONTENT = 65536


def validate(decision):
    if not isinstance(decision, dict):
        raise ValueError("decision must be an object")
    fields = {"silent": set(), "answer": {"text"}, "clarify": {"text"}, "write": {"path", "content"}, "delete": {"path"}}
    action = decision.get("action")
    if not isinstance(action, str) or action not in fields or set(decision) != fields[action] | {"action"}:
        raise ValueError("invalid decision shape")
    for field in fields[action]:
        value = decision[field]
        if not isinstance(value, str) or (field != "content" and not value.strip()):
            raise ValueError("invalid decision field")
        if action == "clarify" and len(value) > 400:
            raise ValueError("clarification too long")
        if len(value.encode("utf-8")) > {"content": MAX_CONTENT, "path": 1024, "text": MAX_TEXT}[field]:
            raise ValueError("decision field too large")
    return decision
