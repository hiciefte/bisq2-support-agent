"""A private handoff needs both the current request and supporting passages."""

from unittest.mock import Mock

import pytest
from app.channels.staff_assist.public_context import PublicEvidence, StaffEvidence
from app.channels.staff_assist.staff_context import (
    StaffContextRequest,
    StaffContextService,
)
from app.channels.staff_assist.trade_handoff import trade_handoff

pytestmark = pytest.mark.unit

ACCESS = (
    "I use Bisq 1. I cannot access my dispute chat after a crash. "
    "How do I contact my mediator?"
)
BLOCK = (
    "I use Bisq 1. I paid. My installer was quarantined. "
    "How can I check my open trade?"
)
CONTACT = PublicEvidence(
    id="route",
    title="Mediator contact",
    url="https://bisq.wiki/wiki/finding-your-mediator/",
    content=(
        "If the issue needs urgent attention, you can get in touch with them on the "
        "Matrix bisq.chat group. Matrix handles are in the headline for the #support channel."
    ),
)
INSTALL = StaffEvidence(
    id="installer",
    title="Installation",
    kind="llm_wiki",
    content=(
        "Preserve a complete backup of active-trade state. Use the official download page "
        "and the matching detached signature."
    ),
    provenance={"page_id": "bisq-installation-update-signatures"},
)


@pytest.mark.parametrize(
    ("question", "ids"), [(ACCESS, ["route"]), (BLOCK, ["installer", "route"])]
)
def test_review_only_draft_uses_only_verified_sources(question, ids):
    llm = Mock()
    result = StaffContextService(llm).preview(
        StaffContextRequest(question=question, evidence=[CONTACT, INSTALL])
    )
    llm.invoke.assert_not_called()
    assert not result.model_called and result.validation_diagnostic is None
    assert result.decision.action == "reply" and result.decision.source_ids == ids
    assert "Matrix #support" in result.decision.reply
    assert "private" in result.decision.reply
    if question == BLOCK:
        assert (
            "signature" in result.decision.reply and "backup" in result.decision.reply
        )
    else:
        assert "assigned mediator" in result.decision.reply


@pytest.mark.parametrize(
    "text",
    [
        BLOCK.replace("was quarantined", "was not quarantined"),
        BLOCK.replace("was quarantined", "was never blocked"),
        BLOCK.replace("I paid", "I might pay"),
        BLOCK.replace("I paid", "I have not paid"),
        BLOCK.replace("I paid", "I paid last year"),
        BLOCK.replace("I paid", "I paid but the issue is resolved"),
        BLOCK.replace("I use Bisq 1", "Someone else uses Bisq 1"),
        BLOCK.replace("I use Bisq 1", "I use Bisq 2"),
        BLOCK + " I also use Bisq Easy.",
        ACCESS + " A scammer asked for a private key.",
        ACCESS + " What about the seed phrase?",
        ACCESS + " The issue is fixed.",
        "I use Bisq 1. I cannot access my trade history. How do I contact a mediator for a future trade?",
        "I use Bisq 1. I cannot reach Bisq. How do I contact a mediator?",
        ACCESS.replace("cannot", "can"),
        ACCESS.replace("cannot", "might not"),
        "Another user wrote: " + ACCESS,
        "> " + BLOCK,
        "If " + BLOCK,
        "'" + ACCESS + "'",
        "“" + ACCESS + "”",
    ],
)
def test_incomplete_ambiguous_or_resolved_context_keeps_standard_handling(text):
    assert trade_handoff(text, [CONTACT, INSTALL]) is None


def test_access_lost_is_distinct_from_recovery():
    assert (
        trade_handoff(ACCESS.replace("cannot", "can no longer"), [CONTACT]) is not None
    )
    assert trade_handoff(ACCESS + " I no longer need help.", [CONTACT]) is None


@pytest.mark.parametrize(
    "sources",
    [
        [],
        [INSTALL],
        [CONTACT],
        [CONTACT.model_copy(update={"content": "Use the in-app trade chat."}), INSTALL],
        [CONTACT.model_copy(update={"url": "https://bisq.wiki/wiki/other/"}), INSTALL],
        [CONTACT, INSTALL.model_copy(update={"content": "Download the application."})],
        [CONTACT, INSTALL.model_copy(update={"provenance": {}})],
    ],
)
def test_title_alone_cannot_authorize_instructions(sources):
    assert trade_handoff(BLOCK, sources) is None
