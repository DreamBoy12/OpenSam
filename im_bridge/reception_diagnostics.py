"""Bounded failure metadata. No exception text, model values, or identifiers."""
from __future__ import annotations

from contextvars import ContextVar
from functools import wraps

from pydantic import ValidationError


_STAGE = ContextVar("reception_validation_stage", default="memory_state")
_STAGES = {"structured_response", "memory_state", "memory_update"}
_FIELDS = {"action", "reply", "questions", "memory_update", "facts", "text", "source_message_key",
    "kind", "category", "attachment_id", "supersedes", "pending_questions", "topic", "evidence",
    "candidates", "title", "goal_fact_ids", "selected_candidate_id", "id", "status", "topic_id",
    "schema_version", "conversation_id", "attachment_ids", "attachment_sources", "last_message_key",
    "summary_version", "requires_clarification", "overflow", "replaces", "fact_id",
    "superseded_by", "correction_message_key"}
_TYPES = {"missing", "extra_forbidden", "list_type", "dict_type", "string_type", "string_too_short",
    "string_too_long", "literal_error", "value_error", "too_long", "too_short", "model_type",
    "model_attributes_type", "int_type", "bool_type", "none_required", "union_tag_invalid",
    "union_tag_not_found", "finite_number", "greater_than_equal", "less_than_equal", "invariant"}
_REASONS = {"schema_invalid", "invalid_structure", "invalid_string", "invalid_identifier",
    "source_conversation", "source_text", "source_conflict", "current_source_missing",
    "fact_structure", "fact_source", "fact_fields", "fact_attachment_source", "fact_not_verbatim",
    "user_fact_attachment", "image_fact_category", "image_attachment_missing", "fact_id", "fact_replacement", "fact_status",
    "topic_structure", "topic_source", "candidate_structure", "candidate_source", "candidate_identity",
    "candidate_topic", "candidate_goals", "memory_capacity", "memory_identity", "memory_fields",
    "memory_collection", "duplicate_fact", "duplicate_candidate", "memory_attachment_source",
    "memory_attachment_map", "memory_questions", "memory_metadata", "candidate_selection",
    "control_evidence", "unexpected_topic", "topic_not_verbatim", "image_observed_source",
    "image_not_observed", "image_owner_missing", "correction_control", "correction_target"}


def validation_stage(stage):
    """Context-local stage markers; never change the wrapped decision or exception."""
    if stage not in _STAGES:
        raise ValueError("unknown validation stage")
    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            token = _STAGE.set(stage)
            try:
                return function(*args, **kwargs)
            finally:
                _STAGE.reset(token)
        return wrapped
    return decorate


def _location(path):
    if not isinstance(path, (list, tuple)):
        return []
    return [piece if ((type(piece) is str and piece in _FIELDS)
                     or (type(piece) is int and 0 <= piece <= 255))
            else "*" for piece in path[:8]]


def _field(kind, path):
    return {"loc": _location(path), "type": kind if type(kind) is str and kind in _TYPES else "other"}


def memory_failure(reason="invalid_structure", path=()):
    return {"version": 1, "stage": _STAGE.get(),
        "reason": reason if type(reason) is str and reason in _REASONS else "invalid_structure",
        "type": "MemoryValidationError", "fields": [_field("invariant", path)], "fields_truncated": False}


def schema_failure(error):
    """Only called after the caller verifies StructuredOutputValidationError."""
    diagnostic = {"version": 1, "stage": "structured_response", "reason": "schema_invalid",
        "type": "StructuredOutputValidationError", "fields": [], "fields_truncated": False}
    source = getattr(error, "source", None)
    cause = getattr(source, "__cause__", None)
    if isinstance(cause, ValidationError):
        # Do not serialize input/context/msg/url, including arbitrary extra keys.
        failures = cause.errors(include_input=False, include_context=False, include_url=False)
        diagnostic["fields"] = [_field(item.get("type"), item.get("loc")) for item in failures[:8]]
        diagnostic["fields_truncated"] = len(failures) > 8 or any(
            isinstance(item.get("loc"), (list, tuple)) and len(item["loc"]) > 8 for item in failures[:8])
    return diagnostic


def response_shape(args, *, engineering_attempted=False):
    """Only enums, counts, and booleans. Never return unknown values or key names."""
    args = args if type(args) is dict else {}
    action, reply, questions = args.get("action"), args.get("reply"), args.get("questions")
    question_type = {list: "array", str: "string", dict: "object", int: "number", float: "number",
                     bool: "boolean", type(None): "null"}.get(type(questions), "other")
    return {"action": action if type(action) is str and action in {"answered", "awaiting_user"} else "other",
        "reply_chars": min(len(reply), 100000) if type(reply) is str else None,
        "questions_type": question_type,
        "item_count": min(len(questions), 100000) if type(questions) is list else None,
        "engineering_attempted": engineering_attempted is True}
