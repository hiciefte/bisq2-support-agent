"""Published MuSig trade limits retain their own scope throughout retrieval."""

import json
from unittest.mock import Mock

import pytest
from app.services.rag.document_retriever import DocumentRetriever
from app.services.rag.interfaces import RetrievedDocument
from app.services.wiki_metadata import classify_wiki_content
from app.services.wiki_service import WikiService

pytestmark = pytest.mark.unit


@pytest.fixture
def documents(tmp_path):
    entries = [
        ("MuSig-tradelimits", "bisq2", "A 10,000 USD cryptocurrency trade limit."),
        ("Bisq Easy", "bisq2", "Bisq Easy uses reputation."),
        ("Arbitration", "bisq1", "Bisq 1 dispute resolution."),
        ("Introduction", "general", "Overview of Bisq."),
    ]
    (tmp_path / "processed_wiki.jsonl").write_text(
        "".join(
            json.dumps({"title": title, "category": category, "content": body}) + "\n"
            for title, category, body in entries
        )
    )
    return [
        RetrievedDocument.from_langchain_document(doc)
        for doc in WikiService().load_wiki_data(str(tmp_path))
    ]


def run_query(documents, query, with_scores, *, fail_filtered=False):
    def retrieve(_query, *, k, filter_dict):
        if filter_dict is None:
            return documents[:k]
        if fail_filtered:
            raise RuntimeError("filter unavailable")
        return [doc for doc in documents if doc.protocol == filter_dict["protocol"]][:k]

    backend = Mock()
    backend.retrieve.side_effect = backend.retrieve_with_scores.side_effect = retrieve
    service = DocumentRetriever(backend)
    if with_scores:
        docs, scores = service.retrieve_with_scores(query)
        assert len(scores) == len(docs)
    else:
        docs = service.retrieve_with_version_priority(query)
    return docs, service.format_documents(docs)


@pytest.mark.parametrize("with_scores", [False, True])
@pytest.mark.parametrize("fail_filtered", [False, True])
def test_musig_limits_do_not_enter_bisq_easy_search(
    documents, with_scores, fail_filtered
):
    for query in (
        "What are the Bisq Easy limits?",
        "I use Bisq Easy, not MuSig. Which limit applies?",
    ):
        docs, context = run_query(
            documents, query, with_scores, fail_filtered=fail_filtered
        )
        assert any(doc.metadata["protocol"] == "bisq_easy" for doc in docs)
        assert "10,000 USD" not in context


@pytest.mark.parametrize("with_scores", [False, True])
@pytest.mark.parametrize("fail_filtered", [False, True])
@pytest.mark.parametrize(
    "query",
    [
        "What are MuSig trade limits in Bisq 2?",
        "I use MuSig, not Bisq Easy. Which limits apply?",
        "I use MuSig; I don't use Bisq-Easy. Which limits apply?",
    ],
)
def test_explicit_musig_request_reaches_its_article(
    documents, query, with_scores, fail_filtered
):
    docs, context = run_query(
        documents,
        query,
        with_scores,
        fail_filtered=fail_filtered,
    )
    assert {doc.metadata["protocol"] for doc in docs} == {"musig", "all"}
    assert "[MuSig] [WIKI] MuSig-tradelimits" in context


@pytest.mark.parametrize("with_scores", [False, True])
def test_named_protocol_comparison_preserves_distinct_labels(documents, with_scores):
    _, context = run_query(
        documents, "Compare Bisq Easy and MuSig trade limits", with_scores
    )
    assert "[MuSig] [WIKI] MuSig-tradelimits" in context
    assert "[Bisq Easy] [WIKI] Bisq Easy" in context


@pytest.mark.parametrize(
    "title, body, expected_category, expected_protocol, label",
    [
        (
            "BSQ swaps",
            "BSQ swaps use an atomic transaction. Bisq 2 is a separate application.",
            "general",
            "all",
            "General",
        ),
        (
            "Data directory",
            "This structure is primarily based on Bisq v1. The organization in Bisq 2 may differ.",
            "bisq1",
            "multisig_v1",
            "Multisig v1",
        ),
    ],
)
def test_reviewed_article_scope_survives_old_and_new_imports(
    tmp_path, title, body, expected_category, expected_protocol, label
):
    assert classify_wiki_content(title, body) == expected_category
    # Previous snapshots stored both articles in the Bisq 2 category.
    entry = {"title": title, "category": "bisq2", "content": body}
    (tmp_path / "processed_wiki.jsonl").write_text(json.dumps(entry) + "\n")
    (document,) = WikiService().load_wiki_data(str(tmp_path))
    assert document.metadata["protocol"] == expected_protocol
    assert (
        DocumentRetriever(Mock())
        .format_documents([document])
        .startswith(f"[{label}] [WIKI] {title}")
    )
