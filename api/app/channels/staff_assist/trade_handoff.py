"""Private, source-bound next steps for disrupted access to a Bisq 1 trade."""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.channels.staff_assist.evidence_applicability import staff_requester_product
from app.channels.staff_assist.public_context import ContextEvidence


@dataclass(frozen=True)
class TradeHandoff:
    reply: str
    staff_note: str
    source_ids: tuple[str, ...]


def _urgent_contact(source: ContextEvidence) -> bool:
    # A title, a mention of Matrix or a guide to in-app menus isn't enough.
    # Require the published exception for urgent issues in the selected passage.
    text = " ".join(source.content.casefold().split())
    return (
        source.kind == "wiki"
        and source.url == "https://bisq.wiki/wiki/finding-your-mediator/"
        and "the issue needs urgent attention, you can get in touch with them on the matrix bisq.chat"
        in text
        and "matrix handles" in text
        and "headline for the #support channel" in text
    )


def _installer_guidance(source: ContextEvidence) -> bool:
    text = " ".join(source.content.casefold().split())
    return (
        source.kind == "llm_wiki"
        and source.provenance.get("page_id") == "bisq-installation-update-signatures"
        and "official download page" in text
        and "matching detached signature" in text
        and "preserve a complete backup" in text
        and "active-trade state" in text
    )


def trade_handoff(
    question: str, eligible: list[ContextEvidence]
) -> TradeHandoff | None:
    """Handle only a current first-person access problem with vetted evidence.

    The caller has already checked source applicability, moderation and Staff
    ownership. Never use an identifier, handle or link supplied by a participant.
    """
    text = " ".join(question.casefold().replace("’", "'").split())
    if len(text) > 1600 or re.search(
        r'["“”>`]|(?:^|\s)[‘\x27]|\b(?:bisq[ -]?(?:2|easy)|musig|seed|recovery words?|'
        r"password|impersonat\w*|scam\w*|mnemonic|private keys?|passphrase|"
        r"if|hypothetical\w*|suppose|imagine|might|would|could have|"
        r"resolved|cancelled|canceled|refunded|completed|fixed|works again|"
        r"not|never|wasn\x27t|isn\x27t|didn\x27t|no longer (?!access|open|reach)|"
        r"future trade|trade history|last (?:week|month|year)|used to|previously|copied|quoted?|wrote|says?|"
        r"my friend|someone else|another user)\b",
        text,
    ):
        return None
    if staff_requester_product(text) != "bisq1" and not re.search(
        r"\bi(?:'m| am) (?:a|the) (?:btc |bitcoin )?(?:buyer|seller) "
        r"(?:in|on) (?:a )?bisq[ -]?1 trade\b",
        text,
    ):
        return None
    contact = next((s for s in eligible if _urgent_contact(s)), None)
    if contact is None:
        return None
    if (
        re.search(
            r"\bi(?:'ve| have)? (?:already |just )?(?:paid|"
            r"sent (?:a |the |my )?(?:bank transfer|payment|fiat))\b",
            text,
        )
        and re.search(r"\b(?:installer|installation|msi|executable)\b", text)
        and re.search(r"\b(?:quarantined|blocked|flagged)\b", text)
        and re.search(
            r"\b(?:trade|access|reinstall\w*|won't start|cannot start|can't start)\b",
            text,
        )
    ):
        guide = next((s for s in eligible if _installer_guidance(s)), None)
        if guide is None:
            return None
        return TradeHandoff(
            reply=(
                "Preserve a complete Bisq backup. Do not bypass security warnings. "
                "Verify the official installer and its signature before running it. "
                "Ask in Bisq’s Matrix #support now for help checking the interrupted trade. "
                "Keep trade and payment details private."
            ),
            staff_note=(
                "Check the installer against the official release instructions. "
                "Confirm the current trade state and whether a mediator is assigned. "
                "Do not assume payment receipt or recommend paying again."
            ),
            source_ids=(guide.id, contact.id),
        )
    if (
        re.search(
            r"\b(?:(?:mediation|mediator|dispute) chat|my mediator|assigned mediator|open dispute)\b",
            text,
        )
        and re.search(
            r"\bi(?:(?: can't| cannot| can no longer| am unable to|'m unable to) "
            r"(?:open|access|reach|get (?:in)?to|log (?:in)?to)| lost access to)"
            r"\b[^.!?]{0,90}\b(?:chat|ticket|trade|bisq|mediator|dispute)\b",
            text,
        )
        and re.search(r"\b(?:contact|reach|notify|let|tell|inform|message)\b", text)
    ):
        return TradeHandoff(
            reply=(
                "For urgent help, ask in Bisq’s Matrix #support to reach your assigned "
                "mediator. Explain which part of the trade you cannot access. "
                "Check the mediator’s identity against the channel header and keep trade "
                "identifiers and payment details private."
            ),
            staff_note=(
                "Use the urgent contact route in the mediator guide. "
                "Verify the assignment without assuming the trade or payout status."
            ),
            source_ids=(contact.id,),
        )
    return None
