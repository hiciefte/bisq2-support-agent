"""Keep dated wiki provenance separate from unchanged article/chunk text.

Reviewed notices are packaged, exact-title wiki annotations, never FAQ policy.
Resolve them at context construction too, so an older index cannot hide a newly
reviewed discrepancy. Evidence snapshots record the notice actually supplied.
"""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

SOURCE_FIELDS = (
    "source_revision",
    "source_gaps",
    "redirect_target",
    "documentation_path",
    "wiki_product_scope",
    "publication_modified",
    "published_html_sha256",
    "publication_notes",
)


@lru_cache(maxsize=1)
def _reviewed_notices() -> dict[str, list[dict[str, Any]]]:
    """Validate and index packaged review annotations by exact article title."""
    data = json.loads(
        Path(__file__).with_name("wiki_source_notices.json").read_text(encoding="utf-8")
    )
    if data.get("schema_version") != 1:
        raise ValueError("Unsupported wiki source-notice schema")
    by_title: dict[str, list[dict[str, Any]]] = {}
    seen: set[str] = set()
    for item in data["items"]:
        if item["id"] in seen or not item["body"] or not item["sources"]:
            raise ValueError("Invalid or duplicate wiki source notice")
        seen.add(item["id"])
        for title in item["source_titles"]:
            by_title.setdefault(title, []).append(item)
    return by_title


def wiki_titles_for_notice(notice_id: str) -> frozenset[str]:
    """Return reviewed article titles without exposing mutable source notices."""
    return frozenset(
        title
        for title, notices in _reviewed_notices().items()
        if any(notice["id"] == notice_id for notice in notices)
    )


def wiki_source_provenance(metadata: dict[str, Any]) -> dict[str, Any]:
    """Return only source fields and dated annotations for this exact wiki title."""
    if metadata.get("type") != "wiki":
        return {}
    result = {key: deepcopy(metadata[key]) for key in SOURCE_FIELDS if key in metadata}
    notices = _reviewed_notices().get(metadata.get("title"), [])
    if notices:
        result["source_notices"] = deepcopy(notices)
    return result


def _published_check_covers_review(published: str, review: dict[str, Any]) -> bool:
    """Recognize a complete duplicate in the site's rendered migration checks."""
    if review.get("status") != "verified-against-pinned-source":
        return False
    checked = date.fromisoformat(review["checked_at"])
    paragraphs = {" ".join(part.split()) for part in published.split("\n\n")}
    evidence = {
        line.removesuffix(")").rpartition(" (")[2]
        for line in paragraphs
        if line.startswith("- ") and line.endswith(")")
    }
    return (
        f"{review['title']} Checked against pinned source" in paragraphs
        and f"Checked {checked.day} {checked:%b %Y}" in paragraphs
        and " ".join(review["body"].split()) in paragraphs
        and all(source["url"] in evidence for source in review["sources"])
    )


def wiki_context_notice(
    metadata: dict[str, Any], *, seen_notices: set[tuple[str, str]] | None = None
) -> str:
    """Separate provenance preamble placed before a chunk, safe under truncation.

    Article revision dates do not date expanded template definitions or claim
    current correctness. Missing metadata is reported without inventing a date.
    """
    if metadata.get("type") != "wiki":
        return ""
    provenance = wiki_source_provenance(metadata)
    revision = provenance.get("source_revision") or {}
    timestamp = revision.get("timestamp")
    revision_id = revision.get("id")
    if revision.get("label") and provenance.get("documentation_path"):
        date_note = f"Original wiki revision: {revision['label']}. The published article can include subsequent edits."
    elif timestamp:
        date_note = f"Article revision timestamp: {timestamp}"
        if revision_id:
            date_note += f" (revision {revision_id})"
        date_note += ". This dates the article, not all expanded templates."
    else:
        date_note = "Article revision date is unavailable in this imported source."
    lines = [
        "[Wiki source context — added metadata, not original article text]",
        date_note,
        "Historical wiki text is not proof of current software behavior or policy. "
        "The dated checks below cover only their stated claims and releases.",
    ]
    publication_notes = provenance.get("publication_notes", [])
    for note in publication_notes:
        key = (str(provenance.get("documentation_path")), note)
        if seen_notices is None or key not in seen_notices:
            lines.append(
                f"Published documentation note (migration checks are automated and lack maintainer review): {note}"
            )
            if seen_notices is not None:
                seen_notices.add(key)
    if provenance.get("redirect_target"):
        lines.append(
            "Original redirect target: "
            + str(provenance["redirect_target"])
            + "; substantive text following the redirect was retained."
        )
    gaps = provenance.get("source_gaps") or []
    unresolved = [gap for gap in gaps if gap.get("kind") != "presentation_wrapper_only"]
    wrappers = [gap for gap in gaps if gap.get("kind") == "presentation_wrapper_only"]
    if unresolved:
        labels = sorted(
            {str(gap.get("template") or gap.get("kind")) for gap in unresolved}
        )
        lines.append(
            "Unresolved source expansions: "
            + ", ".join(labels)
            + ". Explicit markers/arguments are retained; do not infer missing values."
        )
    if wrappers:
        lines.append(
            "Warning/note presentation definitions were absent; their argument prose "
            "was retained as labeled warnings/notes, not inferred template values."
        )
    for notice in provenance.get("source_notices", []):
        notice_key = (
            str(metadata.get("title", "")),
            json.dumps(notice, sort_keys=True, ensure_ascii=False),
        )
        if seen_notices is not None:
            if notice_key in seen_notices:
                lines.append(
                    f"Reviewed source check [{notice['id']}] applies to this chunk; "
                    "see the full check above for this article."
                )
                continue
            seen_notices.add(notice_key)
        if any(
            _published_check_covers_review(note, notice) for note in publication_notes
        ):
            lines.append(
                f"Reviewed source check [{notice['id']}; checked {notice['checked_at']}] "
                "is included in the published note above."
            )
            continue
        lines.append(
            f"Reviewed source check [{notice['id']}; checked {notice['checked_at']}]: "
            + notice["body"]
        )
        lines.append(
            "Check sources: "
            + " ; ".join(source["url"] for source in notice["sources"])
        )
    lines.append("[End added source context; original wiki chunk follows]")
    return "\n".join(lines)
