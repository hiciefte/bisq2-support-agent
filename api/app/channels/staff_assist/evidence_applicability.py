"""Conservative, non-mutating source checks for review-only Staff drafts.

These checks expose source declarations, not inferred user facts. They never
repair knowledge, infer a product from topic keywords, or verify a public page.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import unquote, urlsplit

from app.channels.staff_assist.public_context import ContextEvidence
from app.services.rag.code_evidence import explicit_product, explicit_user_version
from app.services.wiki_provenance import wiki_titles_for_notice

_PRODUCTS = {
    "bisq1": "bisq1",
    "bisq": "bisq1",
    "multisig_v1": "bisq1",
    "bisq2": "bisq2",
    "bisq_easy": "bisq2",
    "musig": "bisq2",
}


def staff_requester_product(question: str) -> str | None:
    """Use affirmative own-product mentions only; ambiguity never quarantines.

    This deliberately errs toward unknown and leaves the public detector alone.
    It does not infer a product from error names, DAO terminology, or a version.
    """
    text = re.sub(r'"[^"\n]*"|“[^”\n]*”|`[^`\n]*`|(?m:^\s*>.*$)', "", question)
    if len(_named_products(text)) > 1 and re.search(
        r"\b(?:versus|vs|instead of|rather than|compar\w*|difference between)\b",
        text,
        re.I,
    ):
        return None
    products = set()
    for mention in re.finditer(
        r"\bbisq[ _-]?(?:1|2|easy)\b|\bmultisig(?:[ _-]?v?1)?\b|\bmusig\b",
        text,
        re.I,
    ):
        # Attribution and hypothetical scope survive commas in the same sentence.
        prefix = re.split(
            r"[!?;\n]|\.(?:\s|$)|\b(?:but|however)\b",
            text[: mention.start()],
            flags=re.I,
        )[-1]
        if re.search(
            r"\b(?:not|never|no longer|don['’]t|isn['’]t|wasn['’]t|"
            r"if|whether|maybe|perhaps|assuming|suppose|could|would|might|should|"
            r"switch(?:ing)?|migrat(?:e|ing)|consider(?:ing)?|plan(?:ning)?|"
            r"intend(?:ing)?|thinking about|want to|unlike|versus|vs|"
            r"instead of|rather than|compared (?:to|with)|someone|somebody|"
            r"another (?:user|person)|they|says?|said|wrote|suggested)\b",
            prefix,
            re.I,
        ):
            continue
        if re.match(
            r"\s+(?:is|was)(?: not|n['’]t)\s+(?:what\b|the (?:one|product|app|application)\b|"
            r"my (?:product|app|application)\b|installed\b|in use\b)",
            text[mention.end() :],
            re.I,
        ):
            continue
        # Positive requester attribution, or a direct product-scoped question.
        # A third-party report is not a declaration of the requester's app.
        if not re.search(
            r"(?:^\s*(?:in\s+|using\s+|on\s+)?$|"
            r"\b(?:my|our)\s+(?:(?:current|installed)\s+)?$|"
            r"\b(?:I|we)(?:['’]m|['’]re| am| are| have)?\s+"
            r"(?:(?:currently|still|now|already|just)\s+)?"
            r"(?:use|using|run|running|installed|updated|upgraded)\s+(?:to\s+)?$|"
            # A communication about an app is not evidence of using it.
            r"\b(?:I|we)(?: have)?\s+"
            r"(?:(?:tried|attempted) to (?:accept|create|open|place|take|make|send)|"
            r"created|accepted|opened|placed|took|made|sent|received)\s+"
            r"(?:(?:a|an|the|my|our|new|buy|sell|payment|bank)\s+){0,4}"
            r"(?:offer|trade|account|wallet|payment|transfer|transaction|deposit|"
            r"withdrawal|ticket|dispute|BTC|BSQ)\s+"
            r"(?:to (?:buy|sell) (?:bitcoin|btc|bsq)\s+)?(?:in|on|using)\s+$|"
            r"^\s*(?:how|what|where|when|why|which)\b[^;.!?]*\b(?:in|on|using)\s+$)",
            prefix,
            re.I,
        ) or re.search(
            r"\b(?:friend|helper|peer|someone|another|they|he|she)\b|"
            r"\b(?:my|our)\s+\w+['’]s\b",
            prefix,
            re.I,
        ):
            continue
        product = explicit_product(mention.group())
        if product:
            products.add(product)
    return products.pop() if len(products) == 1 else None


def staff_requester_version(question: str) -> str | None:
    """Only affirmative current-version declarations become release filters."""
    text = re.sub(r'"[^"\n]*"|“[^”\n]*”|`[^`\n]*`|(?m:^\s*>.*$)', "", question)
    versions = set()
    for clause in re.split(r"[!?;\n]|\.(?:\s|$)|\b(?:but|however)\b", text, flags=re.I):
        if re.search(
            r"\b(?:or|through)\s+(?:version\s+)?v?\d+\.\d+\.\d+", clause, re.I
        ):
            continue
        if re.search(
            r"\b(?:friend|helper|peer|someone|another|they|he|she|said|"
            r"not|never|no longer|don['’]t|doesn['’]t|isn['’]t|wasn['’]t|"
            r"aren['’]t|weren['’]t|haven['’]t|hasn['’]t|didn['’]t|"
            r"if|whether|maybe|perhaps|assuming|suppose|could|would|might|should|"
            r"can I|can we|am I|are we|do I|do we|"
            r"plan(?:ning)?|intend(?:ing)?|want|hope|consider(?:ing)?|"
            r"thinking about|will|going to|used to|previously|formerly|"
            r"upgrad(?:e|ing)|downgrad(?:e|ing)|switch(?:ing)?|migrat(?:e|ing))\b",
            clause,
            re.I,
        ):
            continue
        # Bind the release directly to the declaration. An unrelated version
        # later in the same clause may belong to another person or application.
        for declaration in re.finditer(
            r"(?:\b(?:I|we)(?:['’]m|['’]re| am| are| have)?\s+"
            r"(?:(?:currently|still|now|already|just)\s+)?"
            r"(?:use|using|run|running|installed|updated to|upgraded to)\s+"
            r"(?:bisq(?:[ _-]?(?:1|2|easy))?\s+)?|"
            r"\b(?:my|our)\s+(?:installed |current )?"
            r"(?:bisq(?:[ _-]?(?:1|2|easy))?\s+|(?=version\b))|"
            r"^\s*(?:(?:using|running|on)\s+)?bisq[ _-]?(?:1|2|easy)\s+)"
            r"(?:version\s+)?(?:is\s+)?(?P<release>v?\d[\w.+-]*)",
            clause,
            re.I,
        ):
            version = explicit_user_version("version " + declaration["release"])
            if version:
                versions.add(version)
    return versions.pop() if len(versions) == 1 else None


def _source_title_product(title: str) -> str | None:
    excluded = _excluded_products(title)
    named = [product for product in _named_products(title) if product not in excluded]
    return named[0] if len(named) == 1 else None


def _excluded_products(text: str) -> list[str]:
    """Retain explicit negative scope independently from neutral comparisons."""
    return sorted(
        {
            product
            for match in re.finditer(
                r"\b(?:not (?:for|applicable to)|does not apply to)\s+"
                r"(bisq[ _-]?(?:1|2|easy))\b",
                text,
                re.I,
            )
            for product in _named_products(match.group(1))
        }
    )


def _named_products(text: str) -> list[str]:
    named = []
    if re.search(r"\bbisq[ _-]?1\b", text, re.I):
        named.append("bisq1")
    if re.search(r"\bbisq[ _-]?(?:2|easy)\b", text, re.I):
        named.append("bisq2")
    return named


_PAYOUT_NOTICE = "local-signing-not-private-key-collection"


def has_unsafe_payout_reference(url: str) -> bool:
    """A bare link loses the reviewed correction attached to a wiki excerpt."""
    try:
        page = urlsplit(url)
        if page.hostname != "bisq.wiki":
            return False
    except ValueError:
        return True
    slug = unquote(page.path).strip("/").rsplit("/", 1)[-1]
    normalized = re.sub(r"[-_ ]+", " ", slug).casefold()
    return any(
        normalized == title.casefold()
        for title in wiki_titles_for_notice(_PAYOUT_NOTICE)
    )


def _has_payout_notice(provenance: dict[str, Any]) -> bool:
    notices = provenance.get("source_notices")
    return isinstance(notices, list) and any(
        isinstance(notice, dict) and notice.get("id") == _PAYOUT_NOTICE
        for notice in notices
    )


def source_applicability(
    source: ContextEvidence, *, product: str | None = None
) -> dict[str, Any]:
    """Block only explicit conflicts; leave missing/ambiguous scope unknown."""
    protocol = source.provenance.get("protocol")
    declared = _PRODUCTS.get(str(protocol or "").lower())
    text = source.title + "\n" + source.content
    named = _named_products(text)
    # Treat explicit exclusions as source-wide unless the text identifies
    # a particular step. Keep the unmodified evidence for the draft model.
    scope_text = re.sub(
        r"\b(?:this step|step (?:[a-z]|\d+))\s+(?:is\s+)?"
        r"(?:not (?:for|applicable to)|does not apply to)\s+"
        r"bisq[ _-]?(?:1|2|easy)\b",
        "",
        source.content,
        flags=re.I,
    )
    excluded = set(_excluded_products(source.title)) | set(
        _excluded_products(scope_text)
    )
    # A product mention in prose may be an exclusion or comparison. Only a
    # product-specific title or a leading explicit scope label supplies scope.
    title_scope = _source_title_product(source.title)
    label = re.match(
        r"^\s*(?:#+\s*)?(Bisq[ _-]?(?:1|2|easy))\s*:", source.content, re.I
    )
    body_scope = _source_title_product(label.group(1)) if label else None
    single_named = title_scope or body_scope
    reasons = []
    if has_unsafe_payout_reference(source.url or "") or (
        source.kind == "wiki"
        and (
            _has_payout_notice(source.provenance)
            or source.title in wiki_titles_for_notice(_PAYOUT_NOTICE)
        )
    ):
        reasons.append("superseded_private_key_guidance")
    if title_scope and body_scope and title_scope != body_scope:
        reasons.append("source_explicit_scope_conflict")
    if declared and any(
        scope and scope != declared for scope in (title_scope, body_scope)
    ):
        reasons.append("source_product_metadata_conflict")
    scope = declared or single_named
    if scope and scope in excluded:
        reasons.append("source_explicit_scope_conflict")
    if product in {"bisq1", "bisq2"} and scope and product != scope:
        reasons.append("explicit_product_mismatch")
    if product in excluded:
        reasons.append("explicit_product_exclusion")
    return {
        "declared_protocol": protocol,
        "declared_product": declared,
        "explicitly_named_products": named,
        "explicitly_excluded_products": sorted(excluded),
        "explicit_text_scope": single_named,
        "requester_explicit_product": product,
        "eligible_for_reply": not reasons,
        "blocked_reasons": reasons,
        "product_scope": (
            "conflict" if reasons else "declared_not_verified" if scope else "unknown"
        ),
        "public_citation": (
            "vetted_url_not_live_checked" if source.url else "internal_only"
        ),
        "user_state_preconditions": "not_established_by_retrieval",
    }


def annotate_source(
    source: ContextEvidence, *, product: str | None = None
) -> ContextEvidence:
    """Keep exact content and original labels, adding separable review metadata."""
    return source.model_copy(
        update={
            "provenance": {
                **source.provenance,
                "staff_applicability": source_applicability(source, product=product),
            }
        }
    )
