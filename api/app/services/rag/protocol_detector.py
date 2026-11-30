"""Detect Bisq protocol from user questions and context.

This module provides the ProtocolDetector class which detects the appropriate
Bisq protocol (bisq_easy, multisig_v1, etc.) from user questions and context.

Protocol enums: "bisq_easy", "multisig_v1", "musig", "all"
Legacy version strings: "Bisq 1", "Bisq 2", "Unknown" (for backwards compatibility)

Primary API uses protocol enums directly.
Legacy API uses version strings for backwards compatibility with RAG chatbot.
"""

import logging
import re
from typing import Any, Dict, List, Literal, Optional, Tuple, Union, overload

from app.services.rag.bisq_entities import BISQ1_STRONG_KEYWORDS, BISQ2_STRONG_KEYWORDS

logger = logging.getLogger(__name__)

# Protocol type alias
Protocol = Literal["multisig_v1", "bisq_easy", "musig", "all"]

# Source type alias (for FAQ candidate sources)
Source = Literal["bisq2", "matrix"]

# Source to default protocol mapping
# Bisq 2 Support API is primarily for Bisq Easy questions
SOURCE_DEFAULT_PROTOCOLS: Dict[str, Protocol] = {
    "bisq2": "bisq_easy",
    # "matrix" has no default - it serves both Bisq 1 and Bisq 2 users
}

# Confidence level for source-based defaults (moderate - can be overridden)
SOURCE_DEFAULT_CONFIDENCE = 0.6
OPERATIONAL_SUPPORT_CONFIDENCE = 0.45

# Word-boundary patterns for explicit version mentions ("bisq 1", "bisq1", ...)
_BISQ1_MENTION_PATTERN = r"(?:\bbisq\s*1\b|\bbisq1\b)"
_BISQ2_MENTION_PATTERN = r"(?:\bbisq\s*2\b|\bbisq2\b)"


def _compile_negation_pattern(version_pattern: str) -> "re.Pattern[str]":
    """Compile a pattern matching negated references to a Bisq version.

    Covers phrasings like "not (on/using) bisq 1", "don't use bisq 1",
    and "no longer on bisq 1".
    """
    return re.compile(
        rf"\b(?:not|never)\s+(?:(?:on|using|use|with|running|run)\s+)?{version_pattern}"
        rf"|\b(?:do\s+not|don'?t|does\s+not|doesn'?t)\s+(?:use|run|have)\s+{version_pattern}"
        rf"|\bno\s+longer\s+(?:(?:on|using|use|running|run)\s+)?{version_pattern}"
    )


_BISQ_EASY_MENTION_PATTERN = r"\bbisq[ -]easy\b"
_BISQ_EASY_NEGATION_RE = _compile_negation_pattern(_BISQ_EASY_MENTION_PATTERN)
_MUSIG_NEGATION_RE = _compile_negation_pattern(r"\bmusig\b")
_BISQ1_NEGATION_RE = _compile_negation_pattern(_BISQ1_MENTION_PATTERN)
_BISQ2_NEGATION_RE = _compile_negation_pattern(_BISQ2_MENTION_PATTERN)

# Treat a healthy app as a comparator only when another clause reports a
# problem. Keep the predicate next to the product so it cannot reach across
# an affected app's clause ("Bisq 1 fails, but Bisq 2 works fine").
_WORKING_PRODUCT_RE = re.compile(
    rf"(?:{_BISQ1_MENTION_PATTERN}|{_BISQ2_MENTION_PATTERN}|\bbisq\s+easy\b)"
    r"\s+(?:still\s+)?(?:runs?|works?|opens?|connects?)"
    r"(?:\s+(?:just\s+)?(?:fine|ok|okay|normally))?(?=\s*[,.;!?]|\s*$)"
)
_PRODUCT_REFERENCE_RE = re.compile(r"\bbisq(?:\s*(?:[12]|easy))?\b")
_SUPPORT_PROBLEM_RE = re.compile(
    r"\b(?:fails?|failed|failing|errors?|crash(?:es|ed|ing)?|stuck|missing"
    r"|hang(?:s|ing)?|hung|(?:0|zero)\s+(?:peers|connections)|tim(?:e[sd]?|ing)\s+out"
    r"|disappeared|problems?|cannot|not|never)\b|n['’]t\b"
)

# "switched/moved/migrated from bisq X to bisq Y" -> signal for Y
_VERSION_SWITCH_RE = re.compile(
    rf"\b(?:switch(?:ed|ing)?|mov(?:ed|ing)|migrat(?:ed|ing))(?:\s+over)?\s+from\s+"
    rf"(?:{_BISQ1_MENTION_PATTERN}|{_BISQ2_MENTION_PATTERN}).{{0,40}}?"
    rf"\bto\s+(?P<target>{_BISQ1_MENTION_PATTERN}|{_BISQ2_MENTION_PATTERN})"
)

# Negation words directly (within up to two filler words) before the switch
# verb: "haven't switched from ...", "never moved from ...", "have not yet
# switched from ...". A negated switch is not evidence for the target version.
_SWITCH_NEGATION_PREFIX_RE = re.compile(
    r"\b(?:not|never|didn'?t|haven'?t|hasn'?t|don'?t|doesn'?t|won'?t|can'?t"
    r"|cannot|couldn'?t|(?:did|have|has|do|does|will|could)\s+not|yet\s+to)"
    r"\s+(?:\w+\s+){0,2}$"
)


class ProtocolDetector:
    """Detect Bisq protocol from user questions and context.

    Primary API uses protocol enums (bisq_easy, multisig_v1, etc.).
    Legacy API uses version strings (Bisq 1, Bisq 2) for backwards compatibility.
    """

    # Keywords imported from shared bisq_entities module (single source of truth)
    BISQ1_KEYWORDS = BISQ1_STRONG_KEYWORDS

    BISQ2_KEYWORDS = BISQ2_STRONG_KEYWORDS
    BISQ1_DOMAIN_CONTEXT_KEYWORDS = (
        "dao",
        "bsq",
        "arbitration",
        "arbitrator",
        "multisig",
        "2-of-2",
        "delayed payout",
        "spv",
        "signed account",
        "account signing",
        "account age witness",
        "account info signed",
        "account limits",
        "deposit transaction",
        "deposit txid",
        "ctrl+o",
        "ctrl + o",
        "ctrl-o",
    )
    BISQ2_DOMAIN_CONTEXT_KEYWORDS = (
        "bisq easy",
        "reputation score",
        "reputation system",
        "bonded roles",
        "multiple identities",
        "600 usd",
        "$600",
        "offerbook",
        "current offers",
        "available offers",
    )
    OPERATIONAL_SUPPORT_PATTERNS = (
        r"\bopen(?:\s+(?:a|the))?\s+mediation\b",
        r"\b(open|start|begin)\s+(?:a\s+)?dispute\b",
        r"\bcancel(?:ling)?\b.*\btrade\b",
        r"\btrade\b.*\bcancel(?:ling)?\b",
        r"\b(delivery address|payment|fiat deposit)\b.*\b(invalid|failed|not confirmed|not received)\b",
        r"\bbuyer\b.*\b(not sending|not paid|isn't sending|has not sent)\b",
        r"\bwallet\b.*\brestore\b.*\bseed\b",
        r"\brestore\b.*\bseed\b",
        r"\binstall(?:ing)?\s+an?\s+update\b",
        r"\bafter\s+install(?:ing)?\s+an?\s+update\b",
        r"\bverify(?:ing)?\b.*\b(installer|download|signature)\b",
        r"\bpgp\b.*\b(good signature|signature|verify|verification)\b",
        r"\bgood signature\b",
        r"\btalk to (?:a|the)\s+manager\b",
        r"\bneed\s+(?:a\s+)?human\b",
        r"\btalk to (?:a\s+)?human\b",
        r"\bspeak to (?:a\s+)?human\b",
    )

    # =========================================================================
    # PRIMARY API (protocol-first)
    # =========================================================================

    def detect_protocol_from_text(self, text: str) -> Tuple[Optional[Protocol], float]:
        """Detect protocol directly from text content.

        This is the primary method for protocol detection, returning
        protocol enums directly without version string conversion.

        Args:
            text: Any text to analyze for protocol indicators

        Returns:
            Tuple[Optional[Protocol], float]: (protocol, confidence)
                - protocol: "multisig_v1" | "bisq_easy" | None
                - confidence: 0.0-1.0
        """
        version, confidence = self.detect_version_from_text(text)
        return self._version_to_protocol(version), confidence

    async def detect_protocol(
        self, question: str, chat_history: List[Dict[str, str]]
    ) -> Tuple[Optional[Protocol], float, Optional[str]]:
        """Detect protocol from question and chat history.

        Async protocol detection with clarifying question support.

        Args:
            question: The user's question
            chat_history: Previous messages in the conversation

        Returns:
            Tuple[Optional[Protocol], float, Optional[str]]:
                (protocol, confidence, clarifying_question)
                - protocol: "multisig_v1" | "bisq_easy" | None
                - confidence: 0.0-1.0
                - clarifying_question: Question to ask if version unclear
        """
        version, confidence, clarifying = await self.detect_version(
            question, chat_history
        )
        return self._version_to_protocol(version), confidence, clarifying

    @overload
    def detect_protocol_with_source_default(
        self,
        text: str,
        source: Optional[Source] = None,
        *,
        return_confidence: Literal[False] = False,
    ) -> Optional[Protocol]: ...

    @overload
    def detect_protocol_with_source_default(
        self,
        text: str,
        source: Optional[Source] = None,
        *,
        return_confidence: Literal[True],
    ) -> Tuple[Optional[Protocol], float]: ...

    def detect_protocol_with_source_default(
        self,
        text: str,
        source: Optional[Source] = None,
        *,
        return_confidence: bool = False,
    ) -> Union[Optional[Protocol], Tuple[Optional[Protocol], float]]:
        """Detect protocol with source-based defaults.

        This method combines content-based detection with source-based defaults.
        The source provides a default protocol when content detection is ambiguous.

        For example, messages from the Bisq 2 Support API ("bisq2" source) default
        to "bisq_easy" protocol, since that's the primary use case. However, if
        the content clearly indicates Bisq 1 (e.g., DAO, BSQ, arbitration keywords),
        the detection will override the source default.

        Args:
            text: Text content to analyze for protocol indicators
            source: Message source ("bisq2", "matrix", or None)
            return_confidence: If True, return (protocol, confidence) tuple

        Returns:
            If return_confidence=False: Protocol enum or None
            If return_confidence=True: Tuple[Protocol, confidence]

        Examples:
            # Bisq2 source defaults to bisq_easy for ambiguous questions
            >>> detector.detect_protocol_with_source_default(
            ...     "How do I complete my trade?", source="bisq2"
            ... )
            "bisq_easy"

            # But Bisq 1 keywords override the source default
            >>> detector.detect_protocol_with_source_default(
            ...     "How does DAO voting work?", source="bisq2"
            ... )
            "multisig_v1"

            # Matrix has no default - ambiguous returns None
            >>> detector.detect_protocol_with_source_default(
            ...     "How do I complete my trade?", source="matrix"
            ... )
            None
        """
        # First, try content-based detection
        detected_protocol, detected_confidence = self.detect_protocol_from_text(text)

        # If detection found something with sufficient confidence, use it
        if detected_protocol is not None and detected_confidence >= 0.6:
            logger.debug(
                f"Protocol detected from content: {detected_protocol} "
                f"(confidence: {detected_confidence})"
            )
            if return_confidence:
                return detected_protocol, detected_confidence
            return detected_protocol

        # Fall back to source default if available
        if source is not None and source in SOURCE_DEFAULT_PROTOCOLS:
            default_protocol = SOURCE_DEFAULT_PROTOCOLS[source]
            logger.debug(
                f"Using source default: {default_protocol} for source={source}"
            )
            if return_confidence:
                return default_protocol, SOURCE_DEFAULT_CONFIDENCE
            return default_protocol

        # No detection and no source default
        if return_confidence:
            return None, 0.0
        return None

    # =========================================================================
    # CONVERSION HELPERS
    # =========================================================================

    def _version_to_protocol(self, version: Optional[str]) -> Optional[Protocol]:
        """Convert version string to protocol enum.

        Args:
            version: "Bisq 1", "Bisq 2", "Unknown", or None

        Returns:
            Protocol enum or None
        """
        if version == "Bisq 2":
            return "bisq_easy"
        elif version == "Bisq 1":
            return "multisig_v1"
        return None

    def protocol_to_version(self, protocol: Optional[str]) -> Optional[str]:
        """Convert protocol enum to version string.

        Args:
            protocol: "bisq_easy", "multisig_v1", "musig", "all", or None

        Returns:
            Version string or None
        """
        if protocol is None:
            return None
        mapping = {
            "multisig_v1": "Bisq 1",
            "bisq_easy": "Bisq 2",
            "musig": "Bisq 2",
        }
        return mapping.get(protocol)

    @staticmethod
    def protocol_to_display_name(protocol: Optional[str]) -> str:
        """Convert protocol enum to user-friendly display name.

        Args:
            protocol: "bisq_easy", "multisig_v1", "musig", "all", or None

        Returns:
            Display name string
        """
        if protocol is None:
            return "Unknown"
        mapping = {
            "multisig_v1": "Bisq 1",
            "bisq_easy": "Bisq 2",
            "musig": "MuSig",
            "all": "General",
        }
        return mapping.get(protocol, "Unknown")

    # =========================================================================
    # LEGACY API (for backwards compatibility with RAG chatbot)
    # =========================================================================

    async def detect_version(
        self, question: str, chat_history: List[Dict[str, str]]
    ) -> Tuple[str, float, Optional[str]]:
        """
        Detect Bisq version from question and chat history.

        LEGACY: Use detect_protocol() for new code.

        Returns:
            Tuple[str, float, Optional[str]]: (version, confidence, clarifying_question)
                - version: "Bisq 1" | "Bisq 2" | "Unknown"
                - confidence: 0.0-1.0
                - clarifying_question: Question to ask user if version unclear (None if confident)
        """
        question_lower = question.lower()

        # An explicit comparison needs both products' evidence, regardless of
        # which version the user previously mentioned using.
        if self._is_product_comparison(question_lower):
            return ("Unknown", 0.0, None)

        question_lower = self.product_detection_text(question_lower)

        # 1. Check for explicit version mentions (highest confidence)
        explicit_version = self._check_explicit_mentions(question_lower)
        if explicit_version:
            clarifying = (
                self._generate_clarifying_question(question)
                if explicit_version[0] == "Unknown"
                else None
            )
            return (*explicit_version, clarifying)
        if self._has_mixed_explicit_mentions(question_lower):
            return ("Unknown", 0.30, self._generate_clarifying_question(question))

        # 2. Check for version-specific keywords
        keyword_version = self._check_keywords(question_lower)
        if keyword_version[1] > 0.6:  # High confidence threshold
            return (*keyword_version, None)  # No clarification needed

        # 3. Check chat history for context
        history_version = self._check_chat_history(
            chat_history, excluded_versions=self._negated_versions(question.lower())
        )
        if history_version:
            return (*history_version, None)  # No clarification needed

        # 4. For operational support actions, proceed without blocking on version.
        if self._is_operational_support_question(question_lower):
            logger.debug(
                "Operational support question detected; skipping version clarification"
            )
            return ("Unknown", OPERATIONAL_SUPPORT_CONFIDENCE, None)

        # 5. Low confidence - generate clarifying question
        clarifying_q = self._generate_clarifying_question(question)
        logger.debug("Low version confidence, requesting clarification")
        return ("Unknown", 0.30, clarifying_q)

    def detect_version_from_text(self, text: str) -> Tuple[str, float]:
        """Detect Bisq version from any text (question, answer, or context).

        LEGACY: Use detect_protocol_from_text() for new code.

        This is a simpler version of detect_version() that only analyzes
        text content without chat history. Useful for fallback detection
        when the question alone doesn't reveal the version.

        Args:
            text: Any text to analyze for version indicators

        Returns:
            Tuple[str, float]: (version, confidence)
                - version: "Bisq 1" | "Bisq 2" | "Unknown"
                - confidence: 0.0-1.0
        """
        text_lower = text.lower()

        if self._is_product_comparison(text_lower):
            return ("Unknown", 0.0)
        text_lower = self.product_detection_text(text_lower)

        # Check for explicit mentions first
        explicit = self._check_explicit_mentions(text_lower)
        if explicit:
            return explicit
        if self._has_mixed_explicit_mentions(text_lower):
            return ("Unknown", 0.0)

        # Check for version-specific keywords
        return self._check_keywords(text_lower)

    # =========================================================================
    # INTERNAL HELPERS
    # =========================================================================

    @classmethod
    def product_detection_text(cls, text: str) -> str:
        """Keep product evidence about the issue, excluding healthy comparators.

        This deliberately recognizes only adjacent positive working predicates
        in declarative clauses. Questions and negated working statements remain
        evidence; a working comparison alone never establishes the other app.
        Shared with retrieval classification to avoid reintroducing discarded
        product references downstream.
        """
        text = text.lower()
        if cls._is_product_comparison(text):
            return text
        references = {
            re.sub(r"\s+", "", match.group()).replace("bisqeasy", "bisq2")
            for match in _PRODUCT_REFERENCE_RE.finditer(text)
        }
        has_comparator = len(references) > 1 or re.search(
            r"\bother\s+(?:apps?|applications?|programs?)\b", text
        )
        clauses = re.split(r"(?<=[.!?;\n])|\b(?:but|while|whereas|and)\b", text)
        if has_comparator and any(
            _SUPPORT_PROBLEM_RE.search(clause) for clause in clauses
        ):
            text = " ".join(
                clause
                for clause in clauses
                if not (
                    _WORKING_PRODUCT_RE.search(clause)
                    and "?" not in clause
                    and not _SUPPORT_PROBLEM_RE.search(clause)
                )
            )
        # Excluding one product is not positive evidence for the other product.
        text = _BISQ1_NEGATION_RE.sub(" ", text)
        return _BISQ2_NEGATION_RE.sub(" ", text)

    @staticmethod
    def explicitly_mentions_musig(text: str) -> bool:
        """Select MuSig evidence when the user explicitly names this protocol."""
        return bool(re.search(r"\bmusig\b", _MUSIG_NEGATION_RE.sub(" ", text.lower())))

    @staticmethod
    def explicitly_mentions_bisq_easy(text: str) -> bool:
        """Distinguish a request for Bisq Easy from an explicit exclusion."""
        positive_text = _BISQ_EASY_NEGATION_RE.sub(" ", text.lower())
        return bool(re.search(_BISQ_EASY_MENTION_PATTERN, positive_text))

    def _check_explicit_mentions(self, text: str) -> Optional[Tuple[str, float]]:
        """Check for explicit version mentions."""
        has_bisq1 = self._has_bisq1_mention(text)
        has_bisq2 = self._has_bisq2_mention(text)
        if has_bisq1 and has_bisq2:
            return None
        if has_bisq1:
            if self._has_domain_context(text, self.BISQ2_DOMAIN_CONTEXT_KEYWORDS):
                return ("Unknown", 0.0)
            return ("Bisq 1", 0.95)
        if has_bisq2:
            if self._has_domain_context(text, self.BISQ1_DOMAIN_CONTEXT_KEYWORDS):
                return ("Unknown", 0.0)
            return ("Bisq 2", 0.95)
        return None

    def _has_mixed_explicit_mentions(self, text: str) -> bool:
        return self._has_bisq1_mention(text) and self._has_bisq2_mention(text)

    @classmethod
    def _is_product_comparison(cls, text: str) -> bool:
        has_both_products = cls._has_bisq1_mention(text) and (
            cls._has_bisq2_mention(text) or re.search(r"\bbisq\s+easy\b", text)
        )
        has_grouped_versions = re.search(
            r"\bboth\s+versions\b|\bversions?\s+of\s+bisq\b"
            r"|\b(?:the\s+)?(?:two\s+)?bisq\s+versions?\b",
            text,
        )
        return bool(
            (has_both_products or has_grouped_versions)
            and re.search(
                r"\bdifferences?\s+between\b|\bcompar(?:e|ing|ison)\b|\b(?:versus|vs)\b",
                text,
            )
        )

    @staticmethod
    def _has_bisq1_mention(text: str) -> bool:
        return bool(re.search(_BISQ1_MENTION_PATTERN, text))

    @staticmethod
    def _has_bisq2_mention(text: str) -> bool:
        return bool(re.search(_BISQ2_MENTION_PATTERN, text))

    @staticmethod
    def _has_domain_context(text: str, keywords: Tuple[str, ...]) -> bool:
        return any(keyword in text for keyword in keywords)

    def _check_keywords(self, text: str) -> Tuple[str, float]:
        """Score based on version-specific keywords."""
        bisq1_score = sum(1 for kw in self.BISQ1_KEYWORDS if kw in text)
        bisq2_score = sum(1 for kw in self.BISQ2_KEYWORDS if kw in text)

        if bisq1_score > bisq2_score and bisq1_score > 0:
            confidence = min(0.7 + (bisq1_score * 0.1), 0.95)
            return ("Bisq 1", confidence)

        if bisq2_score > bisq1_score and bisq2_score > 0:
            confidence = min(0.7 + (bisq2_score * 0.1), 0.95)
            return ("Bisq 2", confidence)

        return ("Unknown", 0.0)

    @staticmethod
    def _negated_versions(text: str) -> set[str]:
        return {
            version
            for version, pattern in (
                ("Bisq 1", _BISQ1_NEGATION_RE),
                ("Bisq 2", _BISQ2_NEGATION_RE),
            )
            if pattern.search(text)
        }

    def _check_chat_history(
        self, chat_history: List, excluded_versions: Optional[set[str]] = None
    ) -> Optional[Tuple[str, float]]:
        """Check recent chat history for version context."""
        if not chat_history:
            return None
        excluded_versions = set(excluded_versions or ())
        recent = chat_history[-5:]
        user_messages: List[str] = []
        assistant_messages: List[str] = []
        for msg in recent:
            role, content = self._extract_history_message(msg)
            if not content:
                continue
            if role == "user":
                user_messages.append(content)
            else:
                assistant_messages.append(content)

        # Prefer user signals over assistant prompts.
        for content in reversed(user_messages):
            excluded_versions.update(self._negated_versions(content))
            detected = self._detect_version_in_history_content(content)
            if detected is not None and detected[0] not in excluded_versions:
                return detected

        # Fallback to assistant context only if user signals are absent.
        for content in reversed(assistant_messages):
            detected = self._detect_version_in_history_content(content)
            if detected is not None and detected[0] not in excluded_versions:
                return detected

        return None

    def _extract_history_message(self, message: Any) -> Tuple[str, str]:
        """Extract normalized role/content from history entry."""
        if hasattr(message, "content"):
            content = str(message.content or "").lower()
            role = str(getattr(message, "role", "") or "").strip().lower()
            return role, content
        if isinstance(message, dict):
            content = str(message.get("content", "") or "").lower()
            role = str(message.get("role", "") or "").strip().lower()
            return role, content
        return "", str(message).lower()

    def _switch_target_version(self, content: str) -> Optional[str]:
        """Return the target version of a 'switched from X to Y' phrase.

        Negated switch phrases ("I haven't switched from Bisq 1 to Bisq 2")
        return None so they fall back to ordinary mixed-mention handling
        (ambiguous) instead of locking the target version.
        """
        match = _VERSION_SWITCH_RE.search(content)
        if not match:
            return None
        if _SWITCH_NEGATION_PREFIX_RE.search(content[: match.start()]):
            return None
        target = match.group("target")
        if self._has_bisq1_mention(target):
            return "Bisq 1"
        if self._has_bisq2_mention(target):
            return "Bisq 2"
        return None

    def _detect_version_in_history_content(
        self, content: str
    ) -> Optional[Tuple[str, float]]:
        """Detect one-sided version hints from a single history message.

        Uses word-boundary matching with negation and switch-phrase handling:
        - "I switched from Bisq 1 to Bisq 2" counts as a Bisq 2 signal.
        - Negated versions and working comparators are not positive evidence.
        - Messages mentioning both versions without a switch phrase stay
          ambiguous and are skipped.
        """
        switch_target = self._switch_target_version(content)
        if switch_target is not None:
            return (switch_target, 0.80)

        content = self.product_detection_text(content)
        has_bisq1 = self._has_bisq1_mention(content)
        has_bisq2 = self._has_bisq2_mention(content)

        if has_bisq1 and has_bisq2:
            return None
        if has_bisq1:
            return ("Bisq 1", 0.80)
        if has_bisq2:
            return ("Bisq 2", 0.80)

        # Check for keyword patterns in history
        bisq1_found = any(kw in content for kw in self.BISQ1_KEYWORDS[:5])
        bisq2_found = any(kw in content for kw in self.BISQ2_KEYWORDS[:5])

        if bisq1_found and bisq2_found:
            return None
        if bisq1_found:
            return ("Bisq 1", 0.70)
        if bisq2_found:
            return ("Bisq 2", 0.70)

        return None

    def _generate_clarifying_question(self, question: str) -> str:
        """Generate context-aware clarifying question.

        Strategy:
        1. Use context-aware defaults based on question keywords
        2. Fall back to generic version question if no context matches
        """
        question_lower = question.lower()

        # Context-aware clarifying questions
        if any(kw in question_lower for kw in ["trade", "payment", "buy", "sell"]):
            return "Are you using Bisq 1 trading or Bisq Easy (Bisq 2)?"

        if any(kw in question_lower for kw in ["wallet", "bitcoin", "btc"]):
            return "Which Bisq version's wallet are you asking about?"

        if any(kw in question_lower for kw in ["reputation", "profile"]):
            return "Are you asking about Bisq 2's reputation system, or transferring Bisq 1 reputation?"

        if any(kw in question_lower for kw in ["dao", "bsq", "voting"]):
            return "This sounds like a Bisq 1 DAO question. Is that correct, or are you asking about Bisq 2?"

        if any(kw in question_lower for kw in ["mediator", "mediation", "dispute"]):
            return "Are you asking about mediation in Bisq 1, or Bisq Easy (Bisq 2)? Both versions have mediators."

        # Generic fallback
        return (
            "I can help with both Bisq 1 and Bisq 2. "
            "Which version are you using?\n\n"
            "- **Bisq 1**: Desktop app with DAO and altcoin trading\n"
            "- **Bisq 2**: Newer version with Bisq Easy for simple BTC purchases"
        )

    def _is_operational_support_question(self, text: str) -> bool:
        """Return True for actionable support workflow questions.

        These should proceed to retrieval instead of blocking on a version
        clarification unless a strong version signal is already present.
        """
        return any(
            re.search(pattern, text) for pattern in self.OPERATIONAL_SUPPORT_PATTERNS
        )

    def get_clarification_prompt(self, question: str) -> str:
        """Generate clarification prompt for ambiguous questions.

        Deprecated: Use _generate_clarifying_question() instead.
        Kept for backwards compatibility.
        """
        return self._generate_clarifying_question(question)


# Backwards compatibility alias
VersionDetector = ProtocolDetector
