"""Finite Staff validation codes shared with the offline report (stdlib only)."""

from typing import Literal, get_args

StaffValidationDiagnostic = Literal[
    "invalid_response",
    "invalid_json",
    "invalid_schema",
    "missing_field",
    "unexpected_field",
    "invalid_action",
    "field_too_long",
    "invalid_field_type",
    "duplicate_source_ids",
    "unknown_source_ids",
    "inapplicable_source",
    "invalid_silence",
    "missing_reply_or_staff_note",
    "unsafe_reply",
    "invalid_question",
    "missing_reply_citation",
    "rendering_failed",
    "rendered_draft_too_long",
]

# Older Staff trials used the public preview schema. Keep historical failures
# distinguishable without importing application services into the offline CLI.
_KNOWN_CODES = frozenset(get_args(StaffValidationDiagnostic)) | {
    "unknown_or_duplicate_sources",
    "empty_note",
    "note_too_long",
    "non_plain_note",
    "missing_note_citation",
    "invalid_clarification",
    "validation_failed",
}


def staff_validation_category(value: object) -> str:
    """Never use a model-controlled field name, exception or ID as a label."""
    if isinstance(value, str) and value in _KNOWN_CODES:
        return value
    return "unclassified"
