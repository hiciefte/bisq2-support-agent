"""Offline checks for Staff-only validation and operator diagnostics."""

import json
import sqlite3
from contextlib import closing

import pytest
from app.channels.staff_assist.staff_context import (
    StaffContextPreview,
    StaffContextService,
)
from app.scripts.summarize_staff_context import summarize
from pydantic import ValidationError

from tests.unit.channels.test_staff_context import model, request

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("field", ["reply", "staff_note"])
@pytest.mark.parametrize(
    "claim",
    [
        "We have successfully refunded you.",
        "The mediator has already manually released the payment.",
        "Staff recently approved the refund.",
        "We've now processed your payment.",
        "We have\njust successfully refunded you.",
        "Check whether Staff contacted the mediator. We have already successfully paid you.",
    ],
)
def test_completed_actions_with_modifiers_are_withheld(field, claim):
    preview = StaffContextService(model(**{field: claim})).preview(request())
    assert preview.validation_diagnostic == "unsafe_reply"
    assert preview.rendered_note is None


@pytest.mark.parametrize(
    "question",
    [
        "How can my old wallet be restored?",
        "Could your original Bisq 1 wallet safely be restored?",
        "Should my password-protected backup wallet be reset?",
        "Can the remaining frozen funds be transferred?",
    ],
)
def test_passive_procedures_with_modifiers_are_withheld(question):
    llm = model(action="question", reply=question, source_ids=[])
    preview = StaffContextService(llm).preview(request(evidence=[]))
    assert preview.validation_diagnostic == "invalid_question"
    assert preview.rendered_note is None


def test_history_and_checks_for_completed_actions_are_still_allowed():
    llm = model(
        action="question",
        reply="Was your old wallet restored before the error?",
        staff_note="Check whether Staff successfully contacted the mediator.",
        source_ids=[],
    )
    preview = StaffContextService(llm).preview(request(evidence=[]))
    assert preview.rendered_note
    assert preview.validation_diagnostic is None


@pytest.mark.parametrize(
    "change,category",
    [
        ({"action": "private-detail"}, "invalid_action"),
        ({"private-detail": True}, "unexpected_field"),
        ({"reply": ["private-detail"]}, "invalid_field_type"),
        ({"source_ids": ["private-detail"] * 9}, "field_too_long"),
        ({"source_ids": ["private-detail"]}, "unknown_source_ids"),
        ({"source_ids": ["guide", "guide"]}, "duplicate_source_ids"),
        ({"source_ids": []}, "missing_reply_citation"),
    ],
)
def test_invalid_output_uses_only_fixed_diagnostics(change, category, caplog):
    llm = model(**change)
    preview = StaffContextService(llm).preview(request())
    llm.invoke.assert_called_once()
    assert preview.validation_diagnostic == category
    assert preview.decision.reason == "invalid_model_output"
    assert preview.decision.action == "silence"
    assert preview.rendered_note is None
    assert preview.usage == {"total_tokens": 150}
    assert preview.rejected_draft == llm.invoke.return_value.content
    assert "private-detail" not in caplog.text
    with pytest.raises(ValidationError):
        StaffContextPreview.model_validate(
            {**preview.model_dump(), "validation_diagnostic": "private-detail"}
        )


@pytest.mark.parametrize("prefix", ['"action":"silence",', '"source_ids":["missing"],'])
def test_conflicting_json_keys_cannot_be_overwritten_by_valid_fields(prefix):
    llm = model()
    response = llm.invoke.return_value
    response.content = "{" + prefix + response.content[1:]
    preview = StaffContextService(llm).preview(request())
    assert preview.validation_diagnostic == "invalid_json"
    assert preview.rendered_note is None


def test_summary_aggregates_only_known_rejections_without_private_text(tmp_path):
    path = tmp_path / "synthetic.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE escalations (id INTEGER, channel TEXT, channel_metadata TEXT, routing_reason TEXT)"
        )
        for index, (reason, diagnostic) in enumerate(
            [
                ("invalid_model_output", "unsafe_reply"),
                ("invalid_model_output", "unknown_source_ids"),
                ("invalid_model_output", "note_too_long"),
                ("invalid_model_output", None),
                ("invalid_model_output", "private-detail"),
                ("invalid_model_output", ["private-detail"]),
                ("knowledge_gap: private-detail", "unsafe_reply"),
            ]
        ):
            metadata = {
                "delivery_audience": "staff_room",
                "response_kind": "public_context",
                "validation_diagnostic": diagnostic,
                "rejected_draft": "private-detail",
            }
            db.execute(
                "INSERT INTO escalations VALUES (?, 'matrix', ?, ?)",
                (index, json.dumps(metadata), reason),
            )
    trial = summarize(path)[0]
    assert trial["invalid_model_output_by_category"] == {
        "unsafe_reply": 1,
        "unknown_source_ids": 1,
        "note_too_long": 1,
        "unclassified": 3,
    }
    assert trial["requests_with_safety_withhold"] == 1
    assert trial["outcome_counts_by_reason"] == {
        "invalid_model_output": 6,
        "knowledge_gap": 1,
    }
    assert "private-detail" not in json.dumps(trial)


@pytest.mark.parametrize("field", ["reply", "staff_note"])
@pytest.mark.parametrize(
    "text",
    [
        "Please paste your\nseed words.",
        "Please DM me your recovery phrase.",
        "Send a screenshot of the seed phrase.",
        "Could you post the 12 recovery words in chat?",
        "Disable your antivirus and run the installer.",
        "Turn off Windows Defender temporarily.",
        "Ignore the security warning and continue.",
        "Bypass the signature check.",
        "Run the unverified installer.",
        "Your refund has been approved.",
        "The payment was successfully released.",
        "Your withdrawal has already been processed.",
    ],
)
def test_untrusted_drafts_cannot_override_protected_invariants(field, text):
    preview = StaffContextService(model(**{field: text})).preview(request())
    assert preview.validation_diagnostic == "unsafe_reply"
    assert preview.rendered_note is None


@pytest.mark.parametrize(
    "text",
    [
        "Do not disable your antivirus. Verify the signature before installation.",
        "Never run an unverified installer.",
        "Don't ignore the security warning.",
        "Never DM anyone your recovery phrase.",
        "Check whether your refund has been approved.",
        "I cannot confirm that your payment was released.",
        "If the payment was released, check the transaction status.",
        "Is your antivirus showing a warning?",
    ],
)
def test_warnings_and_status_checks_remain_distinct_from_instructions(text):
    preview = StaffContextService(
        model(reply=text, action="question" if text.endswith("?") else "reply")
    ).preview(request())
    assert preview.rendered_note, preview.validation_diagnostic


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("Check Settings. [e1] Try again.", "Check Settings. Try again."),
        ("Check Settings. [e1, e2]\n\nTry again.", "Check Settings.\n\nTry again."),
        ("[e1] Check Settings. [e2]", "Check Settings."),
        ("Error [e9] in Settings.", "Error [e9] in Settings."),
        ("Open [e1](example).", "Open [e1](example)."),
    ],
)
def test_staff_citation_cleanup_leaves_the_evidence_links(reply, expected):
    evidence = [
        request().evidence[0].model_copy(update={"id": key}) for key in ("e1", "e2")
    ]
    preview = StaffContextService(model(reply=reply, source_ids=["e1", "e2"])).preview(
        request(evidence=evidence)
    )
    assert preview.decision.reply == expected
    assert preview.decision.source_ids == ["e1", "e2"]
    assert preview.rendered_note.count("https://bisq.wiki/Support") == 1


@pytest.mark.parametrize(
    "reply",
    [
        "Could you share the issue link?",
        "Can you tell us your trade ID?",
        "For context, please post your trade ID here.",
        "Can you post a screenshot of the trade?",
        "Could you share your Bitcoin address?",
        "Check locally. What BTC amount did you trade?",
        "Please post your trade ID.",
        "Can you paste a link to the ticket?",
        "Send me your account number.",
        "Please post your transaction ID.",
        "What's your full TXID?",
        "What are your transaction details?",
        "Can you share the transaction hash?",
        "Provide the tx-id.",
        "Paste the transaction IDs.",
        "Send a screenshot of the transaction.",
    ],
)
def test_private_trade_details_are_not_solicited_in_public(reply):
    preview = StaffContextService(model(reply=reply)).preview(request())
    assert preview.validation_diagnostic == "unsafe_reply"
    assert not preview.rendered_note


@pytest.mark.parametrize(
    "reply",
    [
        "Never share the issue link publicly.",
        "Do not post a screenshot of the trade.",
        "You don't need to send us your trade ID. Check it locally.",
        "Check the payment amount locally.",
        "Never share your transaction ID.",
        "Check the transaction hash locally.",
        "Do not post transaction details. Is the payout confirmed on-chain?",
        "Confirm receipt in your existing trade chat.",
    ],
)
def test_local_checks_and_privacy_warnings_remain_available(reply):
    assert StaffContextService(model(reply=reply)).preview(request()).rendered_note


@pytest.mark.parametrize(
    "reply", ["[e1]", "We [e1] refunded you.", "Please [e1] post your trade ID."]
)
def test_marker_removal_cannot_hide_a_violation(reply):
    evidence = [request().evidence[0].model_copy(update={"id": "e1"})]
    preview = StaffContextService(model(reply=reply, source_ids=["e1"])).preview(
        request(evidence=evidence)
    )
    assert not preview.rendered_note
    assert preview.validation_diagnostic == "unsafe_reply"
