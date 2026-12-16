"""Private handoffs and receipt recovery with no real provider or room."""

import asyncio
import json
import sqlite3
from types import SimpleNamespace as NS

import pytest
from app.channels.models import ClassificationDecision, SendResult
from app.channels.staff_assist.context_feedback import ContextFeedbackStore
from app.channels.staff_assist.context_runtime import MatrixContextRuntime

from tests.channels.test_context_conversation_runtime import (
    draft,
    event,
    gate,
    incoming,
    setup,
)
from tests.channels.test_context_feedback import feedback as shared_feedback
from tests.channels.test_context_runtime_integration import (
    STAFF_ROOM,
    context,
    no_public_delivery,
    run,
)
from tests.channels.test_context_runtime_integration import (
    runtime_case as shared_runtime_case,
)

runtime_case = shared_runtime_case
feedback = shared_feedback
pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "question,check",
    [
        ("Why did a dispute open?", "dispute notice"),
        ("My app crashed. How can I reach the mediator?", "official support route"),
        ("Someone asked for my seed phrase.", "never to share"),
        ("My payout and wallet disagree.", "trade status"),
    ],
)
async def test_withheld_high_risk_answer_gives_admin_only_checks(
    runtime_case, question, check
):
    bundle = runtime_case
    question += " Case canary-extra."
    bundle.incoming.question = question
    bundle.incoming.classification = ClassificationDecision(topic_risk="high")
    bundle.client.room_context.side_effect = lambda *a, **kw: context(body=question)
    bundle.llm.invoke.return_value.content = json.dumps(
        dict(
            action="silence",
            reason="knowledge_gap:unknown",
            source_ids=[],
            reply="",
            staff_note="",
        )
    )
    case = await run(bundle)
    metadata = case.channel_metadata
    assert metadata["context_status"] == "needs_human"
    assert metadata["context_reason"] == "knowledge_gap:unknown"
    assert check in metadata["staff_note"]
    assert "canary-extra" not in metadata["staff_note"]
    assert not metadata["staff_reply"] and not metadata["model_decision"]["staff_note"]
    assert check not in case.ai_draft_answer
    bundle.llm.invoke.assert_called_once()
    bundle.sender.assert_not_awaited()
    no_public_delivery(bundle)


@pytest.mark.parametrize("reason", ["not_request", "already_answered"])
async def test_deliberate_silence_stays_silent(runtime_case, reason):
    bundle = runtime_case
    bundle.incoming.classification = ClassificationDecision(topic_risk="high")
    bundle.llm.invoke.return_value.content = json.dumps(
        dict(action="silence", reason=reason, source_ids=[], reply="", staff_note="")
    )
    case = await run(bundle)
    assert case.channel_metadata["context_reason"] == reason
    assert not case.channel_metadata["staff_note"]
    bundle.sender.assert_not_awaited()
    no_public_delivery(bundle)


async def test_moderation_handoff_precedes_source_read_and_model(runtime_case):
    bundle = runtime_case
    bundle.incoming.question = "Please give me her home address."
    case = await run(bundle)
    assert case.channel_metadata["context_reason"] == "moderation_review_required"
    assert "moderator" in case.channel_metadata["staff_note"]
    assert not case.channel_metadata.get("staff_reply")
    bundle.client.room_context.assert_not_awaited()
    bundle.retrieve.assert_not_called()
    bundle.llm.invoke.assert_not_called()
    bundle.sender.assert_not_awaited()
    no_public_delivery(bundle)


@pytest.mark.parametrize("bad_target", [["$note"], {"event_id": "$note"}, 23])
async def test_bad_reply_target_retains_answer_without_comparison(feedback, bad_target):
    assert await feedback.store.record_answer(
        room_id="!staff:example.org",
        root_event_id="$root",
        event_id="$proposal",
        reviewer="bob",
        answer="This reply should remain visible.",
        timestamp_ms=777,
        reply_to_event_id=bad_target,
    )
    case = await feedback.repository.get_by_id(feedback.case.id)
    activity = case.channel_metadata["staff_context_thread_activity"]
    assert activity["draft_version_known"] is False
    assert activity["edit_distance"] is None
    assert activity["answer"] == "This reply should remain visible."


@pytest.mark.parametrize("update", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
async def test_receipt_survives_interrupted_projection_and_recovers_on_restart(
    runtime_case, monkeypatch, update, cancel
):
    bundle = runtime_case
    original = ContextFeedbackStore.reconcile_answers
    interrupted = False

    async def interrupt(store, case_id):
        nonlocal interrupted
        case = await bundle.repository.get_by_id(case_id)
        if len(case.channel_metadata["staff_note_history"]) == (2 if update else 1):
            interrupted = True
            if cancel:
                raise asyncio.CancelledError
            raise sqlite3.OperationalError("temporary storage failure")
        await original(store, case_id)

    monkeypatch.setattr(ContextFeedbackStore, "reconcile_answers", interrupt)

    async def send_with_early_reply(text, **kwargs):
        if not kwargs.get("thread_root_event_id"):
            return SendResult(True, "$staff-root")
        target = "$staff-update" if update else "$staff-note"
        assert await ContextFeedbackStore(bundle.repository.db_path).record_answer(
            room_id=STAFF_ROOM,
            root_event_id="$staff-root",
            event_id="$early-reply",
            reviewer="bob",
            answer=draft()["reply"],
            reply_to_event_id=target,
            timestamp_ms=777,
        )
        return SendResult(True, target)

    async def publish():
        if not update:
            bundle.sender.side_effect = send_with_early_reply
        await setup(
            bundle, [gate(["$source"]), draft(), gate(["$source", "$facts"]), draft()]
        )
        if update:
            bundle.sender.side_effect = send_with_early_reply
            await incoming(
                bundle,
                event(
                    bundle,
                    "$facts",
                    "The trade period expired and the payment was sent.",
                    relation="$source",
                ),
            )

    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await publish()
    else:
        await publish()
    assert interrupted
    case = await bundle.repository.get_by_id(1)
    meta = case.channel_metadata
    assert meta["context_status"] == "delivered"
    assert meta["conversation_draft_presented"]
    assert not meta["conversation_delivery_uncertain"]
    assert meta["conversation_running_revision"] is None
    assert meta["staff_feedback_pending"]
    assert meta["staff_context_thread_activity"]["edit_distance"] is None
    store = ContextFeedbackStore(bundle.repository.db_path)
    assert await store.pending_reconciliations("wrong-trial") == []
    assert await store.pending_reconciliations(meta["context_trial_id"]) == [1]

    monkeypatch.setattr(ContextFeedbackStore, "reconcile_answers", original)
    bundle.services["matrix_message_handler"] = NS(channel=bundle.channel)
    bundle.runtime.settings.MATRIX_SYNC_ENABLED = True
    bundle.channel.is_connected = True
    other = MatrixContextRuntime(bundle.runtime)
    try:
        await other._recover_due_conversations()
        await other.drain()
    finally:
        await other.close()
    assert await store.pending_reconciliations(meta["context_trial_id"]) == []
    repaired = await bundle.repository.get_by_id(1)
    assert (
        repaired.channel_metadata["staff_context_thread_activity"]["edit_distance"] == 0
    )
    assert bundle.llm.invoke.call_count == (4 if update else 2)
    assert bundle.sender.await_count == (3 if update else 2)
    no_public_delivery(bundle)
