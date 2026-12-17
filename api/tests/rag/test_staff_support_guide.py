"""Private draft retrieval can recover a general guide without assuming a product."""

from unittest.mock import Mock

import pytest
from app.services.rag.document_retriever import DocumentRetriever
from app.services.rag.interfaces import RetrievedDocument

pytestmark = pytest.mark.unit


def article(title, text, key="supplement", **metadata):
    return RetrievedDocument(
        content=text,
        metadata={"type": "wiki", "title": title, "protocol": "all", **metadata},
        score=0.9,
        id=key,
    )


INSTALL = "My executable was flagged after an upgrade. Can I check it?"
CONTACT = "How do I reach my mediator about an existing case?"


def backend_with(*hits):
    backend = Mock()
    backend.retrieve_hybrid.return_value = list(hits)
    backend.retrieve_with_scores.return_value = [
        article("Trades", "Trading basics", "trade"),
        article("Offers", "Offer basics", "offer"),
    ]
    backend.retrieve_semantic_with_scores.return_value = []
    return backend


def retrieve(backend, query, *, staff=True):
    return DocumentRetriever(backend).retrieve_with_scores(
        query, detect_from_query=not staff, require_reranker_success=staff
    )


@pytest.mark.parametrize(
    ("question", "title", "body"),
    [
        (INSTALL, "Installing the application", "Check the signature first."),
        ("The installer was quarantined.", "Downloads", "Signed packages only."),
        (CONTACT, "Finding a mediator", "Get in touch with your mediator in chat."),
        (
            "Neither party nor my mediator has replied.",
            "Mediation",
            "Contact the assigned mediator.",
        ),
    ],
)
def test_one_unscored_guide_preserves_primary_hits_and_provenance(
    question, title, body
):
    hit = article(
        title, body, documentation_path="/wiki/example/", published_html_sha256="a" * 64
    )
    backend = backend_with(hit)
    docs, scores = retrieve(backend, question)
    assert [doc.metadata["_retrieved_id"] for doc in docs] == [
        "trade",
        "supplement",
        "offer",
    ]
    assert [doc.metadata["_retrieval_rank"] for doc in docs] == [0, 1, 2]
    assert scores == [0.9, 0.0, 0.9]
    assert docs[1].metadata["_score_type"] == "keyword_only"
    assert docs[1].metadata["documentation_path"] == hit.metadata["documentation_path"]
    assert (
        docs[1].metadata["published_html_sha256"]
        == hit.metadata["published_html_sha256"]
    )
    assert docs[1].page_content == body
    backend.retrieve_hybrid.assert_called_once()
    assert backend.retrieve_hybrid.call_args.kwargs == dict(
        semantic_weight=0.0,
        keyword_weight=1.0,
        k=5,
        filter_dict={"type": "wiki", "protocol": "all"},
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"type": "faq"},
        {"protocol": "bisq_easy"},
        {"private": True},
        {"audience": "internal"},
        {"public": False},
    ],
)
def test_untrusted_or_product_specific_hits_do_not_enter_supplement(changes):
    backend = backend_with(article("Downloads", "Signature verification.", **changes))
    docs, _ = retrieve(backend, INSTALL)
    assert len(docs) == 2


def test_wrong_topic_duplicate_and_failed_search_preserve_primary_hits():
    backend = backend_with(
        article("Setting up a trade", "Contact the mediator."),
        article("Mediation", "An unrelated page."),
        article("Mediation", "Contact the mediator.", "trade"),
    )
    for _ in range(2):
        docs, scores = retrieve(backend, CONTACT)
        assert [doc.page_content for doc in docs] == ["Trading basics", "Offer basics"]
        assert scores == [0.9, 0.9]
        backend.retrieve_hybrid.side_effect = TimeoutError


def test_ordinary_queries_and_public_retrieval_do_not_expand():
    backend = backend_with()
    retrieve(backend, "How do I download the app?")
    retrieve(backend, "What does a mediator do?")
    retrieve(backend, INSTALL, staff=False)
    backend.retrieve_hybrid.assert_not_called()


def test_empty_primary_search_does_not_trigger_extra_semantic_work():
    backend = backend_with(article("Downloads", "Signature verification."))
    backend.retrieve_with_scores.return_value = []
    assert retrieve(backend, INSTALL) == ([], [])
    backend.retrieve_hybrid.assert_not_called()
    backend.retrieve_semantic_with_scores.assert_not_called()


async def test_supplement_cannot_override_the_requesters_explicit_scope():
    from app.channels.staff_assist.evidence_resolver import StaffEvidenceResolver

    backend = backend_with(
        article(
            "Bisq 1 downloads",
            "Signature verification.",
            url="https://bisq.wiki/Install",
        )
    )
    docs, _ = retrieve(backend, INSTALL)
    bundle = await StaffEvidenceResolver().resolve(
        question=INSTALL, documents=docs, product="bisq2"
    )
    assert all(item.title != "Bisq 1 downloads" for item in bundle.evidence)
    assert any(item.title == "Bisq 1 downloads" for item in bundle.excluded_evidence)


def test_real_qdrant_supplement_uses_only_the_sparse_index():
    from app.services.rag.qdrant_hybrid_retriever import QdrantHybridRetriever

    client = Mock()
    client.query_points.return_value.points = []
    embeddings = Mock()
    tokenizer = Mock()
    tokenizer.tokenize_query.return_value = ([1], [1.0])
    backend = QdrantHybridRetriever(
        settings=Mock(QDRANT_COLLECTION="synthetic"),
        client=client,
        embeddings=embeddings,
        bm25_tokenizer=tokenizer,
    )
    assert DocumentRetriever(backend)._staff_support_guide(INSTALL) is None
    client.query_points.assert_called_once()
    assert client.query_points.call_args.kwargs["using"] == "sparse"
    embeddings.embed_query.assert_not_called()


def test_post_payment_block_retrieves_independent_urgent_contact_guide():
    installer = article("Installation", "Verify the signature.", "install")
    contact = article(
        "Finding a mediator",
        "An issue needing urgent attention can use Matrix.",
        "route",
    )
    backend = backend_with()
    backend.retrieve_hybrid.side_effect = [[installer], [contact]]
    docs, scores = retrieve(
        backend, "I paid. The installer was blocked. Can I check the trade?"
    )
    assert [doc.metadata["_retrieved_id"] for doc in docs] == [
        "trade",
        "install",
        "route",
        "offer",
    ]
    assert scores == [0.9, 0.0, 0.0, 0.9]
    assert [c.args[0] for c in backend.retrieve_hybrid.call_args_list] == [
        "signature files installer",
        "get in touch mediator chat",
    ]
    assert all(
        c.kwargs["semantic_weight"] == 0 for c in backend.retrieve_hybrid.call_args_list
    )


def test_failed_second_supplement_does_not_remove_first_guide():
    installer = article("Installation", "Verify the signature.", "install")
    backend = backend_with()
    backend.retrieve_hybrid.side_effect = [[installer], RuntimeError()]
    docs, _ = retrieve(backend, "I sent a payment. My installer was quarantined.")
    assert [doc.metadata["_retrieved_id"] for doc in docs] == [
        "trade",
        "install",
        "offer",
    ]
