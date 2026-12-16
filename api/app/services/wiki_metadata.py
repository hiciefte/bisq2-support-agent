"""Reviewed wiki classifications that override incidental protocol mentions."""

from typing import Optional


def reviewed_wiki_category(title: str) -> Optional[str]:
    """Return an audited article category, or defer to normal classification."""
    normalized_title = " ".join(title.replace("_", " ").lower().split())
    # The recovered introduction discusses both classic v1 and Bisq Easy.
    # This is a source-scope label, not a review of its current instructions.
    # Trading BSQ dates the separate BSQ swap protocol to Bisq v1.8.0.
    # Neither the Bisq Easy nor the multisig protocol label describes it.
    if normalized_title in {"introduction", "bsq swaps"}:
        return "general"
    # This article describes the legacy multisig wallet/deposit requirements.
    # Its Bisq Easy paragraph recommends a way to acquire the initial bitcoin;
    # it does not make those requirements applicable to Bisq Easy.
    # Data directory states that its file layout describes Bisq v1. The
    # accompanying Bisq 2 comparison qualifies the legacy paths.
    if normalized_title in {"funding your wallet", "data directory"}:
        return "bisq1"
    return None


def wiki_protocol(title: str, category: str) -> str:
    """Translate a source's product category into its reviewed retrieval protocol."""
    # This guide covers MuSig's account-age and chargeback limits exclusively.
    # The site's Bisq 2 product tag also covers Bisq Easy, a different protocol.
    if title.casefold().strip() == "musig-tradelimits":
        return "musig"
    return {"bisq2": "bisq_easy", "bisq1": "multisig_v1"}.get(category, "all")


def classify_wiki_content(title: str, content: str, rendered_content: str = "") -> str:
    """Classify cues from raw and rendered content without duplicating them."""
    reviewed_category = reviewed_wiki_category(title)
    if reviewed_category is not None:
        return reviewed_category
    title_lower = title.lower()
    sources = (content.lower(), rendered_content.lower())

    # Define Bisq 2 specific page titles and patterns
    bisq2_titles = [
        "bisq 2",
        "bisq easy",
        "bisq 2 roles",
        "automatic backup script",
    ]

    # Define Bisq 1 specific page titles and patterns
    bisq1_titles = [
        "arbitration",
        "arbitrator",
        "bsq",
        "mediator",
        "security deposits",
        "mediation",
        "dispute resolution",
        "refund agent",
        "burningman",
        "burning man",
        "dao",
        "bisq 1",
    ]

    # Check for exact title matches first
    for bisq2_title in bisq2_titles:
        if bisq2_title in title_lower:
            return "bisq2"

    for bisq1_title in bisq1_titles:
        if bisq1_title in title_lower:
            return "bisq1"

    # Content-based pattern analysis
    bisq2_score = 0
    bisq1_score = 0

    # Bisq 2 indicators
    bisq2_patterns = [
        "bisq easy",
        "reputation-based",
        "no security deposit",
        "trade protocols",
        "multiple identities",
        "multiple trade protocols",
        "bisq 2",
        "bisq2",
        "600 usd",
        "$600",
        "novice bitcoin",
        "reputation system",
        "bonded roles",
    ]

    # Bisq 1 indicators
    bisq1_patterns = [
        "multisig",
        "2-of-2 multisig",
        "arbitration",
        "security deposits",
        "time-locked",
        "delayed payout",
        "v1.2",
        "version 1.",
        "mediation",
        "dispute resolution",
        "dao voting",
        "bsq burning",
        "refund agent",
    ]

    for pattern in bisq2_patterns:
        bisq2_score += max(source.count(pattern) for source in sources)

    for pattern in bisq1_patterns:
        bisq1_score += max(source.count(pattern) for source in sources)

    # Determine category based on scores
    if bisq2_score > bisq1_score and bisq2_score > 0:
        return "bisq2"
    elif bisq1_score > bisq2_score and bisq1_score > 0:
        return "bisq1"
    else:
        # Additional context clues for general content
        if any("bisq 2" in source or "bisq2" in source for source in sources):
            return "bisq2"
        elif any(
            "bisq 1" in source or any(v in source for v in ["v1.2", "version 1"])
            for source in sources
        ):
            return "bisq1"
        else:
            return "general"
