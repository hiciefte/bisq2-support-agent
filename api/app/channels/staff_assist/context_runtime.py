"""Durable, staff-only Matrix context reviews.

The source room is read-only. Each eligible incident is persisted before model
work, and every send is reserved before transport. An interrupted or uncertain
attempt remains visible in Admin; it is never automatically replayed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import quote

import aiosqlite
from app.channels.models import (
    ChannelType,
    IncomingMessage,
    SendDiagnostic,
    UserContext,
)
from app.channels.plugins.matrix.context_text import context_relationships, context_text
from app.channels.plugins.matrix.room_filter import resolve_allowed_context_source_rooms
from app.channels.policy import (
    get_first_response_delay_seconds,
    get_staff_active_cooldown_seconds,
    is_staff_context_enabled,
)
from app.channels.security import PIIDetector
from app.channels.staff import resolve_channel_staff_resolver
from app.channels.staff_assist.context_conversation import (
    ConversationTurn,
    RequestSnapshot,
    StaffConversationCoordinator,
    conversation_turn,
    selected_staff_request,
)
from app.channels.staff_assist.context_feedback import (
    STAFF_CONTEXT_VERDICT_HINT,
    ContextFeedbackStore,
)
from app.channels.staff_assist.context_gate import (
    RequestAdmissionService,
    RequestGateError,
    RequestGateService,
)
from app.channels.staff_assist.context_incidents import (
    ContextIncidentStore,
    answer_fragment,
    compatible,
    context_only,
    continuation,
    diagnostic_link,
    diagnostic_progress,
    gratitude_only,
    helper_turn,
    incident_question,
    new_issue,
    quoted_question,
    speaker_labels,
)
from app.channels.staff_assist.context_retrieval import build_retrieval_query
from app.channels.staff_assist.context_trial import (
    BudgetedContextLLM,
    ContextTrial,
    ContextTrialStore,
    utc_now,
)
from app.channels.staff_assist.public_context import (
    PublicEvidence,
    RoomMessage,
    _markdown_literal,
)
from app.channels.staff_assist.staff_context import (
    StaffContextRequest,
    StaffContextService,
)
from app.channels.staff_assist.staff_prompt import STAFF_CONTEXT_PROMPT
from app.models.escalation import EscalationCreate

logger = logging.getLogger(__name__)


class PublicationSuppressed(Exception):
    """A known review/policy change stopped transport before it started."""


def matrix_link(room_id: str, event_id: str) -> str:
    return (
        "https://matrix.to/#/"
        + quote(room_id, safe="!:")
        + "/"
        + quote(event_id, safe="$:")
    )


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def sanitize_question(text: str) -> str:
    """Remove known identifiers and neutralize mentions in copied public text."""
    return PIIDetector().redact(text).replace("@", "＠").strip()


def _source_event_version(event: Any, resolver: Any, bot_user_id: str | None) -> str:
    """Bind one event's identity and authored context without keeping raw text."""
    source = getattr(event, "source", None) or {}
    content = source.get("content", {})
    sender = getattr(event, "sender", None)
    return _digest(
        {
            "event_id": getattr(event, "event_id", None),
            "sender": sender,
            "staff": resolver.is_staff(sender),
            "bot": sender == bot_user_id,
            "text": sanitize_question(context_text(event)),
            "relations": content.get("m.relates_to", {}),
            "msgtype": content.get("msgtype", "m.text"),
            "redacted": bool(source.get("unsigned", {}).get("redacted_because")),
        }
    )


@dataclass
class _SourceContextSnapshot:
    """Per-generation selection; later reads validate it without selecting anew."""

    events: dict[str, str] | None = None
    messages: tuple[RoomMessage, ...] = ()
    visible_ids: frozenset[str] = frozenset()
    confirmed_retrieval_messages: tuple[RoomMessage, ...] = ()
    staff_activity_decision: dict[str, Any] | None = None


@dataclass(frozen=True)
class _StaffActivityDecision:
    reason: Literal["staff_active", "staff_context_membership_unresolved"]
    basis: Literal[
        "incident_member",
        "native_relation",
        "escalation_service_unavailable",
        "incident_membership_unresolved",
    ]
    trigger_event_id: str


def select_public_evidence(documents: list[Any]) -> list[PublicEvidence]:
    """Use public wiki bodies only; a public-looking URL cannot bless a FAQ.

    Compiled knowledge and code evidence need claim-to-origin review and are
    deliberately excluded from this first automatic staff-context path.
    """
    from app.services.rag.canonical_fixes import canonical_url_for_metadata
    from app.services.wiki_provenance import wiki_context_notice, wiki_source_provenance
    from app.utils.wiki_url_generator import generate_wiki_url

    selected: list[PublicEvidence] = []
    seen: set[str] = set()
    for doc in documents[:32]:
        meta = getattr(doc, "metadata", {})
        if (
            not isinstance(meta, dict)
            or meta.get("type") != "wiki"
            or meta.get("audience") not in (None, "public")
            or meta.get("private") is True
            or meta.get("public") is False
        ):
            continue
        try:
            source = PublicEvidence(
                id=f"e{len(selected) + 1}",
                title=meta.get("title"),
                content=doc.page_content,
                provenance={
                    **wiki_source_provenance(meta),
                    "source_context": wiki_context_notice(meta),
                },
                url=meta.get("url")
                or canonical_url_for_metadata(meta)
                or generate_wiki_url(
                    title=meta.get("title"), section=meta.get("section")
                ),
            )
        except (TypeError, ValueError):
            continue
        key = _digest([source.content, source.url])
        if key in seen:
            continue
        selected.append(source)
        seen.add(key)
        if len(selected) == 8:
            break
    return selected


def _staff_activity_metadata(
    reason: str | None,
    messages: list[RoomMessage],
    snapshot: _SourceContextSnapshot,
    phase: Literal["pre_generation", "pre_root", "pre_note"],
) -> dict[str, Any]:
    """Record the observed staff decision separately from generation inputs."""
    if snapshot.staff_activity_decision is None:
        return {}
    # Observation-time review context, never a replacement for model-input
    # provenance or proof that an unthreaded neighbor belongs to this incident.
    return {
        "staff_activity_snapshot": [message.model_dump() for message in messages],
        "staff_activity_decision": {
            **snapshot.staff_activity_decision,
            "phase": phase,
            "final_route_reason": reason,
        },
    }


_MODERATION_HANDOFF = (
    "Ask a moderator to review the request privately. Do not identify anyone "
    "or share personal information in the room."
)


_IMPERSONATION_HANDOFF = (
    "Flag possible impersonation for moderator review. Remind the requester "
    "never to share recovery words or private keys. Do not request them as evidence."
)


def _reported_secret_request(text: str) -> bool:
    """A first-person report of solicitation needs review even without a question."""
    for clause in re.split(r"[.!?;\n]", text.casefold().replace("’", "'")):
        clause = " ".join(clause.split())
        if clause.startswith((">", "`", '"', "“")):
            continue
        match = re.search(
            r"\b(?:someone|somebody|person|user|admin(?:istrator)?|moderator|"
            r"support|agent|helper|scammer|impersonator|stranger|message|dm|"
            r"they|he|she|i (?:was|am|got))\b"
            r"(?:\s+(?:has|had|just|privately|also|is|was|been|recently|directly)){0,4}"
            r"\s+(?:asked|asking|requested|requesting|demanded|demanding|told)"
            r"(?: me)?(?: for| to (?:share|send|paste|give|reveal|provide|disclose)"
            r"(?: them| him| her)?)? my (?:wallet )?"
            r"(?:seed(?: phrase| words?)?|recovery (?:phrase|words?)|"
            r"mnemonic(?: phrase)?|private keys?)\b",
            clause,
        )
        # A refusal after the solicitation does not negate the report.
        if match and not re.search(
            r"\b(?:if|suppose|hypothetically|no|nobody|never|not|\w+n't)\b",
            clause[: match.start()],
        ):
            return True
    return False


def _review_handoff(question: str, *, at_risk: bool) -> str:
    """Fixed Admin-only checks for withheld drafts. Never echo user or model text."""
    if not at_risk:
        return ""
    if re.search(
        r"\b(?:seed (?:words?|phrase)|private keys?|impersonat\w*|scam)\b",
        question,
        re.I,
    ):
        return _IMPERSONATION_HANDOFF
    if re.search(r"\b(?:disputes?|mediat\w*|arbitrat\w*)\b", question, re.I):
        return (
            "Check whether the requester can open the trade and read any dispute notice. "
            "If the app is inaccessible, verify the official support route for their "
            "version. Do not infer the cause or promise an outcome."
        )
    return (
        "Confirm the application, trade status and expected result without asking "
        "for private details. Verify the discrepancy before suggesting any funds movement."
    )


class ContextReviewStore:
    """Atomic claims and snapshots alongside the existing escalation records."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path

    async def reserve(self, case_id: int) -> bool:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "CREATE TABLE IF NOT EXISTS matrix_context_attempts "
                "(escalation_id INTEGER PRIMARY KEY REFERENCES escalations(id) "
                "ON DELETE CASCADE, reserved_at TEXT NOT NULL)"
            )
            cursor = await db.execute(
                "INSERT OR IGNORE INTO matrix_context_attempts VALUES (?, ?)",
                (case_id, datetime.now(timezone.utc).isoformat()),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def update(
        self,
        case_id: int,
        *,
        status: str | None = None,
        reason: str | None = None,
        answer: str | None = None,
        sources: list[dict[str, Any]] | None = None,
        expected_revision: int | None = None,
        **metadata: Any,
    ) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                "SELECT channel_metadata, status FROM escalations WHERE id=?",
                (case_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                raise RuntimeError("Context case no longer exists")
            merged = json.loads(row[0] or "{}")
            # A source change can arrive while a verified report waits for
            # this write lock. Only the worker holding this revision can route it.
            if expected_revision is not None and (
                row[1] not in {"pending", "in_review"}
                or merged.get("conversation_revision") != expected_revision
                or merged.get("conversation_running_revision") != expected_revision
                or merged.get("conversation_admission_pending")
                or merged.get("conversation_resolved")
                or merged.get("conversation_delivery_uncertain")
                or merged.get("conversation_staff_replied")
                or merged.get("conversation_staff_replied_after_draft")
            ):
                return
            merged.update(metadata)
            if status is not None:
                merged["context_status"] = status
            if reason is not None:
                merged["context_reason"] = reason
            merged["context_updated_at"] = datetime.now(timezone.utc).isoformat()
            await db.execute(
                "UPDATE escalations SET channel_metadata=?, routing_reason=COALESCE(?, routing_reason), "
                "ai_draft_answer=COALESCE(?, ai_draft_answer), "
                "sources=COALESCE(?, sources) WHERE id=?",
                (
                    json.dumps(merged),
                    reason,
                    answer,
                    json.dumps(sources) if sources is not None else None,
                    case_id,
                ),
            )
            await db.commit()


class MatrixContextRuntime:
    """Generate one cited note, persist it, and publish only a staff thread."""

    CONTEXT_READ_TIMEOUT_SECONDS = 30.0
    RECOVERY_INTERVAL_SECONDS = 30.0
    PRETRANSPORT_REFUSALS = frozenset(
        {
            "matrix_channel_inactive",
            "staff_context_disabled",
            "staff_context_destination_changed",
            "staff_context_destination_invalid",
            "staff_context_content_invalid",
            "staff_context_thread_invalid",
            "staff_context_case_changed",
            "matrix_client_unavailable",
            "staff_context_room_state_unavailable",
        }
    )

    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        from app.services.bisq_network_status_service import BisqNetworkStatusService

        self._network_status_service = BisqNetworkStatusService()
        self._tasks: set[asyncio.Task] = set()
        self._intake_lock = asyncio.Lock()
        self._active_cases: set[int] = set()
        self._closed = False
        self._trial = ContextTrial.from_settings(runtime.settings)
        self._expiry_task: asyncio.Task | None = None
        self._recovery_task: asyncio.Task | None = None
        self._conversations: StaffConversationCoordinator | None = None
        self._request_snapshots: dict[int, RequestSnapshot] = {}
        self._conversation_workers: dict[int, asyncio.Task[Any]] = {}
        self._conversation_channel: Any = None

    def start(self) -> None:
        """Accept new events after shutdown without replaying reserved cases."""
        if self._closed and any(not task.done() for task in self._tasks):
            raise RuntimeError("Context workers have not finished stopping")
        self._closed = False
        self._schedule_expiry()
        if (
            self._trial
            and self._trial.spend_bounded
            and (self._recovery_task is None or self._recovery_task.done())
        ):
            self._recovery_task = asyncio.create_task(self._recover_waiting_requests())

    async def _recover_waiting_requests(self) -> None:
        while not self._closed:
            try:
                await self._recover_due_conversations()
            except Exception:
                logger.exception("Could not recover waiting Matrix requests")
            await asyncio.sleep(self.RECOVERY_INTERVAL_SECONDS)

    async def _recover_due_conversations(self) -> None:
        # The live subscription owns the channel, even before its first message.
        handler = self.runtime.resolve_optional("matrix_message_handler")
        channel = getattr(handler, "channel", None)
        policy = self.runtime.resolve_optional("channel_autoresponse_policy_service")
        if (
            self._closed
            or not getattr(channel, "is_connected", False)
            or not getattr(self.runtime.settings, "MATRIX_SYNC_ENABLED", False)
            or not is_staff_context_enabled(policy, "matrix")
            or not self._trial
            or self._trial.reason()
        ):
            return
        rooms = resolve_allowed_context_source_rooms(self.runtime.settings)
        coordinator = self._conversation_coordinator()
        for snapshot in await coordinator.due(now_ms=int(utc_now().timestamp() * 1000)):
            if len(self._tasks) >= 100:
                break  # Leave excess work eligible for the next scan.
            if snapshot.room_id in rooms:
                await self._start_conversation_worker(snapshot.case_id, channel)
        # A receipt is durable even if shutdown or a storage outage interrupted
        # feedback projection. Repair only this trial, without replaying delivery.
        feedback = ContextFeedbackStore(coordinator.db_path)
        for case_id in await feedback.pending_reconciliations(self._trial.trial_id):
            await self._reconcile_note_answers(case_id)

    def _schedule_expiry(self) -> None:
        if self._trial and (self._expiry_task is None or self._expiry_task.done()):
            self._expiry_task = asyncio.create_task(self._expire_trial())

    async def _expire_trial(self) -> None:
        assert self._trial is not None
        await asyncio.sleep(max(0, (self._trial.end_at - utc_now()).total_seconds()))
        policy = self.runtime.resolve_optional("channel_autoresponse_policy_service")
        try:
            if policy is not None:
                policy.set_policy("matrix", generation_enabled=False, enabled=False)
        except Exception:
            logger.exception("Could not persist Matrix trial expiry policy")
        finally:
            await self.close()

    def _trial_store(self) -> ContextTrialStore:
        assert self._trial is not None
        service = self.runtime.resolve_optional("escalation_service")
        return ContextTrialStore(service.repository.db_path, self._trial)

    async def _trial_reason(self, case_id: int | None = None) -> str | None:
        if self._trial is None:
            return "context_trial_budget_required"
        if self._closed:
            return "context_trial_stopped"
        try:
            current = ContextTrial.from_settings(self.runtime.settings)
        except (TypeError, ValueError):
            return "context_trial_configuration_changed"
        if current != self._trial:
            return "context_trial_configuration_changed"
        return await self._trial_store().check(case_id)

    async def check_trial_delivery(self, transaction_id: str) -> str | None:
        """Called again inside the publisher lifecycle lock before transport."""
        match = re.fullmatch(r"context-(\d+)-(?:root|note|update)", transaction_id)
        if match is None:
            return "context_trial_case_not_reserved"
        case_id = int(match.group(1))
        reason = await self._trial_reason(case_id)
        if reason:
            return reason
        if self._closed or not await self._case_is_open(case_id):
            return "staff_context_case_changed"
        return None

    async def drain(self) -> None:
        """Wait for in-flight work (used by deterministic integration tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks))

    async def close(self) -> None:
        """Stop workers; persisted interrupted cases remain available in Admin."""
        self._closed = True
        expiry = self._expiry_task
        if expiry is not None and expiry is not asyncio.current_task():
            expiry.cancel()
            await asyncio.gather(expiry, return_exceptions=True)
        if self._recovery_task is not None:
            self._recovery_task.cancel()
            await asyncio.gather(self._recovery_task, return_exceptions=True)
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def process(self, incoming: Any, channel: Any) -> bool:
        if self._trial and self._trial.spend_bounded:
            return await self._process_conversation(incoming, channel)
        # The coordinator's room/user accumulation is durable here in the Admin
        # case. Serializing only intake prevents two callbacks creating roots.
        async with self._intake_lock:
            return await self._process_incident(incoming, channel)

    def _conversation_coordinator(self) -> StaffConversationCoordinator:
        service = self.runtime.resolve_optional("escalation_service")
        policy = self.runtime.resolve_optional("channel_autoresponse_policy_service")
        if self._conversations is None:
            self._conversations = StaffConversationCoordinator(
                service,
                self._trial.trial_id,
                first_response_delay_seconds=get_first_response_delay_seconds(
                    policy, "matrix"
                ),
            )
        self._conversations.delay_ms = int(
            get_first_response_delay_seconds(policy, "matrix") * 1000
        )
        return self._conversations

    async def observe_source_event(
        self, room_id: str, event: Any, channel: Any, *, is_staff: bool
    ) -> None:
        """Retain real subscription turns; never fetch history on a timer."""
        if not self._trial or not self._trial.spend_bounded or self._closed:
            return
        policy = self.runtime.resolve_optional("channel_autoresponse_policy_service")
        if not is_staff_context_enabled(
            policy, "matrix"
        ) or room_id not in resolve_allowed_context_source_rooms(self.runtime.settings):
            return
        try:
            turn = conversation_turn(room_id, event, is_staff=is_staff)
        except ValueError:
            return
        try:
            await self._ingest_conversation(turn, channel)
        except ValueError:
            logger.warning(
                "Rejected Matrix context observation event=%s", turn.event_id
            )

    async def _ingest_conversation(self, turn: ConversationTurn, channel: Any) -> None:
        if await self._trial_reason():
            return
        if turn.timestamp_ms < int(self._trial.start_at.timestamp() * 1000):
            return
        if channel is not None:
            self._conversation_channel = channel
        channel = channel or self._conversation_channel
        result = await self._capture_conversation_turn(turn)
        if channel is None:
            return
        for case_id in result.affected_case_ids:
            await self._start_conversation_worker(case_id, channel)
        self._schedule_expiry()

    async def _start_conversation_worker(self, case_id: int, channel: Any) -> None:
        if case_id in self._active_cases or self._closed:
            return
        if len(self._tasks) >= 100:
            coordinator = self._conversation_coordinator()
            await ContextReviewStore(coordinator.db_path).update(
                case_id, status="needs_human", reason="context_capacity_reached"
            )
            return
        self._active_cases.add(case_id)
        task = asyncio.create_task(self._run_conversation(case_id, channel))
        self._conversation_workers[case_id] = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _capture_conversation_turn(
        self, turn: ConversationTurn, *, allow_new: bool = True
    ) -> Any:
        """Order event persistence with the existing final delivery boundary."""
        coordinator = self._conversation_coordinator()
        service = coordinator.service
        async with self._intake_lock:
            locks = []
            try:
                # A neighbor can change attribution for any open room request.
                # Stable lock order also serializes with Admin review actions.
                for row in await coordinator._rows(turn.room_id):
                    lock = await service._acquire_delivery_lock(row["id"])
                    locks.append((row["id"], lock))
                return await coordinator.ingest(
                    turn, now_ms=int(utc_now().timestamp() * 1000), allow_new=allow_new
                )
            finally:
                for case_id, lock in reversed(locks):
                    await service._release_delivery_lock(case_id, lock)

    async def _process_conversation(self, incoming: Any, channel: Any) -> bool:
        policy = self.runtime.resolve_optional("channel_autoresponse_policy_service")
        room_id = incoming.channel_metadata.get("room_id", "")
        if not is_staff_context_enabled(
            policy, "matrix"
        ) or room_id not in resolve_allowed_context_source_rooms(self.runtime.settings):
            return False
        raw = incoming.channel_metadata.get("conversation_turn")
        if isinstance(raw, dict):
            try:
                turn = ConversationTurn.from_dict(raw)
            except (TypeError, ValueError):
                return False
            if (
                turn.room_id != room_id
                or turn.event_id != incoming.message_id
                or turn.sender_id != incoming.user.user_id
                or turn.is_staff
                or turn.is_bot
            ):
                return False
        else:
            # Non-Matrix callers/tests must provide a server timestamp explicitly.
            timestamp = incoming.channel_metadata.get("timestamp_ms")
            if type(timestamp) is not int:
                return False
            turn = ConversationTurn(
                room_id,
                incoming.message_id,
                incoming.user.user_id,
                timestamp,
                sanitize_question(incoming.question),
                **{
                    key: incoming.channel_metadata[key]
                    for key in (
                        "reply_to_event_id",
                        "thread_root_event_id",
                        "replaces_event_id",
                    )
                    if incoming.channel_metadata.get(key)
                },
            )
        await self._ingest_conversation(turn, channel)
        return False

    async def _verify_conversation_anchor(
        self, snapshot: RequestSnapshot
    ) -> str | None:
        """Check the fresh anchor; old captured turns need not fit on this page."""
        anchor = snapshot.anchor
        if anchor is None:
            return "conversation_no_text_anchor"
        client = self.runtime.resolve_optional("matrix_client")
        resolver = resolve_channel_staff_resolver(self.runtime, "matrix")
        if client is None or resolver is None:
            return "source_unavailable"
        try:
            response = await asyncio.wait_for(
                client.room_context(snapshot.room_id, anchor.event_id, limit=40),
                timeout=self.CONTEXT_READ_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            return "source_context_timeout"
        event = getattr(response, "event", None)
        if event is None or getattr(event, "event_id", None) != anchor.event_id:
            return "source_unavailable"
        coordinator = self._conversation_coordinator()
        try:
            current_anchor = conversation_turn(snapshot.room_id, event, is_staff=False)
        except ValueError:
            await coordinator.invalidate_visible_event(snapshot, anchor.event_id)
            return "source_changed_or_redacted"
        if (
            current_anchor.sender_id != anchor.sender_id
            or current_anchor.text != anchor.text
            or current_anchor.non_text != anchor.non_text
        ):
            await coordinator.invalidate_visible_event(snapshot, anchor.event_id)
            return "source_changed_or_redacted"
        observed = getattr(event, "server_timestamp", None)
        if type(observed) is not int or observed != anchor.timestamp_ms:
            await coordinator.invalidate_visible_event(snapshot, anchor.event_id)
            return "source_changed_or_redacted"
        timeline = [
            *list(reversed(getattr(response, "events_before", []) or [])),
            event,
            *(getattr(response, "events_after", []) or []),
        ]
        retained = {turn.event_id: turn for turn in snapshot.turns}
        case = await coordinator.service.repository.get_by_id(snapshot.case_id)
        original_ids = {
            turn.replaces_event_id for turn in snapshot.turns if turn.replaces_event_id
        }
        # The projected edit alone cannot establish that its original survives.
        # Compare originals only when visible on this same bounded page.
        originals = (
            {
                item["event_id"]: ConversationTurn.from_dict(item)
                for item in (case.channel_metadata or {}).get(
                    "conversation_exchange", []
                )
                if item["event_id"] in original_ids
            }
            if case
            else {}
        )
        retained.update(originals)
        # Supplement only this existing bounded anchor read. No pagination or
        # expanded room capture, and no new cases from historical neighbors.
        for item in timeline:
            sender = str(getattr(item, "sender", ""))
            try:
                turn = conversation_turn(
                    snapshot.room_id,
                    item,
                    is_staff=resolver.is_staff(sender),
                    is_bot=sender == getattr(client, "user_id", None),
                )
            except ValueError:
                invalid_id = getattr(item, "event_id", None)
                if invalid_id in retained:
                    await coordinator.invalidate_visible_event(snapshot, invalid_id)
                    return "source_changed_or_redacted"
                continue
            previous = retained.get(turn.event_id)
            source = getattr(item, "source", None) or {}
            unsigned = source.get("unsigned", {}) if isinstance(source, dict) else {}
            observed_redaction = isinstance(unsigned, dict) and bool(
                unsigned.get("redacted_because")
            )
            if previous is not None and (
                observed_redaction
                or previous.sender_id != turn.sender_id
                or previous.timestamp_ms != turn.timestamp_ms
                or previous.text != turn.text
                or previous.non_text != turn.non_text
                or (
                    not previous.replaces_event_id
                    and (
                        previous.reply_to_event_id != turn.reply_to_event_id
                        or previous.thread_root_event_id != turn.thread_root_event_id
                    )
                )
                or previous.replaces_event_id != turn.replaces_event_id
            ):
                await coordinator.invalidate_visible_event(snapshot, turn.event_id)
                return "source_changed_or_redacted"
            if (
                self._trial.start_at.timestamp() * 1000
                <= turn.timestamp_ms
                <= utc_now().timestamp() * 1000
            ):
                await self._capture_conversation_turn(turn, allow_new=False)
        return (
            None if await coordinator.is_current(snapshot) else "conversation_changed"
        )

    async def _run_request_admission(self, case_id: int, channel: Any) -> bool:
        coordinator = self._conversation_coordinator()
        policy = self.runtime.resolve_optional("channel_autoresponse_policy_service")
        while not self._closed:
            snapshot = await coordinator.snapshot(
                case_id, now_ms=int(utc_now().timestamp() * 1000)
            )
            if snapshot.kind != "admission":
                return True
            wait = (
                snapshot.last_requester_at_ms
                + coordinator.delay_ms
                - int(utc_now().timestamp() * 1000)
            ) / 1000
            if wait > 0:
                await asyncio.sleep(wait)
                continue
            if not await coordinator.claim(snapshot):
                latest = await coordinator.service.repository.get_by_id(case_id)
                metadata = latest.channel_metadata or {} if latest else {}
                if (
                    metadata.get("conversation_admission_pending")
                    and metadata.get("conversation_admission_revision")
                    != snapshot.revision
                    and metadata.get("conversation_admission_running_revision") is None
                    and not metadata.get("conversation_admission_uncertain")
                    and not metadata.get("conversation_delivery_uncertain")
                    and metadata.get("conversation_admission_last_gate_revision", -1)
                    < metadata.get("conversation_admission_revision", 0)
                ):
                    continue
                return False
            uncertain = False
            classification_dispatched = False
            llm = BudgetedContextLLM(
                self._trial_store(),
                self.runtime.rag_service.llm,
                case_id,
                kind="gate",
                call_id=snapshot.version,
                before_call=lambda: (
                    "review_or_policy_changed"
                    if self._closed or not is_staff_context_enabled(policy, "matrix")
                    else coordinator.admission_call_guard(snapshot)
                ),
                before_provider=lambda: (
                    "review_or_policy_changed"
                    if self._closed or not is_staff_context_enabled(policy, "matrix")
                    else coordinator.admission_call_guard(snapshot)
                ),
            )
            service = RequestAdmissionService(llm)
            result = None
            try:
                reason = (
                    await self._trial_reason()
                    or await self._verify_conversation_anchor(snapshot)
                )
                if reason:
                    if reason == "conversation_changed":
                        continue
                    await coordinator.record_admission(
                        snapshot, failure={"reason": reason, "model_called": False}
                    )
                    if (
                        reason == "source_changed_or_redacted"
                        and not await coordinator.is_current(snapshot)
                    ):
                        # The bounded source check removed evidence and advanced
                        # this candidate. Release the old claim in finally.
                        continue
                    return reason == "conversation_no_text_anchor"
                classification_dispatched = True
                decision = await asyncio.to_thread(service.classify, snapshot)
                reason = await self._trial_reason() or (
                    "review_or_policy_changed"
                    if self._closed or not is_staff_context_enabled(policy, "matrix")
                    else None
                )
                if reason:
                    await coordinator.record_admission(
                        snapshot,
                        failure={
                            "reason": reason,
                            "model_called": llm.started,
                            "completed_decision": decision.model_dump(),
                            "usage": service.usage,
                        },
                    )
                    return False
                result = await coordinator.record_admission(
                    snapshot, decision, usage=service.usage
                )
            except asyncio.CancelledError:
                # A dispatched worker can cross the provider boundary after the
                # coroutine is cancelled. Its outcome needs reconciliation.
                uncertain = classification_dispatched or llm.started
                raise
            except Exception as exc:
                uncertain = llm.started and not isinstance(exc, RequestGateError)
                await coordinator.record_admission(
                    snapshot,
                    failure={
                        "reason": (
                            llm.reason or str(exc)
                            if isinstance(exc, RequestGateError)
                            else llm.reason or "request_admission_unavailable"
                        ),
                        "raw_output": getattr(exc, "raw", None),
                        "usage": service.usage,
                        "model_called": llm.started,
                        "uncertain": uncertain,
                    },
                )
                if not llm.started and llm.reason == "request_admission_changed":
                    continue
                return False
            finally:
                await coordinator.finish(snapshot, uncertain=uncertain)
            if result and result.created:
                await self._start_conversation_worker(result.case_id, channel)
                # Promotion settles the boundary, not the parent's unanswered
                # request. Its existing worker must recheck ordinary eligibility.
                return True
            if result and not result.created:
                current = await coordinator.service.repository.get_by_id(case_id)
                if not (current.channel_metadata or {}).get(
                    "conversation_admission_pending"
                ):
                    return True

        return False

    async def _run_conversation(self, case_id: int, channel: Any) -> None:
        coordinator = self._conversation_coordinator()
        store = ContextReviewStore(coordinator.db_path)
        claimed: RequestSnapshot | None = None
        try:
            while not self._closed:
                case = await coordinator.service.repository.get_by_id(case_id)
                metadata = case.channel_metadata or {}
                if metadata.get("conversation_admission_pending"):
                    resume_request = await self._run_request_admission(case_id, channel)
                    if not resume_request:
                        return
                    current = await coordinator.service.repository.get_by_id(case_id)
                    current_meta = current.channel_metadata or {}
                    if current_meta.get("conversation_admission_pending"):
                        return
                    continue
                if (
                    case.status.value not in {"pending", "in_review"}
                    or metadata.get("conversation_resolved")
                    or metadata.get("conversation_delivery_uncertain")
                    or metadata.get("conversation_staff_replied_after_draft")
                    or metadata.get("conversation_generation_count", 0) >= 2
                ):
                    return
                if metadata.get("conversation_revision", 0) <= metadata.get(
                    "conversation_last_gate_revision", -1
                ):
                    return
                wait = (
                    metadata.get("conversation_last_requester_at_ms", 0)
                    + coordinator.delay_ms
                    - int(utc_now().timestamp() * 1000)
                ) / 1000
                if wait > 0:
                    await asyncio.sleep(wait)
                    continue
                snapshot = await coordinator.snapshot(
                    case_id, now_ms=int(utc_now().timestamp() * 1000)
                )
                if snapshot.kind == "admission":
                    continue
                if (
                    snapshot.last_requester_at_ms + coordinator.delay_ms
                    > snapshot.observed_at_ms
                ):
                    continue
                if not await coordinator.claim(snapshot):
                    latest = await coordinator.service.repository.get_by_id(case_id)
                    latest_meta = latest.channel_metadata or {}
                    if latest_meta.get("conversation_running_revision") is None and (
                        latest_meta.get("conversation_revision") != snapshot.revision
                        or latest_meta.get("conversation_last_requester_at_ms", 0)
                        + coordinator.delay_ms
                        > snapshot.observed_at_ms
                        or latest_meta.get("conversation_admission_pending")
                    ):
                        continue
                    return
                claimed = snapshot
                reason = (
                    await self._trial_reason()
                    or await self._verify_conversation_anchor(snapshot)
                )
                if reason:
                    if reason != "conversation_changed":
                        await store.update(
                            case_id,
                            status="deferred",
                            reason=reason,
                            conversation_last_gate_revision=snapshot.revision,
                        )
                    await coordinator.finish(snapshot)
                    claimed = None
                    if reason == "conversation_changed":
                        continue
                    return
                readiness = coordinator.request_call_guard(
                    snapshot, now_ms=int(utc_now().timestamp() * 1000)
                )
                if readiness in {
                    "conversation_changed",
                    "conversation_quiet_period_restarted",
                }:
                    await coordinator.finish(snapshot)
                    claimed = None
                    continue
                policy = self.runtime.resolve_optional(
                    "channel_autoresponse_policy_service"
                )
                # Only the verified requester's current, sanitized anchor is
                # eligible. Neither neighboring messages nor model text can
                # trigger this private escalation or become its contents.
                anchor = snapshot.anchor
                if (
                    anchor is not None
                    and not self._closed
                    and is_staff_context_enabled(policy, "matrix")
                    and _reported_secret_request(anchor.text)
                ):
                    await store.update(
                        case_id,
                        status="needs_human",
                        reason="moderation_review_required",
                        expected_revision=snapshot.revision,
                        staff_note=_IMPERSONATION_HANDOFF,
                        conversation_last_gate_revision=snapshot.revision,
                        conversation_gate_call_status="not_started",
                        # A follow-up report did not erase a previous draft.
                        model_called=metadata.get("model_called", False),
                        model_call_status=metadata.get(
                            "model_call_status", "not_started"
                        ),
                    )
                    await coordinator.finish(snapshot)
                    claimed = None
                    continue
                gate_llm = BudgetedContextLLM(
                    self._trial_store(),
                    self.runtime.rag_service.llm,
                    case_id,
                    kind="gate",
                    call_id=snapshot.version,
                    before_call=lambda: (
                        "review_or_policy_changed"
                        if self._closed
                        or not is_staff_context_enabled(policy, "matrix")
                        else coordinator.request_call_guard(
                            snapshot, now_ms=int(utc_now().timestamp() * 1000)
                        )
                    ),
                    before_provider=lambda: (
                        "review_or_policy_changed"
                        if self._closed
                        or not is_staff_context_enabled(policy, "matrix")
                        else coordinator.request_call_guard(
                            snapshot, now_ms=int(utc_now().timestamp() * 1000)
                        )
                    ),
                )
                gate = RequestGateService(gate_llm)
                try:
                    decision = await asyncio.to_thread(gate.classify, snapshot)
                except Exception as exc:
                    if not gate_llm.started and gate_llm.reason in {
                        "conversation_changed",
                        "conversation_quiet_period_restarted",
                    }:
                        await coordinator.finish(snapshot)
                        claimed = None
                        continue
                    await store.update(
                        case_id,
                        status="needs_human",
                        reason=gate_llm.reason
                        or (
                            str(exc)
                            if isinstance(exc, RequestGateError)
                            else "conversation_gate_unavailable"
                        ),
                        conversation_last_gate_revision=snapshot.revision,
                        conversation_gate_error=getattr(exc, "raw", None),
                        conversation_gate_usage=gate.usage,
                        conversation_gate_call_status=(
                            "outcome_unknown"
                            if gate_llm.started
                            and not isinstance(exc, RequestGateError)
                            else "completed" if gate_llm.started else "not_started"
                        ),
                    )
                    await coordinator.finish(snapshot)
                    claimed = None
                    if (
                        not gate_llm.started
                        and gate_llm.reason == "conversation_changed"
                    ):
                        continue
                    return
                if not await coordinator.record_gate(snapshot, decision):
                    await coordinator.finish(snapshot)
                    claimed = None
                    continue
                await store.update(
                    case_id,
                    conversation_gate_usage=gate.usage,
                    conversation_gate_call_status="completed",
                    conversation_coverage="subscription_history_plus_bounded_anchor_check",
                    conversation_omitted_event_ids=list(snapshot.omitted_event_ids),
                )
                if not snapshot.should_draft(decision):
                    await store.update(
                        case_id,
                        status="needs_human",
                        reason=(
                            "conversation_" + decision.category
                            if decision.category != "unanswered_support_request"
                            else "conversation_no_material_change"
                        ),
                        model_called=(
                            False
                            if not metadata.get("conversation_generation_count")
                            else metadata.get("model_called")
                        ),
                    )
                    await coordinator.finish(snapshot)
                    claimed = None
                    continue
                request = selected_staff_request(snapshot, decision, [])
                anchor = snapshot.anchor
                if anchor is None:
                    # The same immutable snapshot was verified before the gate.
                    raise ValueError("conversation_no_text_anchor")
                incoming = IncomingMessage(
                    message_id=anchor.event_id,
                    channel=ChannelType.MATRIX,
                    question=anchor.text,
                    user=UserContext(
                        user_id=anchor.sender_id,
                        session_id=None,
                        channel_user_id=None,
                        auth_token=None,
                    ),
                    channel_signature=None,
                    channel_metadata={"room_id": snapshot.room_id},
                ).model_copy(
                    update={
                        "channel_metadata": {
                            "room_id": snapshot.room_id,
                            "conversation_snapshot": snapshot,
                            "conversation_decision": decision,
                            "incident_high_risk": request.high_risk_action,
                        }
                    }
                )
                self._request_snapshots[case_id] = snapshot
                delivered = await self._prepare_and_publish(
                    incoming, channel, case_id, store, request.question, policy
                )
                await coordinator.record_withheld(snapshot)
                current = await coordinator.service.repository.get_by_id(case_id)
                uncertain = (current.channel_metadata or {}).get(
                    "context_status"
                ) == "delivery_uncertain"
                await coordinator.finish(snapshot, uncertain=uncertain)
                claimed = None
                if self._request_snapshots.get(case_id) is snapshot:
                    self._request_snapshots.pop(case_id, None)
                if delivered:
                    # Cancellation of feedback work must never undo a settled send.
                    await self._reconcile_note_answers(case_id)
        except asyncio.CancelledError:
            if claimed is not None:
                await coordinator.finish(claimed, uncertain=True)
                await store.update(
                    case_id,
                    status="delivery_uncertain",
                    reason="processing_interrupted_review_required",
                )
            raise
        except Exception:
            logger.exception("Staff conversation failed for case=%s", case_id)
            if claimed is not None:
                await coordinator.finish(claimed, uncertain=True)
            await store.update(
                case_id, status="needs_human", reason="conversation_processing_failed"
            )
        finally:
            if claimed is not None and self._request_snapshots.get(case_id) is claimed:
                self._request_snapshots.pop(case_id, None)
            if self._conversation_workers.get(case_id) is asyncio.current_task():
                self._conversation_workers.pop(case_id, None)
                self._active_cases.discard(case_id)

    async def _publish_conversation_update(
        self,
        *,
        case_id: int,
        channel: Any,
        note: str,
        preview: Any,
        store: ContextReviewStore,
        staff_room: str,
        incoming: Any,
        source_snapshot: Any,
    ) -> bool:
        case = await self.runtime.resolve_optional(
            "escalation_service"
        ).repository.get_by_id(case_id)
        metadata = case.channel_metadata or {}
        if metadata.get("conversation_update_delivery_attempted"):
            return False
        root_id = metadata["staff_root_event_id"]
        await store.update(
            case_id,
            status="delivery_pending",
            reason="staff_update_reserved",
            conversation_update_delivery_attempted=True,
            staff_update_transaction_id=f"context-{case_id}-update",
            staff_update_content=note,
        )
        try:
            _, reason = await self._read_source(incoming, snapshot=source_snapshot)
            if reason:
                raise PublicationSuppressed(reason)
            result = await self._send_if_open(
                case_id,
                channel,
                note,
                store=store,
                phase="update",
                thread_root_event_id=root_id,
                transaction_id=f"context-{case_id}-update",
                expected_room_id=staff_room,
            )
            event_id = getattr(result, "external_message_id", None)
            if not result or not event_id:
                raise RuntimeError("Staff update outcome unavailable")
            latest = await self.runtime.resolve_optional(
                "escalation_service"
            ).repository.get_by_id(case_id)
            history = list(
                (latest.channel_metadata or {}).get("staff_note_history", [])
            )
            history.append(
                {
                    "event_id": event_id,
                    "reply": preview.decision.reply,
                    "version": 1,
                    "acknowledged_at_ms": int(utc_now().timestamp() * 1000),
                }
            )
            await store.update(
                case_id,
                status="delivered",
                reason="staff_context_updated",
                staff_note_event_id=event_id,
                staff_note_content=note,
                staff_note_delivery=(latest.channel_metadata or {}).get(
                    "staff_update_delivery"
                ),
                staff_note_history=history,
                staff_feedback_pending=True,
            )
            if incoming.channel_metadata.get("conversation_snapshot"):
                await self._conversation_coordinator().record_delivery(
                    incoming.channel_metadata["conversation_snapshot"]
                )
            return True
        except PublicationSuppressed as exc:
            await store.update(
                case_id, status="deferred", reason=str(exc) or "review_changed"
            )
            return False
        except Exception:
            await store.update(
                case_id,
                status="delivery_uncertain",
                reason="staff_update_requires_reconciliation",
            )
            return False

    async def _process_incident(self, incoming: Any, channel: Any) -> bool:
        """Persist incident membership or bounded review intake before generation."""
        if self._closed:
            return False
        policy_service = self.runtime.resolve_optional(
            "channel_autoresponse_policy_service"
        )
        if not is_staff_context_enabled(policy_service, "matrix"):
            return False
        room_id = incoming.channel_metadata.get("room_id", "")
        if room_id not in resolve_allowed_context_source_rooms(self.runtime.settings):
            return False
        service = self.runtime.resolve_optional("escalation_service")
        if service is None:
            logger.error("Matrix context requires durable Admin escalations")
            return False
        question = sanitize_question(incoming.question)
        incidents = ContextIncidentStore(service.repository.db_path)
        case_id, duplicate = await incidents.find(
            incoming, self._trial.trial_id if self._trial else None
        )
        if case_id is not None:
            activated = False
            if not duplicate:
                # Order: intake lock, per-case delivery lock, then DB write.
                # The final publication decision and transport own this same
                # lock, so an append cannot commit between their last read and
                # send. An update arriving after that boundary waits for the
                # in-flight result and is retained for review, never replayed.
                lock = await service._acquire_delivery_lock(case_id)
                try:
                    activated = await incidents.append(
                        case_id,
                        incoming,
                        question,
                        worker_active=case_id in self._active_cases,
                    )
                finally:
                    await service._release_delivery_lock(case_id, lock)
            if activated:
                await self._start_case(
                    incoming, channel, case_id, question, policy_service
                )
            return False
        # Detached edits, counts, offers and acknowledgments are not incidents.
        # Non-question inputs still reach this path so they can enrich a known
        # incident even when the shared prefilter would discard them.
        if incoming.channel_metadata.get("replaces_event_id") or context_only(question):
            return False
        classification = getattr(incoming, "classification", None)
        progress_update = diagnostic_progress(question)
        if (
            classification is not None
            and not classification.should_process
            and not progress_update
        ):
            return False
        if progress_update:
            review_case = await incidents.progress_review_case(
                incoming, self._trial.trial_id if self._trial else None
            )
            if review_case is not None:
                lock = await service._acquire_delivery_lock(review_case)
                try:
                    await incidents.append(review_case, incoming, question)
                finally:
                    await service._release_delivery_lock(review_case, lock)
                return False
        # Do not assume a native reply is standalone when its incident was not
        # captured: the reply fallback has already been removed from its text.
        # Preserve the missing relationship for Admin instead of spending a
        # reservation on a guessed referent. Keep the existing explicit-new-
        # issue exception; it deliberately starts a separate incident.
        unresolved_relation = (
            (
                incoming.channel_metadata.get("thread_root_event_id")
                or incoming.channel_metadata.get("reply_to_event_id")
            )
            if not new_issue(question)
            else None
        )
        candidate_ids = await incidents.candidate_links(
            incoming, self._trial.trial_id if self._trial else None
        )
        candidate_overflow = len(candidate_ids) > incidents.MAX_CANDIDATE_LINKS
        candidate_ids = candidate_ids[: incidents.MAX_CANDIDATE_LINKS]
        unresolved_quote = quoted_question(question) is not None
        provisional = (
            helper_turn(question)
            or progress_update
            or bool(candidate_ids)
            or unresolved_quote
        )
        case = await service.create_escalation(
            EscalationCreate(
                message_id="matrix-context:" + _digest([room_id, incoming.message_id]),
                channel="matrix",
                user_id=incoming.user.user_id,
                username=None,
                question=question,
                ai_draft_answer="No AI context generated yet; review the source question.",
                confidence_score=0,
                routing_action="needs_human",
                routing_reason="context_preparing",
                channel_metadata={
                    "response_kind": "public_context",
                    "delivery_audience": "staff_room",
                    "room_id": room_id,
                    "source_event_id": incoming.message_id,
                    "source_url": matrix_link(room_id, incoming.message_id),
                    "context_status": "preparing",
                    "context_reason": "context_preparing",
                    "model_called": False,
                    "model_call_status": "not_started",
                    "incident_messages": [incidents.message(incoming, question)],
                    "incident_frozen": False,
                    **({"progress_review_queue": True} if progress_update else {}),
                    **(
                        {"candidate_conversation_overflow": True}
                        if candidate_overflow
                        else {}
                    ),
                    "conversation_membership": (
                        "provisional" if provisional else "confirmed"
                    ),
                    **(
                        {"conversation_requester_id": incoming.user.user_id}
                        if not provisional
                        else {}
                    ),
                    **(
                        {"candidate_conversation_ids": candidate_ids}
                        if candidate_ids
                        else {}
                    ),
                    **(
                        {"incident_unresolved_relation": unresolved_relation}
                        if unresolved_relation
                        else {}
                    ),
                    **(
                        {"context_trial_id": self._trial.trial_id}
                        if self._trial
                        else {}
                    ),
                },
            )
        )
        store = ContextReviewStore(service.repository.db_path)
        await store.update(case.id, conversation_id=str(case.id))
        for candidate_id in candidate_ids:
            candidate = await service.repository.get_by_id(candidate_id)
            if candidate is not None:
                pending = (candidate.channel_metadata or {}).get(
                    "conversation_pending_candidate_ids", []
                )
                if len(pending) >= incidents.MAX_CANDIDATE_LINKS:
                    if not (candidate.channel_metadata or {}).get(
                        "conversation_pending_candidate_overflow"
                    ):
                        await store.update(
                            candidate_id, conversation_pending_candidate_overflow=True
                        )
                    continue
                await store.update(
                    candidate_id,
                    conversation_pending_candidate_ids=list(
                        dict.fromkeys([*pending, case.id])
                    ),
                )
        if unresolved_relation:
            await store.update(
                case.id, status="deferred", reason="incident_relation_unresolved"
            )
            return False
        if provisional:
            await store.update(
                case.id,
                status="deferred",
                reason=(
                    "conversation_membership_unresolved"
                    if candidate_ids or unresolved_quote or progress_update
                    else "conversation_helper_only"
                ),
            )
            return False
        await self._start_case(incoming, channel, case.id, question, policy_service)
        return False

    async def _start_case(
        self,
        incoming: Any,
        channel: Any,
        case_id: int,
        question: str,
        policy_service: Any,
    ) -> None:
        service = self.runtime.resolve_optional("escalation_service")
        store = ContextReviewStore(service.repository.db_path)
        if not await self._case_is_open(case_id):
            return
        if not await store.reserve(case_id):
            return
        reason = await self._trial_reason()
        if reason:
            await store.update(case_id, status="deferred", reason=reason)
            return
        self._schedule_expiry()
        if self._closed:
            await store.update(case_id, status="deferred", reason="runtime_stopped")
            return
        if len(self._tasks) >= 100:
            await store.update(
                case_id, status="needs_human", reason="context_capacity_reached"
            )
            return
        task = asyncio.create_task(
            self._run_case(incoming, channel, case_id, store, question, policy_service)
        )
        self._tasks.add(task)
        self._active_cases.add(case_id)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(lambda _: self._active_cases.discard(case_id))
        # Persisted work is queued, not a delivered customer response.

    async def _run_case(
        self,
        incoming: Any,
        channel: Any,
        case_id: int,
        store: ContextReviewStore,
        question: str,
        policy_service: Any,
    ) -> None:
        try:
            delay = get_first_response_delay_seconds(policy_service, "matrix")
            if delay:
                await asyncio.sleep(delay)
            if not is_staff_context_enabled(policy_service, "matrix"):
                await store.update(case_id, status="deferred", reason="policy_changed")
                return
            question, messages, overflow = await ContextIncidentStore(
                store.db_path
            ).freeze(case_id)
            if overflow:
                await store.update(
                    case_id,
                    status="needs_human",
                    reason="incident_context_capacity_reached",
                )
                return
            if not question:
                await store.update(
                    case_id,
                    status="needs_human",
                    reason="incident_no_substantive_context",
                )
                return
            if messages:
                service = self.runtime.resolve_optional("escalation_service")
                case = await service.repository.get_by_id(case_id)
                requester = (case.channel_metadata or {}).get(
                    "conversation_requester_id", case.user_id
                )
                anchor = next(
                    (
                        message
                        for message in reversed(messages)
                        if message.get("sender_id", case.user_id) == requester
                    ),
                    messages[-1],
                )
                relations = {
                    key: anchor[key]
                    for key in (
                        "reply_to_event_id",
                        "thread_root_event_id",
                        "replaces_event_id",
                    )
                    if anchor.get(key)
                }
                source_metadata = {
                    key: value
                    for key, value in incoming.channel_metadata.items()
                    if key
                    not in {
                        "reply_to_event_id",
                        "thread_root_event_id",
                        "replaces_event_id",
                    }
                }
                incoming = incoming.model_copy(
                    update={
                        "message_id": anchor["event_id"],
                        "question": anchor["text"],
                        "user": incoming.user.model_copy(
                            update={"user_id": anchor.get("sender_id", case.user_id)}
                        ),
                        "channel_metadata": {
                            **source_metadata,
                            **relations,
                            "incident_original_owner": case.user_id,
                            "conversation_requester_id": requester,
                            "incident_source_ids": [
                                message["event_id"] for message in messages
                            ],
                            "incident_context": messages,
                            "incident_high_risk": any(
                                message.get("high_risk") for message in messages
                            ),
                        },
                    }
                )
            delivered = await self._prepare_and_publish(
                incoming, channel, case_id, store, question, policy_service
            )
        except PublicationSuppressed as exc:
            await store.update(
                case_id,
                status="deferred",
                reason=str(exc),
                model_called=False,
                model_call_status="not_started",
            )
        except asyncio.CancelledError:
            # Never turn an interrupted send into an automatically retryable case.
            await store.update(
                case_id,
                status="delivery_uncertain",
                reason="processing_interrupted_review_required",
            )
            raise
        except Exception:
            logger.exception("Staff context failed for case=%s", case_id)
            await store.update(
                case_id, status="needs_human", reason="context_processing_failed"
            )
        else:
            if delivered:
                await self._reconcile_note_answers(case_id)

    async def _prepare_and_publish(
        self,
        incoming: Any,
        channel: Any,
        case_id: int,
        store: ContextReviewStore,
        question: str,
        policy_service: Any,
    ) -> bool:
        """Generate once from frozen evidence and recheck gates before each send."""
        if not await self._case_is_open(case_id):
            return False
        staff_room = str(
            getattr(self.runtime.settings, "MATRIX_STAFF_ROOM", "") or ""
        ).strip()
        # Match the transport guard before retrieval or paid generation. Keep
        # this destination pinned so a later change is refused at send time.
        if (
            not staff_room.startswith("!")
            or ":" not in staff_room
            or any(char.isspace() for char in staff_room)
            or staff_room in resolve_allowed_context_source_rooms(self.runtime.settings)
        ):
            await store.update(
                case_id, status="deferred", reason="staff_context_destination_invalid"
            )
            return False
        reason = await self._trial_reason()
        if reason:
            await store.update(
                case_id,
                status="deferred",
                reason=reason,
                model_called=False,
                model_call_status="not_started",
            )
            return False
        money_at_risk = bool(
            getattr(getattr(incoming, "classification", None), "topic_risk", None)
            == "high"
            or incoming.channel_metadata.get("incident_high_risk")
        )
        if StaffContextRequest(question=question).needs_moderation_review:
            await store.update(
                case_id,
                status="needs_human",
                reason="moderation_review_required",
                staff_note=_MODERATION_HANDOFF,
                model_called=False,
                model_call_status="not_started",
            )
            return False
        source_snapshot = _SourceContextSnapshot()
        snapshot, reason = await self._read_source(incoming, snapshot=source_snapshot)
        if StaffContextRequest(
            question=question, recent_messages=snapshot
        ).needs_moderation_review:
            await store.update(
                case_id,
                status="needs_human",
                reason="moderation_review_required",
                staff_note=_MODERATION_HANDOFF,
                model_called=False,
                model_call_status="not_started",
                moderation_context_snapshot=[
                    message.model_dump() for message in snapshot
                ],
            )
            return False
        if reason:
            await store.update(
                case_id,
                status="deferred",
                reason=reason,
                **_staff_activity_metadata(
                    reason, snapshot, source_snapshot, "pre_generation"
                ),
            )
            return False
        rag = self.runtime.rag_service
        retriever = rag.document_retriever
        if retriever is None or rag.llm is None:
            await store.update(
                case_id,
                status="needs_human",
                reason="generation_unavailable",
                staff_note=_review_handoff(question, at_risk=money_at_risk),
            )
            return False
        spend_bounded = self._trial is not None and self._trial.spend_bounded
        if self._trial is not None and not spend_bounded:
            # Preserve the admission semantics of already-bound legacy trials.
            reason = await self._trial_reason() or await self._trial_store().reserve(
                case_id
            )
            if reason:
                await store.update(case_id, status="deferred", reason=reason)
                return False
        # Spend-mode trials reserve at invoke, after deterministic refusals and
        # retrieval. A gate call alone never authorizes a Staff note delivery.
        pre_generation_case_id = None if spend_bounded else case_id
        reason = await self._trial_reason(pre_generation_case_id)
        if reason:
            await store.update(case_id, status="deferred", reason=reason)
            return False

        from app.channels.staff_assist.evidence_applicability import (
            staff_requester_product,
        )

        # Use requester facts for the product filter. Nearby helpers may discuss
        # another application; their words can enrich the query, not choose scope.
        retrieval_product = staff_requester_product(question)

        def retrieve_documents(query):
            if self._trial:
                reason = (
                    "context_trial_stopped" if self._closed else self._trial.reason()
                )
                if reason:
                    raise PublicationSuppressed(reason)
            return retriever.retrieve_with_scores(
                query,
                detected_version={"bisq1": "Bisq 1", "bisq2": "Bisq 2"}.get(
                    retrieval_product
                ),
                detect_from_query=False,
                require_reranker_success=True,
            )

        retrieval_query = build_retrieval_query(
            question, source_snapshot.confirmed_retrieval_messages
        )
        documents, _ = await rag._run_retriever_call(
            rag.retriever, retrieve_documents, retrieval_query
        )
        if not await self._case_is_open(case_id) or not is_staff_context_enabled(
            policy_service, "matrix"
        ):
            await store.update(
                case_id, status="deferred", reason="review_or_policy_changed"
            )
            return False
        from app.channels.staff_assist.evidence_resolver import StaffEvidenceResolver

        async def allow_live_read() -> bool:
            return (
                not self._closed
                and not await self._trial_reason(pre_generation_case_id)
                and await self._case_is_open(case_id)
                and is_staff_context_enabled(policy_service, "matrix")
            )

        resolver = StaffEvidenceResolver(
            faq_service=getattr(rag, "faq_service", None),
            public_faq_service=self.runtime.resolve_optional("public_faq_service"),
            public_knowledge_service=self.runtime.resolve_optional(
                "public_knowledge_service"
            ),
            grounding_service=self.runtime.resolve_optional(
                "staff_grounding_brief_service"
            ),
            network_status_service=self._network_status_service,
            bisq_service=(
                getattr(rag, "bisq_mcp_service", None)
                if getattr(rag, "mcp_enabled", False)
                else None
            ),
            before_live_read=allow_live_read,
            llm_wiki_loader=getattr(rag, "llm_wiki_loader", None),
            llm_wiki_dir=getattr(self.runtime.settings, "LLM_WIKI_DIR_PATH", None),
        )
        resolved = await resolver.resolve(
            question=retrieval_query,
            documents=documents,
            product=retrieval_product,
            applicability_question=question,
        )
        if not await self._case_is_open(case_id) or not is_staff_context_enabled(
            policy_service, "matrix"
        ):
            await store.update(
                case_id,
                status="deferred",
                reason="review_or_policy_changed",
                model_called=False,
                model_call_status="not_started",
            )
            return False
        evidence = resolved.evidence
        conversation_snapshot = incoming.channel_metadata.get("conversation_snapshot")
        request = (
            selected_staff_request(
                conversation_snapshot,
                incoming.channel_metadata["conversation_decision"],
                evidence,
            )
            if conversation_snapshot is not None
            else StaffContextRequest(
                question=question,
                recent_messages=snapshot,
                evidence=evidence,
                high_risk_action=money_at_risk,
            )
        )
        staff_service = StaffContextService(
            rag.llm, data_dir=getattr(self.runtime.settings, "DATA_DIR", None)
        )
        evidence_json = [entry.model_dump() for entry in evidence]
        versions: dict[str, Any] = {
            "retrieval_query_version": _digest(retrieval_query),
            "evidence_version": _digest(evidence_json),
            "evidence_snapshot": evidence_json,
            "excluded_evidence_snapshot": [
                entry.model_dump() for entry in resolved.excluded_evidence
            ],
            "retrieval_requester_product": retrieval_product,
            "generation_version": _digest(
                {
                    "prompt": STAFF_CONTEXT_PROMPT,
                    "examples_sha256": staff_service.examples_sha256,
                }
            ),
            "evidence_diagnostics": resolved.diagnostics,
            "staff_grounding_brief": resolved.internal_grounding,
            "model_name": str(getattr(self.runtime.settings, "OPENAI_MODEL", "")),
            "source_context_version": _digest([m.model_dump() for m in snapshot]),
            "source_context_snapshot": [m.model_dump() for m in snapshot],
        }
        await store.update(
            case_id,
            status="preparing",
            reason="generation_reserved",
            model_called=None,
            model_call_status="reserved",
            **versions,
        )
        reason = await self._trial_reason(pre_generation_case_id)
        if reason:
            await store.update(
                case_id,
                status="deferred",
                reason=reason,
                model_called=False,
                model_call_status="not_started",
            )
            return False

        budgeted_llm = (
            BudgetedContextLLM(
                self._trial_store(),
                rag.llm,
                case_id,
                kind=(
                    incoming.channel_metadata["conversation_snapshot"].kind
                    if incoming.channel_metadata.get("conversation_snapshot")
                    else "note"
                ),
                call_id=(
                    incoming.channel_metadata["conversation_snapshot"].version
                    if incoming.channel_metadata.get("conversation_snapshot")
                    else "initial"
                ),
                before_call=lambda: (
                    "review_or_policy_changed"
                    if self._closed
                    or not is_staff_context_enabled(policy_service, "matrix")
                    else (
                        self._conversation_coordinator().request_call_guard(
                            conversation_snapshot
                        )
                        if conversation_snapshot is not None
                        else None
                    )
                ),
                before_provider=lambda: (
                    "review_or_policy_changed"
                    if self._closed
                    or not is_staff_context_enabled(policy_service, "matrix")
                    else (
                        self._conversation_coordinator().request_call_guard(
                            conversation_snapshot
                        )
                        if conversation_snapshot is not None
                        else None
                    )
                ),
            )
            if spend_bounded
            else None
        )

        def generate_preview():
            # A queued executor thread may start after the async check.
            if self._closed or not is_staff_context_enabled(policy_service, "matrix"):
                raise PublicationSuppressed("review_or_policy_changed")
            reason = (
                ("context_trial_stopped" if self._closed else self._trial.reason())
                if self._trial
                else None
            )
            if reason:
                raise PublicationSuppressed(reason)
            staff_service.llm = budgeted_llm or rag.llm
            return staff_service.preview(request)

        preview = await asyncio.to_thread(generate_preview)
        if (
            spend_bounded
            and not preview.model_called
            and preview.rendered_note
            and preview.decision.reason == "verified_trade_handoff"
        ):
            # A settled classifier alone never permits delivery. Claim the
            # same note/update slot as a generated draft, without model spend.
            reason = "context_trial_case_not_reserved"
            if conversation_snapshot is not None:
                reason = await asyncio.to_thread(
                    self._conversation_coordinator().request_call_guard,
                    conversation_snapshot,
                )
                if not reason:
                    reason = await asyncio.to_thread(
                        self._trial_store().reserve_handoff,
                        case_id,
                        kind=conversation_snapshot.kind,
                        call_id=conversation_snapshot.version,
                    )
            if reason:
                await store.update(
                    case_id,
                    status="deferred",
                    reason=reason,
                    **{
                        **versions,
                        "model_called": False,
                        "model_call_status": "not_started",
                    },
                )
                return False
        if budgeted_llm is not None and budgeted_llm.reason:
            await store.update(
                case_id,
                status="deferred",
                reason=budgeted_llm.reason,
                **{
                    **versions,
                    "model_called": False,
                    "model_call_status": "not_started",
                },
            )
            return False
        conversation_snapshot = incoming.channel_metadata.get("conversation_snapshot")
        if conversation_snapshot is not None:
            await self._conversation_coordinator().record_draft(
                conversation_snapshot,
                preview,
                selected_event_ids=incoming.channel_metadata[
                    "conversation_decision"
                ].selected_event_ids,
                presented=False,
            )
        usage = preview.usage
        if hasattr(usage, "model_dump"):
            usage = usage.model_dump()
        counters = {}
        for name in (
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "input_tokens",
            "output_tokens",
        ):
            value = (
                usage.get(name)
                if isinstance(usage, dict)
                else getattr(usage, name, None)
            )
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                counters[name] = value
        versions.update(
            model_called=preview.model_called,
            model_call_status=(
                "outcome_unknown"
                if preview.model_called
                and preview.decision.reason == "generation_unavailable"
                else "completed" if preview.model_called else "not_started"
            ),
            model_usage=counters or None,
            model_decision=preview.decision.model_dump(),
            staff_reply=preview.decision.reply,
            staff_note=preview.decision.staff_note,
            rejected_draft=preview.rejected_draft,
            knowledge_gap=preview.knowledge_gap,
            money_at_risk=preview.money_at_risk,
            staff_examples_source=preview.examples_source,
            staff_examples_sha256=preview.examples_sha256,
            validation_diagnostic=preview.validation_diagnostic,
            source_applicability=preview.source_applicability,
            public_citation_readiness=preview.public_citation_readiness,
            conversation_coverage=request.conversation_coverage.model_dump(),
        )
        if not preview.rendered_note:
            # Keep review guidance separate from the model decision, proposed
            # reply and published note. Deliberate silence needs no intervention.
            if preview.decision.reason not in {"not_request", "already_answered"}:
                versions["staff_note"] = _review_handoff(
                    question, at_risk=preview.money_at_risk
                )
            await store.update(
                case_id,
                status="needs_human",
                reason=preview.decision.reason,
                **versions,
            )
            return False
        note = preview.rendered_note + "\n\n" + STAFF_CONTEXT_VERDICT_HINT
        if PIIDetector().contains_pii(
            preview.decision.reply + "\n" + preview.decision.staff_note
        ) or PIIDetector().contains_pii(note):
            await store.update(
                case_id,
                status="needs_human",
                reason="context_pii_detected",
                **{**versions, "rejected_draft": preview.rendered_note},
            )
            return False
        used = set(preview.decision.source_ids)
        sources = [{**e.model_dump(), "type": e.kind} for e in evidence if e.id in used]
        await store.update(
            case_id,
            status="awaiting_review",
            reason=preview.decision.reason,
            answer=note,
            sources=sources,
            **versions,
        )
        current_case = await self.runtime.resolve_optional(
            "escalation_service"
        ).repository.get_by_id(case_id)
        if current_case is not None and (current_case.channel_metadata or {}).get(
            "incident_late_meaningful_update"
        ):
            await store.update(
                case_id, status="deferred", reason="incident_updated_after_generation"
            )
            return False
        # Refresh after model work. Source edits/redactions and intervening staff
        # participation suppress publication; the durable review remains available.
        current_snapshot, reason = await self._read_source(
            incoming, snapshot=source_snapshot
        )
        if (
            not reason
            and _digest([m.model_dump() for m in current_snapshot])
            != versions["source_context_version"]
        ):
            reason = "source_context_changed"
        if (
            reason
            or not is_staff_context_enabled(policy_service, "matrix")
            or not await self._case_is_open(case_id)
        ):
            await store.update(
                case_id,
                status="deferred",
                reason=reason or "review_or_policy_changed",
                **_staff_activity_metadata(
                    reason, current_snapshot, source_snapshot, "pre_root"
                ),
            )
            return False
        room_id = incoming.channel_metadata["room_id"]
        source_event_id = (getattr(current_case, "channel_metadata", None) or {}).get(
            "source_event_id", incoming.message_id
        )
        captured = incoming.channel_metadata.get("incident_context", [])
        multiple_speakers = (
            len(
                {
                    message.get("sender_id", incoming.user.user_id)
                    for message in captured
                }
            )
            > 1
        )
        root_question = (
            incident_question(
                captured,
                focal_sender=incoming.channel_metadata.get(
                    "conversation_requester_id", incoming.user.user_id
                ),
                legacy_sender=incoming.channel_metadata.get(
                    "incident_original_owner", incoming.user.user_id
                ),
            )
            if multiple_speakers
            else question
        )
        if (
            incoming.channel_metadata.get("conversation_snapshot")
            and (current_case.channel_metadata or {}).get("staff_root_event_id")
            and (current_case.channel_metadata or {}).get("staff_note_event_id")
        ):
            return await self._publish_conversation_update(
                case_id=case_id,
                channel=channel,
                note=note,
                preview=preview,
                store=store,
                staff_room=staff_room,
                incoming=incoming,
                source_snapshot=source_snapshot,
            )
        root = (
            f"Support question · staff review #{case_id}\n\n"
            + _markdown_literal(root_question)
            + "\n\nSource: "
            + matrix_link(room_id, source_event_id)
            + "\n\nAI context is in this thread. Review in Admin; approval stays internal."
        )
        root_id = (
            (current_case.channel_metadata or {}).get("staff_root_event_id")
            if incoming.channel_metadata.get("conversation_snapshot")
            else None
        )
        if not root_id:
            await store.update(
                case_id,
                status="delivery_pending",
                reason="staff_root_reserved",
                staff_room_id=staff_room,
                staff_root_content=root,
                staff_note_content=note,
                staff_root_transaction_id=f"context-{case_id}-root",
                staff_note_transaction_id=f"context-{case_id}-note",
                staff_root_delivery=SendDiagnostic(
                    operation_started=False,
                    response_received=False,
                    reason_category="reserved",
                ).model_dump(),
                staff_note_delivery=SendDiagnostic(
                    operation_started=False,
                    response_received=False,
                    reason_category="reserved",
                ).model_dump(),
            )
        else:
            await store.update(
                case_id,
                status="delivery_pending",
                reason="staff_note_reserved",
                staff_note_content=note,
                staff_note_transaction_id=f"context-{case_id}-note",
            )
        try:
            if not root_id:
                result = await self._send_if_open(
                    case_id,
                    channel,
                    root,
                    store=store,
                    phase="root",
                    transaction_id=f"context-{case_id}-root",
                    expected_room_id=staff_room,
                )
                root_id = getattr(result, "external_message_id", None)
                if not result or not root_id:
                    raise RuntimeError("Staff root outcome unavailable")
            await store.update(
                case_id,
                status="delivery_pending",
                reason="staff_note_reserved",
                staff_root_event_id=root_id,
                staff_thread_url=matrix_link(staff_room, root_id),
            )
            current_snapshot, reason = await self._read_source(
                incoming, snapshot=source_snapshot
            )
            if (
                not reason
                and _digest([m.model_dump() for m in current_snapshot])
                != versions["source_context_version"]
            ):
                reason = "source_context_changed"
            if reason or not await self._case_is_open(case_id):
                await store.update(
                    case_id,
                    status="deferred",
                    reason=reason or "review_changed",
                    **_staff_activity_metadata(
                        reason, current_snapshot, source_snapshot, "pre_note"
                    ),
                )
                return False
            result = await self._send_if_open(
                case_id,
                channel,
                note,
                store=store,
                phase="note",
                thread_root_event_id=root_id,
                transaction_id=f"context-{case_id}-note",
                expected_room_id=staff_room,
            )
            note_id = getattr(result, "external_message_id", None)
            if not result or not note_id:
                raise RuntimeError("Staff context outcome unavailable")
            latest = await self.runtime.resolve_optional(
                "escalation_service"
            ).repository.get_by_id(case_id)
            history = list(
                (latest.channel_metadata or {}).get("staff_note_history", [])
            )
            history.append(
                {
                    "event_id": note_id,
                    "reply": preview.decision.reply,
                    "version": 0,
                    "acknowledged_at_ms": int(utc_now().timestamp() * 1000),
                }
            )
            await store.update(
                case_id,
                status="delivered",
                reason="staff_context_delivered",
                staff_note_event_id=note_id,
                staff_note_history=history,
                staff_feedback_pending=True,
            )
            if incoming.channel_metadata.get("conversation_snapshot"):
                await self._conversation_coordinator().record_delivery(
                    incoming.channel_metadata["conversation_snapshot"]
                )
            return True
        except PublicationSuppressed as exc:
            await store.update(
                case_id, status="deferred", reason=str(exc) or "review_or_scope_changed"
            )
            return False
        except Exception:
            await store.update(
                case_id,
                status="delivery_uncertain",
                reason="staff_delivery_requires_reconciliation",
            )
            return False

    async def _reconcile_note_answers(self, case_id: int) -> None:
        """Join early explicit Staff replies after the note receipt is durable."""
        try:
            service = self.runtime.resolve_optional("escalation_service")
            await ContextFeedbackStore(service.repository.db_path).reconcile_answers(
                case_id
            )
        except Exception as exc:
            # Transport acceptance is already proved. Projection failure must
            # not turn it into delivery uncertainty or trigger another send.
            logger.warning(
                "Staff answer reconciliation pending case=%s error=%s",
                case_id,
                type(exc).__name__,
            )

    async def _case_is_open(self, case_id: int) -> bool:
        if case_id in self._request_snapshots:
            return await self._conversation_coordinator().is_current(
                self._request_snapshots[case_id]
            )
        service = self.runtime.resolve_optional("escalation_service")
        case = await service.repository.get_by_id(case_id)
        return (
            case is not None
            and case.status.value in {"pending", "in_review"}
            and not (case.channel_metadata or {}).get("incident_late_meaningful_update")
        )

    async def _send_if_open(
        self,
        case_id: int,
        channel: Any,
        text: str,
        *,
        store: ContextReviewStore,
        phase: str,
        **kwargs: Any,
    ) -> Any:
        """Serialize the final decision/send with Admin review and incident writes.

        A review or meaningful update committed before this lock is acquired
        prevents the send. Later updates wait for this decision/transport to
        finish and remain reviewable; an in-flight message cannot be recalled.
        """
        if phase not in {"root", "note", "update"}:
            raise ValueError("Unknown staff delivery phase")
        latest = SendDiagnostic(
            operation_started=False,
            response_received=False,
            reason_category="reserved",
        )

        async def record(diagnostic: SendDiagnostic) -> None:
            nonlocal latest
            latest = diagnostic
            metadata: dict[str, Any] = {
                f"staff_{phase}_delivery": diagnostic.model_dump()
            }
            if diagnostic.response_event_id:
                metadata[f"staff_{phase}_event_id"] = diagnostic.response_event_id
            await store.update(case_id, **metadata)

        service = self.runtime.resolve_optional("escalation_service")
        lock = await service._acquire_delivery_lock(case_id)
        try:
            if self._closed or not await self._case_is_open(case_id):
                raise PublicationSuppressed
            from app.channels.plugins.matrix.room_filter import (
                resolve_allowed_context_source_rooms,
            )

            case = await service.repository.get_by_id(case_id)
            if (case.channel_metadata or {}).get(
                "room_id"
            ) not in resolve_allowed_context_source_rooms(self.runtime.settings):
                raise PublicationSuppressed
            reason = await self.check_trial_delivery(kwargs.get("transaction_id", ""))
            if reason:
                raise PublicationSuppressed(reason)
            # Recheck after the awaited trial storage check. Incident writes
            # and Admin actions share this lock through the transport result.
            if self._closed or not await self._case_is_open(case_id):
                raise PublicationSuppressed("staff_context_case_changed")
            await record(SendDiagnostic(reason_category="adapter_invocation_reserved"))
            result = await channel.send_staff_context(
                text, record_diagnostic=record, **kwargs
            )
            diagnostic = getattr(result, "diagnostic", None)
            if not isinstance(diagnostic, SendDiagnostic):
                # Legacy adapters/mocks expose no operation boundary. Do not
                # turn their false result into evidence that no send occurred.
                try:
                    event_id = getattr(result, "external_message_id", None)
                    diagnostic = SendDiagnostic(
                        operation_started=True if result and event_id else None,
                        response_received=True if result and event_id else None,
                        reason_category=(
                            "acknowledged"
                            if result and event_id
                            else "legacy_outcome_unknown"
                        ),
                        response_event_id=event_id,
                    )
                except (TypeError, ValueError):
                    diagnostic = SendDiagnostic(
                        reason_category="legacy_outcome_unknown"
                    )
            await record(diagnostic)
            if result and not diagnostic.response_event_id:
                raise RuntimeError("Staff response event ID unavailable")
            reason = getattr(result, "error", None)
            if not result and (
                reason in self.PRETRANSPORT_REFUSALS
                or (isinstance(reason, str) and reason.startswith("context_trial_"))
            ):
                raise PublicationSuppressed(reason)
            return result
        except PublicationSuppressed:
            if latest.reason_category == "pretransport_refused":
                raise
            await record(
                SendDiagnostic(
                    operation_started=False,
                    response_received=False,
                    reason_category="suppressed",
                )
            )
            raise
        except (asyncio.CancelledError, Exception) as exc:
            # Salvage a received acknowledgement after a transient storage
            # error. This retries only the local snapshot, never transport; the
            # caller still records uncertainty and does not send another phase.
            if latest.reason_category == "acknowledged":
                await record(latest)
            elif latest.reason_category not in {
                "transport_timeout",
                "transport_exception",
                "response_error",
                "response_missing_event_id",
                "cancelled",
                "client_protocol_error",
                "client_encryption_error",
            }:
                await record(
                    latest.model_copy(
                        update={
                            "reason_category": (
                                "cancelled"
                                if isinstance(exc, asyncio.CancelledError)
                                else "adapter_exception"
                            )
                        }
                    )
                )
            raise
        finally:
            await service._release_delivery_lock(case_id, lock)

    async def _read_source(
        self, incoming: Any, *, snapshot: _SourceContextSnapshot | None = None
    ) -> tuple[list[RoomMessage], str | None]:
        """Read current server context; do not trust activity flags from text."""
        conversation_snapshot = incoming.channel_metadata.get("conversation_snapshot")
        if conversation_snapshot is not None:
            reason = await self._verify_conversation_anchor(conversation_snapshot)
            if reason:
                return [], reason
            request = selected_staff_request(
                conversation_snapshot,
                incoming.channel_metadata["conversation_decision"],
                [],
            )
            if snapshot is not None:
                snapshot.messages = tuple(request.recent_messages)
                snapshot.confirmed_retrieval_messages = tuple(
                    message
                    for message in request.recent_messages
                    if message.role == "user"
                )
            return request.recent_messages, None
        if snapshot is not None:
            # Each read has its own decision; publication must not reuse an
            # earlier hold or replace the frozen generation selection.
            snapshot.staff_activity_decision = None
        if incoming.channel_metadata[
            "room_id"
        ] not in resolve_allowed_context_source_rooms(self.runtime.settings):
            return [], "source_room_removed"
        client = self.runtime.resolve_optional("matrix_client")
        if client is None:
            return [], "source_unavailable"
        try:
            response = await asyncio.wait_for(
                client.room_context(
                    incoming.channel_metadata["room_id"], incoming.message_id, limit=40
                ),
                timeout=self.CONTEXT_READ_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            return [], "source_context_timeout"
        event = getattr(response, "event", None)
        if event is None or getattr(event, "event_id", None) != incoming.message_id:
            return [], "source_unavailable"
        if sanitize_question(context_text(event)) != sanitize_question(
            incoming.question
        ):
            return [], "source_changed_or_redacted"
        if getattr(event, "sender", incoming.user.user_id) != incoming.user.user_id:
            return [], "source_author_changed"
        timestamp = getattr(event, "server_timestamp", 0)
        if self._trial and (
            not timestamp or timestamp / 1000 < self._trial.start_at.timestamp()
        ):
            return [], "context_trial_before_activation"
        if (
            not timestamp
            or datetime.now(timezone.utc).timestamp() - timestamp / 1000 > 3600
        ):
            return [], "source_stale"
        after = list(getattr(response, "events_after", []) or [])
        before = list(getattr(response, "events_before", []) or [])
        if len(after) >= 20:
            return [], "source_context_incomplete"
        resolver = resolve_channel_staff_resolver(self.runtime, "matrix")
        if resolver is None:
            return [], "staff_identity_unavailable"
        cooldown = get_staff_active_cooldown_seconds(
            self.runtime.resolve_optional("channel_autoresponse_policy_service"),
            "matrix",
        )
        incident_ids = set(
            incoming.channel_metadata.get("incident_source_ids", [incoming.message_id])
        )
        saved = incoming.channel_metadata.get("incident_context", [])
        visible = {
            getattr(item, "event_id", None): item for item in before + after + [event]
        }
        for message in saved:
            observed = visible.get(message["event_id"])
            if observed is None:
                return [], "incident_source_context_incomplete"
            observed_at = getattr(observed, "server_timestamp", 0)
            if self._trial and (
                not observed_at or observed_at / 1000 < self._trial.start_at.timestamp()
            ):
                return [], "context_trial_before_activation"
            if (
                not observed_at
                or datetime.now(timezone.utc).timestamp() - observed_at / 1000 > 3600
            ):
                return [], "source_stale"
            if (
                getattr(observed, "sender", None)
                != message.get(
                    "sender_id",
                    incoming.channel_metadata.get(
                        "incident_original_owner", incoming.user.user_id
                    ),
                )
                or sanitize_question(context_text(observed)) != message["text"]
            ):
                return [], "source_changed_or_redacted"
            if "sender_id" in message:
                saved_relations = {
                    key: message[key]
                    for key in (
                        "reply_to_event_id",
                        "thread_root_event_id",
                        "replaces_event_id",
                    )
                    if message.get(key)
                }
                if context_relationships(observed) != saved_relations:
                    return [], "source_relationship_changed"
        # Matrix returns preceding events newest first. Check the complete
        # bounded window before selecting a smaller chronological prompt history.
        for item in before + after:
            sender = str(getattr(item, "sender", ""))
            if item in after and sender == getattr(client, "user_id", None):
                return [], "recent_bot_reply"
            replacement = context_relationships(item).get("replaces_event_id")
            if (
                replacement in incident_ids
                and getattr(item, "event_id", None) not in incident_ids
            ):
                return [], "source_context_changed"
        staff_decision = await self._staff_activity_reason(
            incoming, before, after, resolver, cooldown, incident_ids
        )
        if staff_decision:
            held_snapshot = _SourceContextSnapshot()
            discussion, reason = self._source_discussion(
                incoming,
                event,
                before,
                after,
                saved,
                resolver,
                snapshot=held_snapshot,
                staff_review=True,
            )
            if snapshot is not None:
                snapshot.staff_activity_decision = {
                    "version": 1,
                    "reason": staff_decision.reason,
                    "basis": staff_decision.basis,
                    "trigger_event_sha256": hashlib.sha256(
                        staff_decision.trigger_event_id.encode()
                    ).hexdigest(),
                    "trigger_in_snapshot": staff_decision.trigger_event_id
                    in (held_snapshot.events or {}),
                    "discussion_reason": reason,
                    "coverage": (
                        "discussion_unavailable" if reason else "bounded_snapshot"
                    ),
                }
            return discussion, reason or staff_decision.reason
        if snapshot is not None and snapshot.events is not None:
            # Recheck the exact events used for generation. Room activity and
            # selection age/capacity must not replace that evidence, while an
            # unavailable, edited, redacted or reassigned event still withholds.
            timeline = before + after + [event]
            invalidated_ids = {
                context_relationships(item).get("replaces_event_id")
                or getattr(item, "redacts", None)
                or (getattr(item, "source", None) or {}).get("redacts")
                for item in timeline
            }
            for event_id, version in snapshot.events.items():
                matches = [
                    item
                    for item in timeline
                    if getattr(item, "event_id", None) == event_id
                ]
                if (
                    event_id in invalidated_ids
                    or len(matches) != 1
                    or _source_event_version(
                        matches[0], resolver, getattr(client, "user_id", None)
                    )
                    != version
                ):
                    return [], "source_context_changed"
            # A follow-up may reach server context before its intake
            # callback sets the durable late-update flag. Keep that safety
            # boundary without treating unrelated room chatter as new evidence.
            relations = context_relationships(event)
            targets = incident_ids | {
                relations.get("thread_root_event_id")
                or incoming.channel_metadata.get("thread_root_event_id")
                or relations.get("reply_to_event_id")
                or incoming.channel_metadata.get("reply_to_event_id")
            }
            captured = saved or [
                {"sender_id": incoming.user.user_id, "text": incoming.question}
            ]
            previous = incident_question(saved) if saved else incoming.question
            now = datetime.now(timezone.utc).timestamp()
            updates = []
            for item in before + after:
                relation = context_relationships(item)
                target = (
                    relation.get("replaces_event_id")
                    or relation.get("thread_root_event_id")
                    or relation.get("reply_to_event_id")
                )
                observed = (getattr(item, "server_timestamp", 0) or 0) / 1000
                content = (getattr(item, "source", None) or {}).get("content", {})
                sender = getattr(item, "sender", None)
                if (
                    not getattr(item, "event_id", None)
                    or not sender
                    or sender == getattr(client, "user_id", None)
                    or not 0 <= now - observed <= 3600
                    or content.get("msgtype", "m.text") != "m.text"
                    or (
                        self._trial
                        and not self._trial.start_at.timestamp()
                        <= observed
                        < self._trial.end_at.timestamp()
                    )
                ):
                    continue
                text = sanitize_question(context_text(item))
                if not text or new_issue(text) or not compatible(text, previous):
                    continue
                updates.append((item.event_id, target, sender, text))
            # Native ACKs can be intermediates even though they add no model
            # context. Follow only bounded explicit edges from incident roots;
            # optional unrelated neighbors never become roots of this graph.
            for _ in updates:
                previous_size = len(targets)
                targets.update(
                    event_id
                    for event_id, target, _, _ in updates
                    if target and target in targets
                )
                if len(targets) == previous_size:
                    break
            for event_id, target, sender, text in updates:
                if event_id in snapshot.visible_ids or context_only(text):
                    continue
                # Match intake's relation priority and conservative continuation
                # rules. This only withholds; it never establishes membership.
                if target:
                    if target in targets:
                        return [], "incident_updated_after_generation"
                    continue
                quote = quoted_question(text)
                if quote:
                    if any(
                        " ".join(message["text"].split()) == quote
                        for message in captured
                    ):
                        return [], "incident_updated_after_generation"
                    continue
                own_texts = [
                    message["text"]
                    for message in captured
                    if message.get(
                        "sender_id",
                        incoming.channel_metadata.get(
                            "incident_original_owner", incoming.user.user_id
                        ),
                    )
                    == sender
                ]
                if own_texts and continuation(text, "\n".join(own_texts)):
                    return [], "incident_updated_after_generation"
                if own_texts and diagnostic_progress(text):
                    service = self.runtime.resolve_optional("escalation_service")
                    if service is not None:
                        incidents = ContextIncidentStore(service.repository.db_path)
                        trial_id = self._trial.trial_id if self._trial else None
                        current_case, _ = await incidents.find(incoming, trial_id)
                        candidate = incoming.model_copy(
                            update={
                                "message_id": event_id,
                                "question": text,
                                "user": incoming.user.model_copy(
                                    update={"user_id": sender}
                                ),
                                "channel_metadata": {
                                    "room_id": incoming.channel_metadata["room_id"]
                                },
                            }
                        )
                        member_case, _ = await incidents.find(candidate, trial_id)
                        if current_case is not None and member_case == current_case:
                            return [], "incident_updated_after_generation"
            return list(snapshot.messages), None
        return self._source_discussion(
            incoming, event, before, after, saved, resolver, snapshot=snapshot
        )

    async def _staff_activity_reason(
        self,
        incoming: Any,
        before: list[Any],
        after: list[Any],
        resolver: Any,
        cooldown: int,
        incident_ids: set[str],
    ) -> _StaffActivityDecision | None:
        """Use intake membership, not room proximity, for human activity holds."""
        now = datetime.now(timezone.utc).timestamp()
        active = [
            item
            for item in before + after
            if resolver.is_staff(str(getattr(item, "sender", "")))
            and (
                item in after
                or 0 <= now - getattr(item, "server_timestamp", 0) / 1000 < cooldown
            )
            and not gratitude_only(sanitize_question(context_text(item)))
        ]
        if not active:
            return None
        service = self.runtime.resolve_optional("escalation_service")
        if service is None:
            return _StaffActivityDecision(
                "staff_context_membership_unresolved",
                "escalation_service_unavailable",
                str(getattr(active[0], "event_id", "")),
            )
        incidents = ContextIncidentStore(service.repository.db_path)
        trial_id = self._trial.trial_id if self._trial else None
        current_case, _ = await incidents.find(incoming, trial_id)
        visible = {getattr(item, "event_id", None): item for item in before + after}
        targets = incident_ids | {
            incoming.channel_metadata.get("thread_root_event_id")
            or incoming.channel_metadata.get("reply_to_event_id")
            or incoming.message_id
        }
        unresolved: _StaffActivityDecision | None = None
        for item in active:
            text = sanitize_question(context_text(item))
            relations = context_relationships(item)
            candidate = incoming.model_copy(
                update={
                    "message_id": str(getattr(item, "event_id", "")),
                    "question": text,
                    "user": incoming.user.model_copy(
                        update={"user_id": str(getattr(item, "sender", ""))}
                    ),
                    "channel_metadata": {
                        "room_id": incoming.channel_metadata["room_id"],
                        **relations,
                    },
                }
            )
            member_case, _ = await incidents.find(candidate, trial_id)
            if member_case is not None:
                if current_case is not None and member_case == current_case:
                    return _StaffActivityDecision(
                        "staff_active",
                        "incident_member",
                        str(getattr(item, "event_id", "")),
                    )
                # A positively identified other incident does not block this one.
                if current_case is not None:
                    continue
            if new_issue(text):
                continue
            # The server read can precede intake. Follow only its native edges,
            # including an ACK intermediate, without creating or moving members.
            target = (
                relations.get("replaces_event_id")
                or relations.get("thread_root_event_id")
                or relations.get("reply_to_event_id")
            )
            seen = set()
            while target and target not in seen:
                if target in targets:
                    if compatible(text, incoming.question):
                        return _StaffActivityDecision(
                            "staff_active",
                            "native_relation",
                            str(getattr(item, "event_id", "")),
                        )
                    target = None
                    break
                seen.add(target)
                if target not in visible:
                    break
                antecedent = visible[target]
                if new_issue(context_text(antecedent)) or not compatible(
                    context_text(antecedent), incoming.question
                ):
                    target = None
                    break
                related = context_relationships(antecedent)
                target = (
                    related.get("replaces_event_id")
                    or related.get("thread_root_event_id")
                    or related.get("reply_to_event_id")
                )
            if seen and target is None:
                # An explicit chain ended at another observed root.
                continue
            if relations.get("thread_root_event_id") not in (None, *targets):
                continue
            if unresolved is None:
                unresolved = _StaffActivityDecision(
                    "staff_context_membership_unresolved",
                    "incident_membership_unresolved",
                    str(getattr(item, "event_id", "")),
                )
        return unresolved

    def _source_discussion(
        self,
        incoming: Any,
        event: Any,
        before: list[Any],
        after: list[Any],
        saved: list[dict[str, Any]],
        resolver: Any,
        *,
        snapshot: _SourceContextSnapshot | None = None,
        staff_review: bool = False,
    ) -> tuple[list[RoomMessage], str | None]:
        """Bound possibly unrelated surrounding discussion without assigning ownership."""
        owner = incoming.user.user_id
        client = self.runtime.resolve_optional("matrix_client")
        anchor_time = event.server_timestamp / 1000
        now = datetime.now(timezone.utc).timestamp()
        timeline = list(reversed(before)) + [event] + after
        visible = {getattr(item, "event_id", None): item for item in timeline}
        prior_ids = {getattr(item, "event_id", None) for item in before}
        replaced_ids = {item.get("replaces_event_id") for item in saved}
        invalidated_ids = replaced_ids | {
            context_relationships(item).get("replaces_event_id")
            or getattr(item, "redacts", None)
            or (getattr(item, "source", None) or {}).get("redacts")
            for item in timeline
        }
        captured = {
            item["event_id"]: (
                item.get(
                    "sender_id",
                    incoming.channel_metadata.get("incident_original_owner", owner),
                ),
                item["text"],
            )
            for item in saved
            if item["event_id"] not in replaced_ids
            and item["event_id"] != incoming.message_id
            and (
                not context_only(item["text"])
                or (
                    resolver.is_staff(item.get("sender_id", owner))
                    and not gratitude_only(item["text"])
                )
            )
        }
        relations = context_relationships(event)
        reply_target = relations.get(
            "reply_to_event_id"
        ) or incoming.channel_metadata.get("reply_to_event_id")
        native_root = (
            relations.get("thread_root_event_id")
            or incoming.channel_metadata.get("thread_root_event_id")
            or reply_target
        )
        scoped_ids = {
            incoming.message_id,
            *captured,
            *incoming.channel_metadata.get("incident_source_ids", []),
        }
        if native_root:
            scoped_ids.add(native_root)
        # Follow only explicit edges within the already bounded server read.
        # An unthreaded root may still receive native replies through an ACK;
        # the ACK is a relation bridge, not additional model context.
        for _ in timeline:
            previous_size = len(scoped_ids)
            for item in timeline:
                relation = context_relationships(item)
                target = relation.get("thread_root_event_id") or relation.get(
                    "reply_to_event_id"
                )
                if target in scoped_ids:
                    scoped_ids.add(getattr(item, "event_id", None))
            if len(scoped_ids) == previous_size:
                break

        candidates: dict[str, tuple[str, str]] = {}
        linkable_ids = {incoming.message_id, *captured}
        for item in timeline:
            event_id = getattr(item, "event_id", None)
            if not event_id or event_id == incoming.message_id:
                continue
            if event_id in captured:
                # Verified member history is required even outside the optional
                # neighborhood window; never trade it for nearby room chatter.
                candidates[event_id] = captured[event_id]
                continue
            sender = getattr(item, "sender", None)
            observed = (getattr(item, "server_timestamp", 0) or 0) / 1000
            relation = context_relationships(item)
            content = (getattr(item, "source", None) or {}).get("content", {})
            if (
                not sender
                or sender == getattr(client, "user_id", None)
                or not 0 <= now - observed <= 3600
                or abs(anchor_time - observed) > 900
                or (
                    self._trial
                    and not self._trial.start_at.timestamp()
                    <= observed
                    < self._trial.end_at.timestamp()
                )
                or relation.get("replaces_event_id")
                or event_id in invalidated_ids
                or content.get("msgtype", "m.text") != "m.text"
                or (native_root and event_id not in scoped_ids)
                or (
                    not native_root
                    and (
                        relation.get("thread_root_event_id")
                        or relation.get("reply_to_event_id")
                    )
                    not in (None, *scoped_ids)
                )
            ):
                continue
            text = sanitize_question(context_text(item))
            if text:
                linkable_ids.add(event_id)
            if text and (
                not context_only(text)
                or (resolver.is_staff(sender) and not gratitude_only(text))
            ):
                candidates[event_id] = (sender, text)

        required = set(captured)
        # Prompt neighbors remain possibly unrelated. Retrieval may use only
        # verified members and compatible explicit chains, never scoped_ids or
        # all requester messages merely because they are nearby.
        confirmed_ids = set(captured)
        retrieval_roots = {incoming.message_id, *captured}
        retrieval_proofs = {key: {key} for key in retrieval_roots}
        if not new_issue(incoming.question):
            target = native_root
            seen: set[str] = set()
            native_path = {incoming.message_id}
            while target and target not in seen and target in linkable_ids:
                seen.add(target)
                antecedent = visible[target]
                text = sanitize_question(context_text(antecedent))
                if new_issue(text) or not compatible(text, incoming.question):
                    break
                retrieval_roots.add(target)
                native_path.add(target)
                retrieval_proofs.setdefault(target, set(native_path))
                related = context_relationships(antecedent)
                target = related.get("thread_root_event_id") or related.get(
                    "reply_to_event_id"
                )
        for _ in timeline:
            previous_size = len(retrieval_roots)
            for item in timeline:
                related = context_relationships(item)
                target = related.get("thread_root_event_id") or related.get(
                    "reply_to_event_id"
                )
                text = sanitize_question(context_text(item))
                if (
                    target in retrieval_roots
                    and getattr(item, "event_id", None) in linkable_ids
                    and getattr(item, "event_id", None) not in retrieval_roots
                    and not new_issue(text)
                    and compatible(text, incoming.question)
                ):
                    event_id = item.event_id
                    retrieval_roots.add(event_id)
                    retrieval_proofs[event_id] = retrieval_proofs[target] | {event_id}
            if len(retrieval_roots) == previous_size:
                break
        confirmed_ids.update(retrieval_roots & candidates.keys())
        if staff_review:
            # A held review must retain its bounded Staff clarification rather
            # than let nearer optional chatter displace the relevant evidence.
            required.update(
                event_id
                for event_id, (sender, _) in candidates.items()
                if resolver.is_staff(sender)
            )
        # An unrelated neighboring message cannot resolve an answer fragment.
        # Without an explicit relation, only one specific diagnostic antecedent
        # is sufficient for admission; semantic uncertainty stays with humans.
        answer_like = answer_fragment(incoming.question)
        if (
            answer_like
            and not context_only(incoming.question)
            and not new_issue(incoming.question)
        ):
            # Thread membership and the immediate question being answered are
            # different edges. A dependent reply needs its actual antecedent;
            # a self-contained update does not depend on a thread's ACK fallback.
            if reply_target:
                if reply_target not in candidates or reply_target not in prior_ids:
                    return [], "source_followup_antecedent_unavailable"
                required.add(reply_target)
            # Durable conversation membership has already been established and
            # every captured sender/message verified. Other members' statements
            # stay attributed to them; membership does not imply a shared owner.
            member_context = set(captured) & prior_ids if not native_root else set()
            antecedents = member_context or {
                event_id
                for event_id, (_, text) in candidates.items()
                if event_id in prior_ids
                and (
                    (native_root and event_id == (reply_target or native_root))
                    or (not native_root and diagnostic_link(incoming.question, text))
                )
            }
            if not antecedents or (not member_context and len(antecedents) != 1):
                return [], "source_followup_antecedent_unavailable"
            required.update(antecedents)
            # Only the unique diagnostic antecedent or verified membership
            # establishes this edge; Staff-review requirements do not.
            if not native_root:
                confirmed_ids.update(antecedents)
        if (
            len(required) > 10
            or sum(len(candidates[key][1]) for key in required) > 4000
        ):
            return [], "source_discussion_capacity_reached"
        selected = set(required)
        chars = sum(len(candidates[key][1]) for key in selected)
        for event_id in sorted(
            candidates,
            key=lambda key: abs(visible[key].server_timestamp / 1000 - anchor_time),
        ):
            if event_id in selected:
                continue
            length = len(candidates[event_id][1])
            if len(selected) < 10 and chars + length <= 4000:
                selected.add(event_id)
                chars += length
        speakers = speaker_labels(
            saved,
            focal_sender=owner,
            legacy_sender=incoming.channel_metadata.get(
                "incident_original_owner", owner
            ),
        )
        messages = []
        retrieval_messages = []
        retrieval_proof_ids: set[str] = set()
        for event_id in dict.fromkeys(
            getattr(item, "event_id", None) for item in timeline
        ):
            if event_id not in selected:
                continue
            sender, text = candidates[event_id]
            if sender not in speakers:
                speakers[sender] = f"participant-{len(speakers)}"
            messages.append(
                RoomMessage(
                    role=(
                        "user"
                        if sender == owner
                        else "staff" if resolver.is_staff(sender) else "participant"
                    ),
                    content=text,
                    speaker=speakers[sender],
                )
            )
            if event_id in confirmed_ids and sender == owner:
                retrieval_messages.append(messages[-1])
                retrieval_proof_ids.update(retrieval_proofs.get(event_id, {event_id}))
        if snapshot is not None:
            # ACK text need not enter the prompt, but a native edge through it
            # is part of the retrieval proof and must still survive revalidation.
            selected_ids = selected | {incoming.message_id} | retrieval_proof_ids
            if any(
                sum(getattr(item, "event_id", None) == key for item in timeline) != 1
                for key in selected_ids
            ):
                return [], "source_context_changed"
            snapshot.events = {
                key: _source_event_version(
                    visible[key], resolver, getattr(client, "user_id", None)
                )
                for key in selected_ids
            }
            snapshot.messages = tuple(messages)
            snapshot.confirmed_retrieval_messages = tuple(retrieval_messages)
            snapshot.visible_ids = frozenset(key for key in visible if key)
        return messages, None
