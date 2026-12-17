"""Offline checks for Staff evidence boundaries and mixed reply rendering."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.channels.staff_assist.evidence_applicability import (
    source_applicability,
    staff_requester_product,
    staff_requester_version,
)
from app.channels.staff_assist.public_context import PublicEvidence
from app.channels.staff_assist.staff_context import (
    StaffContextRequest,
    StaffContextService,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("text", "product"),
    [
        ("I received an email about a bug in Bisq 2.", None),
        ("We opened a link to a guide on Bisq Easy.", None),
        ("I sent a message about a payment on Bisq 1.", None),
        ("I tried to accept a new offer in Bisq 1.", "bisq1"),
        ("I received a payment in Bisq 2.", "bisq2"),
        ("I sent a bank transfer to buy bitcoin on Bisq 1.", "bisq1"),
        ("How do I find my trades in Bisq 1?", "bisq1"),
    ],
)
def test_product_scope_needs_a_direct_action_or_question(text, product):
    assert staff_requester_product(text) == product


@pytest.mark.parametrize(
    ("text", "version"),
    [
        ("I use Bisq 2, and my colleague updated to 2.3.4.", None),
        ("I use Bisq 2 and a guide mentions version 2.3.4.", None),
        ("I use Bisq 2 version 2.3.5, and my colleague updated to 2.3.4.", "2.3.5"),
        ("I updated to 2.3.4 and I installed version 2.3.5.", None),
        ("I updated to 2.3.4.", "2.3.4"),
        ("I installed Bisq 2 v2.3.4.", "2.3.4"),
    ],
)
def test_only_versions_attached_to_the_requester_count(text, version):
    assert staff_requester_version(text) == version


def guide(content):
    return PublicEvidence(
        id="g1",
        title="Bisq 2 guide",
        url="https://bisq.wiki/Troubleshooting",
        content=content,
    )


@pytest.mark.parametrize(
    ("content", "eligible"),
    [
        ("Step A is not applicable to Bisq 2. Use step B instead.", True),
        ("This guide is not applicable to Bisq 2.", False),
        ("Scope: Not for Bisq Easy.", False),
        ("Note: Not for Bisq 2.", False),
        ("The following instructions are not applicable to Bisq 2.", False),
        ("This guide is for Bisq 1 only. It does not apply to Bisq 2.", False),
        ("Step 2 does not apply to Bisq 2. Try step 3 instead.", True),
        ("This step is not for Bisq 2. Use the alternative.", True),
        ("Step A is not for Bisq 2. Note: Not for Bisq 2.", False),
        ("Overview. This procedure does not apply to Bisq 2.", False),
    ],
)
def test_distinguish_local_and_guide_wide_exclusions(content, eligible):
    result = source_applicability(guide(content), product="bisq2")
    assert result["eligible_for_reply"] is eligible


def test_excluded_procedure_cannot_reach_prompt_or_supply_a_citation():
    evidence = guide("Note: Not for Bisq 2. Use a legacy procedure.").model_copy(
        update={"title": "General guide"}
    )
    model = Mock()
    model.invoke.return_value = SimpleNamespace(
        content=json.dumps(
            dict(
                action="reply",
                reply="Use the legacy procedure.",
                staff_note="Based on the guide.",
                source_ids=["g1"],
                reason="Test",
            )
        )
    )
    result = StaffContextService(model).preview(
        StaffContextRequest(
            question="I use Bisq 2. How do I connect?", evidence=[evidence]
        )
    )
    payload = json.loads(model.invoke.call_args.args[0])
    assert payload["evidence"] == []
    assert result.validation_diagnostic == "inapplicable_source"
    assert result.rendered_note is None


def test_conditional_step_and_single_followup_share_a_cited_reply():
    evidence = guide("On Windows, use the taskbar menu to restore a hidden window.")
    reply = (
        "If you use Windows, try Restore on the taskbar menu. Which OS are you using?"
    )
    model = Mock()
    model.invoke.return_value = SimpleNamespace(
        content=json.dumps(
            dict(
                action="reply",
                reply=reply,
                staff_note="OS unknown.",
                source_ids=["g1"],
                reason="Conditional step",
            )
        )
    )
    preview = StaffContextService(model).preview(
        StaffContextRequest(question="The window is hidden.", evidence=[evidence])
    )
    assert preview.decision.action == "reply"
    assert preview.decision.reply == reply
    assert preview.decision.source_ids == ["g1"]
    assert preview.requires_review
    assert preview.rendered_note
    assert (
        "Use action reply for advice including a follow-up question"
        in model.invoke.call_args.kwargs["system_content"]
    )
