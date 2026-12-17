"""Shared Staff request intake for subscription events and chronological replay.

The existing escalation row owns every request and retained turn. This module has
no Matrix client, provider client, timer, delivery, or learning dependency.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, field, replace
from typing import Any

import aiosqlite
from app.channels.ingress.service import _HIGH_RISK_PATTERNS
from app.channels.plugins.matrix.context_text import context_relationships, context_text
from app.channels.security import PIIDetector
from app.channels.staff_assist.context_incidents import (
    acknowledgement_only,
    gratitude_only,
    new_issue,
)
from app.channels.staff_assist.public_context import RoomMessage
from app.channels.staff_assist.staff_context import (
    StaffContextRequest,
    StaffConversationCoverage,
)
from app.models.escalation import EscalationCreate

WORKFLOW_VERSION = 3
MAX_EXCHANGE_TURNS = 128
MAX_REQUEST_CHARS = 32000
MAX_EXCHANGE_BYTES = 32000


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def obvious_acknowledgement(text: str) -> bool:
    """A yes/no or action confirmation can answer a diagnostic question."""
    return gratitude_only(text) or bool(
        re.fullmatch(r"(?:ok(?:ay)?|great)[.! ]*", text.strip(), re.I)
    )


@dataclass(frozen=True)
class ConversationTurn:
    room_id: str
    event_id: str
    sender_id: str
    timestamp_ms: int
    text: str = ""
    is_staff: bool = False
    is_bot: bool = False
    reply_to_event_id: str | None = None
    thread_root_event_id: str | None = None
    replaces_event_id: str | None = None
    redacts_event_id: str | None = None
    non_text: str | None = None

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> ConversationTurn:
        return cls(
            **{key: value[key] for key in cls.__dataclass_fields__ if key in value}
        )


def conversation_turn(
    room_id: str, event: Any, *, is_staff: bool, is_bot: bool = False
) -> ConversationTurn:
    """Use the same authored-text/native-relation parser for live and replay."""
    source = getattr(event, "source", None) or {}
    content = source.get("content", {}) if isinstance(source, dict) else {}
    content = content if isinstance(content, dict) else {}
    timestamp = getattr(event, "server_timestamp", None)
    if type(timestamp) is not int or timestamp < 0:
        raise ValueError("Conversation event needs an actual server timestamp")
    event_id = getattr(event, "event_id", "")
    sender = getattr(event, "sender", "")
    if (
        not room_id
        or not isinstance(event_id, str)
        or not event_id
        or not isinstance(sender, str)
        or not sender
    ):
        raise ValueError("Conversation event identity is missing")
    redacts = (
        getattr(event, "redacts", None)
        or content.get("redacts")
        or source.get("redacts")
    )
    msgtype = content.get("msgtype")
    non_text = (
        msgtype
        if isinstance(msgtype, str) and msgtype not in {"m.text", "m.notice", "m.emote"}
        else None
    )
    text = (
        context_text(event)
        if not non_text
        else f"[Attachment: {non_text}; contents unavailable]"
    )
    return ConversationTurn(
        room_id=room_id,
        event_id=event_id,
        sender_id=sender,
        timestamp_ms=timestamp,
        text=PIIDetector().redact(text).replace("@", "＠").strip(),
        is_staff=is_staff,
        is_bot=is_bot,
        redacts_event_id=redacts if isinstance(redacts, str) else None,
        non_text=non_text,
        **context_relationships(event),
    )


def effective_turns(turns: list[ConversationTurn]) -> list[ConversationTurn]:
    """Project only observed, author-valid edits; preserve original stored events."""
    known = {turn.event_id: turn for turn in turns}
    redacted = {turn.redacts_event_id for turn in turns if turn.redacts_event_id}
    replacements: dict[str, ConversationTurn] = {}
    for turn in sorted(turns, key=lambda item: (item.timestamp_ms, item.event_id)):
        target = known.get(turn.replaces_event_id or "")
        if (
            target
            and turn.sender_id == target.sender_id
            and turn.event_id not in redacted
        ):
            replacements[target.event_id] = turn
    projected = []
    for turn in turns:
        if turn.replaces_event_id or turn.redacts_event_id or turn.event_id in redacted:
            continue
        replacement = replacements.get(turn.event_id)
        projected.append(
            replace(
                replacement,
                reply_to_event_id=turn.reply_to_event_id,
                thread_root_event_id=turn.thread_root_event_id,
            )
            if replacement
            else turn
        )
    return sorted(projected, key=lambda item: (item.timestamp_ms, item.event_id))


def native_request_ids(
    turns: list[ConversationTurn] | tuple[ConversationTurn, ...],
    requester_ids: set[str],
    *,
    projected: bool = False,
) -> set[str]:
    """Follow native links and author-valid edit aliases, never room proximity."""
    turns = tuple(turns) if projected else tuple(effective_turns(list(turns)))
    linked = set(requester_ids)
    while True:
        added = {
            turn.event_id
            for turn in turns
            if turn.reply_to_event_id in linked
            or turn.thread_root_event_id in linked
            or turn.replaces_event_id in linked
        }
        added.update(
            turn.replaces_event_id
            for turn in turns
            if turn.replaces_event_id and turn.event_id in linked | added
        )
        if added <= linked:
            return linked
        linked.update(added)


@dataclass(frozen=True)
class IntakeResult:
    case_id: int | None = None
    created: bool = False
    changed: bool = False
    affected_case_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class RequestSnapshot:
    case_id: int
    room_id: str
    requester_id: str
    revision: int
    turns: tuple[ConversationTurn, ...]
    last_requester_at_ms: int
    kind: str = "note"
    previous_generated_snapshot: dict[str, Any] | None = None
    overflow: bool = False
    omitted_event_ids: tuple[str, ...] = ()
    observed_at_ms: int = 0
    draft_presented: bool = False
    replacement_allowed: bool = False
    speaker_aliases: dict[str, str] = field(default_factory=dict)
    request_started_at_ms: int = 0
    staff_replied: bool = False
    admission_event_ids: tuple[str, ...] = ()
    prior_request: dict[str, Any] | None = None

    def should_draft(self, decision: Any) -> bool:
        """A withheld first draft can use the one bounded replacement slot."""
        return (
            self.kind != "admission"
            and decision.category == "unanswered_support_request"
            and not self.staff_replied
            and not self.staff_reply_event_ids(decision.selected_event_ids)
            and (
                self.kind == "note"
                or (decision.material_change and self.has_new_requester_facts)
                or self.replacement_allowed
            )
        )

    @property
    def has_new_requester_facts(self) -> bool:
        previous_ids = {
            message["event_id"]
            for message in (self.previous_generated_snapshot or {}).get("messages", [])
            if message.get("role") == "requester"
        }
        return any(
            turn.sender_id == self.requester_id
            and not turn.is_staff
            and not turn.non_text
            and bool(turn.text.strip())
            and turn.event_id not in previous_ids
            and not obvious_acknowledgement(turn.text)
            for turn in self.turns
        )

    def valid_new_request_evidence(self, event_ids: list[str]) -> bool:
        selected = set(event_ids)
        return (
            bool(selected)
            and len(selected) == len(event_ids)
            and selected <= set(self.admission_event_ids)
            and any(
                turn.event_id in selected
                and turn.sender_id == self.requester_id
                and not turn.is_staff
                and not turn.is_bot
                and not turn.non_text
                and bool(turn.text.strip())
                and not acknowledgement_only(turn.text)
                for turn in self.turns
            )
        )

    def staff_reply_event_ids(
        self, selected_event_ids: list[str] | None = None
    ) -> tuple[str, ...]:
        """Native replies are certain; unthreaded membership comes from the gate.

        A Staff diagnostic question already counts as taking the request, even
        while the issue remains open. Prior Staff context for a distinct new
        request must not count, nor may unrelated room presence create a hold.
        """
        own = [
            turn
            for turn in self.turns
            if turn.sender_id == self.requester_id and not turn.is_staff
        ]
        started_at = self.request_started_at_ms or min(
            (turn.timestamp_ms for turn in own), default=0
        )
        own_ids = {
            event_id
            for turn in own
            for event_id in (turn.event_id, turn.replaces_event_id)
            if event_id
        }
        linked_ids = native_request_ids(self.turns, own_ids, projected=True)
        selected = set(selected_event_ids or [])
        return tuple(
            turn.event_id
            for turn in self.turns
            if turn.is_staff
            and not turn.is_bot
            and turn.timestamp_ms >= started_at
            and (
                turn.event_id in linked_ids
                or (
                    not turn.reply_to_event_id
                    and not turn.thread_root_event_id
                    and turn.event_id in selected
                )
            )
        )

    @property
    def version(self) -> str:
        value = [self.case_id, self.revision, [asdict(turn) for turn in self.turns]]
        if self.kind == "admission":
            value = ["request-admission-v1", *value, self.prior_request]
        return _digest(value)

    @property
    def anchor(self) -> ConversationTurn | None:
        own = [
            turn
            for turn in self.turns
            if turn.sender_id == self.requester_id
            and not turn.is_staff
            and not turn.is_bot
            and not turn.non_text
            and bool(turn.text.strip())
            and not acknowledgement_only(turn.text)
        ]
        return own[-1] if own else None

    def prompt_payload(self) -> dict[str, Any]:
        speakers = {**self.speaker_aliases, self.requester_id: "requester"}
        messages = []
        for turn in self.turns:
            speakers.setdefault(turn.sender_id, f"participant-{len(speakers)}")
            messages.append(
                {
                    "event_id": turn.event_id,
                    "speaker": speakers[turn.sender_id],
                    "role": (
                        "staff"
                        if turn.is_staff
                        else (
                            "requester"
                            if turn.sender_id == self.requester_id
                            else "participant"
                        )
                    ),
                    "text": turn.text,
                    "reply_to": turn.reply_to_event_id,
                    "thread_root": turn.thread_root_event_id,
                }
            )
        payload = {
            "messages": messages,
            "previous_generated_request": self.previous_generated_snapshot,
            "omitted_event_ids": list(self.omitted_event_ids),
        }
        if self.kind == "admission":
            payload["candidate_event_ids"] = list(self.admission_event_ids)
            payload["prior_request"] = self.prior_request
        return payload


def selected_staff_request(
    snapshot: RequestSnapshot, decision: Any, evidence: list[Any]
) -> StaffContextRequest:
    """One conversion shared by live drafting and replay; never add future turns."""
    selected = set(decision.selected_event_ids)
    parent_ids = {
        target
        for turn in snapshot.turns
        if turn.event_id in selected
        for target in (turn.reply_to_event_id, turn.thread_root_event_id)
        if target
    }
    selected.update(
        turn.event_id
        for turn in snapshot.turns
        if turn.non_text
        and turn.sender_id == snapshot.requester_id
        and (turn.event_id in parent_ids or turn.replaces_event_id in parent_ids)
    )
    turns = [turn for turn in snapshot.turns if turn.event_id in selected]
    # An effective edit represents its observed, author-valid original as well.
    present_ids = selected | {
        turn.replaces_event_id for turn in turns if turn.replaces_event_id
    }
    own = [
        turn.text
        for turn in turns
        if turn.sender_id == snapshot.requester_id
        and not turn.is_staff
        and not turn.non_text
        and bool(turn.text.strip())
    ]
    speakers = {**snapshot.speaker_aliases, snapshot.requester_id: "requester"}
    messages = []
    for turn in turns:
        speakers.setdefault(turn.sender_id, f"participant-{len(speakers)}")
        for offset in range(0, len(turn.text), 4000):
            messages.append(
                RoomMessage(
                    role=(
                        "staff"
                        if turn.is_staff
                        else (
                            "user"
                            if turn.sender_id == snapshot.requester_id
                            else "participant"
                        )
                    ),
                    content=turn.text[offset : offset + 4000],
                    speaker=speakers[turn.sender_id],
                )
            )
    return StaffContextRequest(
        question="\n".join(own),
        recent_messages=messages,
        evidence=evidence,
        conversation_coverage=StaffConversationCoverage(
            status="bounded_observed",
            missing_parent_event_ids=sorted(
                {
                    target
                    for turn in turns
                    for target in (turn.reply_to_event_id, turn.thread_root_event_id)
                    if target and target not in present_ids
                }
            )[:256],
            omitted_event_ids=list(snapshot.omitted_event_ids)[:256],
            attachment_event_ids=[turn.event_id for turn in turns if turn.non_text][
                :256
            ],
            unselected_event_count=len(snapshot.turns) - len(turns),
        ),
        high_risk_action=any(
            re.search(pattern, "\n".join(own), re.I) for pattern in _HIGH_RISK_PATTERNS
        ),
    )


class StaffConversationCoordinator:
    """Durable request grouping; only new spend-bound trials use this version."""

    def __init__(
        self,
        escalation_service: Any,
        trial_id: str,
        *,
        first_response_delay_seconds: float,
    ):
        self.service = escalation_service
        self.db_path = escalation_service.repository.db_path
        self.trial_id = trial_id
        self.delay_ms = int(first_response_delay_seconds * 1000)
        self._lock = asyncio.Lock()
        self._recent: dict[str, list[ConversationTurn]] = {}

    async def _rows(self, room_id: str | None = None) -> list[Any]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            sql = "SELECT id, user_id, status, channel_metadata FROM escalations WHERE channel='matrix' AND json_extract(channel_metadata,'$.context_workflow_version')=3 AND json_extract(channel_metadata,'$.context_trial_id')=?"
            params: list[Any] = [self.trial_id]
            if room_id is not None:
                sql += " AND json_extract(channel_metadata,'$.room_id')=?"
                params.append(room_id)
            return list(
                await (await db.execute(sql + " ORDER BY id", params)).fetchall()
            )

    async def _change(self, case_id: int, **changes: Any) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (
                await db.execute(
                    "SELECT channel_metadata FROM escalations WHERE id=?", (case_id,)
                )
            ).fetchone()
            if not row:
                raise ValueError("Request no longer exists")
            metadata = json.loads(row[0] or "{}")
            # Intake can race a visibility check after reading the exchange.
            # Exclusions only grow. Merge under the write lock so a stale
            # intake snapshot cannot resurrect a redacted or changed event.
            key = "conversation_invalidated_event_ids"
            if key in changes:
                changes[key] = sorted(set(metadata.get(key, ())).union(changes[key]))
            metadata.update(changes)
            await db.execute(
                "UPDATE escalations SET channel_metadata=? WHERE id=?",
                (json.dumps(metadata), case_id),
            )
            await db.commit()

    async def ingest(
        self, turn: ConversationTurn, *, now_ms: int, allow_new: bool = True
    ) -> IntakeResult:
        if turn.timestamp_ms > now_ms:
            raise ValueError("Future events cannot enter a request snapshot")
        if turn.is_bot:
            return IntakeResult()
        async with self._lock:
            rows = await self._rows(turn.room_id)
            states = [
                (row, json.loads(row["channel_metadata"] or "{}")) for row in rows
            ]
            known_member = any(
                any(
                    item["event_id"] == turn.event_id
                    for item in [
                        *metadata.get("incident_messages", []),
                        *metadata.get("conversation_admission_pending", []),
                        *metadata.get("conversation_admission_observed", []),
                    ]
                )
                for _, metadata in states
            )
            known_neighbor = any(
                any(
                    item["event_id"] == turn.event_id
                    for item in metadata.get("conversation_exchange", [])
                )
                for _, metadata in states
            )
            # A bounded context read can see a new requester before their real
            # subscription callback. That incidental observation is not intake.
            if known_member or (known_neighbor and (not allow_new or turn.is_staff)):
                return IntakeResult()
            recent = self._recent.setdefault(turn.room_id, [])
            if not any(item.event_id == turn.event_id for item in recent):
                recent.append(turn)
                del recent[:-MAX_EXCHANGE_TURNS]
            target = (
                turn.replaces_event_id
                or turn.thread_root_event_id
                or turn.reply_to_event_id
                or turn.redacts_event_id
            )
            linked = []
            for row, metadata in states:
                members = [
                    *metadata.get("incident_messages", []),
                    *metadata.get("conversation_admission_pending", []),
                ]
                found = next(
                    (item for item in members if item["event_id"] == target), None
                )
                if found:
                    if turn.replaces_event_id and found["sender_id"] != turn.sender_id:
                        return IntakeResult()
                    linked.append((row, metadata))
            own = [
                (row, metadata)
                for row, metadata in states
                if row["user_id"] == turn.sender_id
            ]
            chosen = (
                linked[-1]
                if linked
                else own[-1] if own and allow_new and not turn.non_text else None
            )
            admission = False
            if chosen is not None:
                row, metadata = chosen
                pending_ids = {
                    item["event_id"]
                    for item in metadata.get("conversation_admission_pending", [])
                }
                pending_target = target in pending_ids
                prior_finished = (
                    row["status"] not in {"pending", "in_review"}
                    or metadata.get("conversation_resolved")
                    or metadata.get("conversation_staff_replied")
                    or metadata.get("conversation_staff_replied_after_draft")
                    or metadata.get("conversation_generation_count", 0) >= 1
                )
                # Native chains, edits and acknowledgements remain with their
                # known request. Unlinked new questions require semantic proof.
                admission = (
                    pending_target
                    or bool(
                        not linked
                        and metadata.get("conversation_admission_pending")
                        and turn.sender_id == row["user_id"]
                        and not turn.is_staff
                    )
                    or bool(
                        allow_new
                        and not linked
                        and not turn.is_staff
                        and not turn.replaces_event_id
                        and not turn.redacts_event_id
                        and not turn.non_text
                        and not acknowledgement_only(turn.text)
                        and not metadata.get("conversation_delivery_uncertain")
                        and (
                            prior_finished
                            or metadata.get("conversation_admission_pending")
                            or new_issue(turn.text)
                        )
                    )
                )
            created = False
            if (
                allow_new
                and chosen is None
                and not (
                    turn.is_staff
                    or turn.replaces_event_id
                    or turn.redacts_event_id
                    or acknowledgement_only(turn.text)
                    or not turn.text
                    or turn.non_text
                )
            ):
                metadata = {
                    "response_kind": "public_context",
                    "delivery_audience": "staff_room",
                    "context_workflow_version": 3,
                    "context_trial_id": self.trial_id,
                    "room_id": turn.room_id,
                    "source_event_id": turn.event_id,
                    "conversation_requester_id": turn.sender_id,
                    "conversation_request_started_at_ms": turn.timestamp_ms,
                    "conversation_revision": 0,
                    "conversation_last_gate_revision": -1,
                    "conversation_last_requester_at_ms": turn.timestamp_ms,
                    "conversation_exchange": [],
                    "incident_messages": [],
                    "context_status": "preparing",
                    "context_reason": "request_waiting",
                    "model_called": False,
                    "model_call_status": "not_started",
                }
                case = await self.service.create_escalation(
                    EscalationCreate(
                        message_id="matrix-context:"
                        + _digest([turn.room_id, turn.event_id]),
                        channel="matrix",
                        user_id=turn.sender_id,
                        username=None,
                        question=turn.text[:4000],
                        ai_draft_answer="No Staff draft generated yet.",
                        confidence_score=0,
                        routing_action="needs_human",
                        routing_reason="request_waiting",
                        channel_metadata=metadata,
                    )
                )
                row = {"id": case.id, "user_id": turn.sender_id, "status": "pending"}
                chosen = (row, metadata)
                states.append(chosen)
                created = True
            affected = []
            for row, metadata in states:
                is_chosen = chosen is not None and row["id"] == chosen[0]["id"]
                if row["status"] not in {"pending", "in_review"} and not is_chosen:
                    continue
                if metadata.get("conversation_resolved") and not is_chosen:
                    continue
                exchange = metadata.get("conversation_exchange", [])
                if created and is_chosen:
                    exchange = [
                        asdict(item) for item in recent if item.timestamp_ms <= now_ms
                    ]
                elif not any(item["event_id"] == turn.event_id for item in exchange):
                    exchange = [*exchange, asdict(turn)]
                members = metadata.get("incident_messages", [])
                pending = list(metadata.get("conversation_admission_pending", []))
                if is_chosen and admission:
                    pending.append(asdict(turn))
                elif is_chosen:
                    members = [*members, asdict(turn)]
                # A Staff reply can arrive before its requester event. Reconcile
                # captured native relations now, before optional context is trimmed,
                # so proven Staff ownership survives trimming and process restart.
                requester_members = [
                    item
                    for item in members
                    if item["sender_id"] == row["user_id"] and not item.get("is_staff")
                ]
                requester_ids = {item["event_id"] for item in requester_members}
                native_ids = native_request_ids(
                    tuple(ConversationTurn.from_dict(item) for item in exchange),
                    requester_ids,
                )
                started_at = metadata.get("conversation_request_started_at_ms") or min(
                    (item["timestamp_ms"] for item in requester_members), default=0
                )
                native_staff_ids = [
                    item["event_id"]
                    for item in exchange
                    if item.get("is_staff")
                    and not item.get("is_bot")
                    and not item.get("redacts_event_id")
                    and item["timestamp_ms"] >= started_at
                    and item["event_id"] in native_ids
                ]
                # Save exclusions before trimming. A peer and even its edit
                # can disappear from the window while the previous draft
                # still references them. Do not retain unrelated room IDs.
                previous = metadata.get("conversation_generated_snapshot") or {}
                blocked = self._excluded_event_ids(
                    {**metadata, "conversation_exchange": exchange}, now_ms=now_ms
                )
                reusable = {
                    item["event_id"]
                    for item in [*exchange, *previous.get("messages", []), *pending]
                }
                persisted = set(metadata.get("conversation_invalidated_event_ids", []))
                persisted.update(blocked & reusable)
                # Required requester/member turns survive neighborhood trimming.
                required = {item["event_id"] for item in members}
                optional = [
                    item for item in exchange if item["event_id"] not in required
                ][-MAX_EXCHANGE_TURNS:]
                exchange = list(
                    {item["event_id"]: item for item in [*members, *optional]}.values()
                )
                aliases = dict(
                    metadata.get(
                        "conversation_speaker_aliases", {row["user_id"]: "requester"}
                    )
                )
                for item in exchange:
                    aliases.setdefault(item["sender_id"], f"participant-{len(aliases)}")
                changes: dict[str, Any] = {
                    "conversation_exchange": exchange,
                    "conversation_invalidated_event_ids": sorted(persisted),
                    "incident_messages": members,
                    "conversation_speaker_aliases": aliases,
                }
                if is_chosen and admission:
                    affected.append(row["id"])
                elif (
                    pending
                    and metadata.get("conversation_admission_running_revision")
                    is not None
                ):
                    changes["conversation_admission_revision"] = (
                        metadata.get("conversation_admission_revision", 0) + 1
                    )
                obvious_ack = (
                    obvious_acknowledgement(turn.text)
                    and not turn.replaces_event_id
                    and not turn.redacts_event_id
                )
                changed = (is_chosen and not admission and not obvious_ack) or (
                    turn.sender_id != row["user_id"]
                    and not obvious_ack
                    and metadata.get("conversation_running_revision") is not None
                )
                if (
                    (metadata.get("conversation_gate") or {}).get("category")
                    in {"not_a_request", "helping_another"}
                    and turn.sender_id != row["user_id"]
                    and metadata.get("conversation_running_revision") is None
                ):
                    # Keep helper context and native Staff ownership, but only
                    # new requester facts can reopen a filtered non-request.
                    changed = False
                if native_staff_ids:
                    changes["conversation_staff_replied"] = True
                    changes["conversation_staff_reply_event_ids"] = list(
                        dict.fromkeys(
                            [
                                *metadata.get("conversation_staff_reply_event_ids", []),
                                *native_staff_ids,
                            ]
                        )
                    )
                    if metadata.get("conversation_generation_count", 0):
                        changes["conversation_staff_replied_after_draft"] = True
                if changed:
                    if pending and is_chosen and not admission:
                        changes["conversation_admission_request_pending"] = True
                    changes["conversation_revision"] = (
                        metadata.get("conversation_revision", 0) + 1
                    )
                    affected.append(row["id"])
                if (
                    is_chosen
                    and not admission
                    and turn.sender_id == row["user_id"]
                    and not turn.is_staff
                ):
                    changes["conversation_last_requester_at_ms"] = max(
                        turn.timestamp_ms,
                        metadata.get("conversation_last_requester_at_ms", 0),
                    )
                await self._change(row["id"], **changes)
                if is_chosen and admission:
                    await self._queue_admission(row["id"], turn)
            return IntakeResult(
                chosen[0]["id"] if chosen else None,
                created,
                bool(affected),
                tuple(affected),
            )

    @staticmethod
    def _excluded_event_ids(metadata: dict[str, Any], *, now_ms: int) -> set[str]:
        """Exclude observed redactions and edit aliases from prompt projections."""
        exchange = [
            item
            for item in metadata.get("conversation_exchange", [])
            if item["timestamp_ms"] <= now_ms
        ]
        excluded = set(metadata.get("conversation_invalidated_event_ids", []))
        excluded.update(
            item["redacts_event_id"]
            for item in exchange
            if item.get("redacts_event_id")
        )
        while True:
            aliases = {
                item["event_id"]
                for item in exchange
                if item.get("replaces_event_id") in excluded
            }
            aliases.update(
                edit
                for edit, original in metadata.get(
                    "conversation_generated_edits", {}
                ).items()
                if original in excluded
            )
            if aliases <= excluded:
                return excluded
            excluded.update(aliases)

    async def snapshot(self, case_id: int, *, now_ms: int) -> RequestSnapshot:
        case = await self.service.repository.get_by_id(case_id)
        if case is None:
            raise ValueError("Request no longer exists")
        metadata = case.channel_metadata or {}
        if metadata.get("conversation_admission_pending"):
            return self._admission_snapshot(case, metadata, now_ms=now_ms)
        invalidated = self._excluded_event_ids(metadata, now_ms=now_ms)
        raw = [
            ConversationTurn.from_dict(item)
            for item in metadata.get("conversation_exchange", [])
            if item["timestamp_ms"] <= now_ms
            and item["event_id"] not in invalidated
            and item.get("replaces_event_id") not in invalidated
        ]
        turns = effective_turns(raw)
        required = {item["event_id"] for item in metadata.get("incident_messages", [])}
        own = [
            turn
            for turn in turns
            if turn.sender_id == case.user_id
            and (turn.event_id in required or turn.replaces_event_id in required)
        ]
        parent_ids = {
            target
            for turn in own
            for target in (turn.reply_to_event_id, turn.thread_root_event_id)
            if target
        }
        parents = [
            turn
            for turn in turns
            if turn.sender_id == case.user_id
            and (turn.event_id in parent_ids or turn.replaces_event_id in parent_ids)
            and turn not in own
        ]
        others = [turn for turn in turns if turn.sender_id != case.user_id]
        # Native members are required; neighbors are optional, explicitly bounded.
        linked = [
            turn
            for turn in others
            if turn.event_id in required
            or turn.replaces_event_id in required
            or turn.reply_to_event_id in required
            or turn.thread_root_event_id in required
        ]
        selected = [*own, *parents, *linked]
        aliases = metadata.get("conversation_speaker_aliases", {})

        def fits(items):
            return (
                len(items) <= MAX_EXCHANGE_TURNS
                and sum(len(turn.text.encode("utf-8")) for turn in items)
                <= MAX_EXCHANGE_BYTES
                and sum(max(1, (len(turn.text) + 3999) // 4000) for turn in items)
                <= 128
                and len({turn.sender_id for turn in items}) <= 100
                and all(
                    aliases.get(turn.sender_id, "requester") == "requester"
                    or int(aliases[turn.sender_id].split("-")[-1]) <= 99
                    for turn in items
                )
            )

        overflow = len(
            "\n".join(turn.text for turn in own)
        ) > MAX_REQUEST_CHARS or not fits(selected)
        selected_ids = {turn.event_id for turn in selected}
        omitted = list(invalidated)
        for turn in reversed(others):
            if turn.event_id in selected_ids:
                continue
            if fits([*selected, turn]):
                selected.append(turn)
            else:
                omitted.append(turn.event_id)
        selected.sort(key=lambda turn: (turn.timestamp_ms, turn.event_id))
        previous = metadata.get("conversation_generated_snapshot")
        if previous is not None:
            previous = {
                **previous,
                "messages": [
                    item
                    for item in previous.get("messages", [])
                    if item["event_id"] not in invalidated
                    and item.get("replaces_event_id") not in invalidated
                ],
            }
        return RequestSnapshot(
            case_id,
            metadata["room_id"],
            case.user_id,
            metadata.get("conversation_revision", 0),
            tuple(selected),
            metadata.get("conversation_last_requester_at_ms", 0),
            "update" if metadata.get("conversation_generation_count", 0) else "note",
            previous,
            overflow,
            tuple(omitted),
            now_ms,
            bool(metadata.get("conversation_draft_presented")),
            bool(metadata.get("conversation_replacement_allowed")),
            aliases,
            metadata.get("conversation_request_started_at_ms")
            or min(
                (
                    item["timestamp_ms"]
                    for item in metadata.get("incident_messages", [])
                    if item["sender_id"] == case.user_id
                ),
                default=0,
            ),
            bool(
                metadata.get("conversation_staff_replied")
                or metadata.get("conversation_staff_replied_after_draft")
            ),
        )

    async def invalidate_visible_event(
        self, snapshot: RequestSnapshot, event_id: str
    ) -> None:
        """Retain historical evidence while excluding a disproved server version."""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (
                await db.execute(
                    "SELECT channel_metadata FROM escalations WHERE id=?",
                    (snapshot.case_id,),
                )
            ).fetchone()
            if not row:
                return
            metadata = json.loads(row[0] or "{}")
            ids = metadata.get("conversation_invalidated_event_ids", [])
            if event_id in ids:
                return
            metadata["conversation_invalidated_event_ids"] = [*ids, event_id]
            metadata["conversation_revision"] = (
                metadata.get("conversation_revision", 0) + 1
            )
            if snapshot.kind == "admission":
                metadata["conversation_admission_revision"] = (
                    metadata.get("conversation_admission_revision", 0) + 1
                )
            await db.execute(
                "UPDATE escalations SET channel_metadata=? WHERE id=?",
                (json.dumps(metadata), snapshot.case_id),
            )
            await db.commit()

    async def _queue_admission(self, case_id: int, turn: ConversationTurn) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (
                await db.execute(
                    "SELECT channel_metadata, user_id FROM escalations WHERE id=?",
                    (case_id,),
                )
            ).fetchone()
            metadata = json.loads(row[0] or "{}")
            pending = metadata.get("conversation_admission_pending", [])
            observed = [*pending, *metadata.get("conversation_admission_observed", [])]
            if any(item["event_id"] == turn.event_id for item in observed):
                return
            if not pending:
                running = metadata.get("conversation_running_revision")
                draft_pending = (
                    running is not None
                    and (metadata.get("conversation_gate") or {}).get("category")
                    == "unanswered_support_request"
                    and (
                        not metadata.get("conversation_draft_presented")
                        or metadata.get("conversation_generated_revision", -1) < running
                    )
                )
                metadata["conversation_admission_request_pending"] = (
                    metadata.get("conversation_last_gate_revision", -1)
                    < metadata.get("conversation_revision", 0)
                    or draft_pending
                )
            metadata["conversation_admission_pending"] = [*pending, asdict(turn)]
            metadata["conversation_revision"] = (
                metadata.get("conversation_revision", 0) + 1
            )
            metadata["conversation_admission_revision"] = (
                metadata.get("conversation_admission_revision", 0) + 1
            )
            if turn.sender_id == row[1] and not turn.is_staff:
                metadata["conversation_admission_last_requester_at_ms"] = max(
                    turn.timestamp_ms,
                    metadata.get("conversation_admission_last_requester_at_ms", 0),
                )
            await db.execute(
                "UPDATE escalations SET channel_metadata=? WHERE id=?",
                (json.dumps(metadata), case_id),
            )
            await db.commit()

    def admission_call_guard(self, snapshot: RequestSnapshot) -> str | None:
        """Recheck a claimed admission at the synchronous provider boundary."""
        with closing(sqlite3.connect(self.db_path)) as db:
            row = db.execute(
                "SELECT channel_metadata FROM escalations WHERE id=?",
                (snapshot.case_id,),
            ).fetchone()
        metadata = json.loads(row[0] or "{}") if row else {}
        if (
            not metadata.get("conversation_admission_pending")
            or metadata.get("conversation_admission_revision") != snapshot.revision
            or metadata.get("conversation_admission_running_revision")
            != snapshot.revision
            or metadata.get("conversation_admission_uncertain")
            or metadata.get("conversation_delivery_uncertain")
        ):
            return "request_admission_changed"
        return None

    def request_call_guard(
        self, snapshot: RequestSnapshot, *, now_ms: int | None = None
    ) -> str | None:
        """Validate the durable claim immediately before a queued provider call."""
        with closing(sqlite3.connect(self.db_path)) as db:
            row = db.execute(
                "SELECT channel_metadata, status FROM escalations WHERE id=?",
                (snapshot.case_id,),
            ).fetchone()
        metadata = json.loads(row[0] or "{}") if row else {}
        if (
            not row
            or row[1] not in {"pending", "in_review"}
            or metadata.get("conversation_revision") != snapshot.revision
            or metadata.get("conversation_running_revision") != snapshot.revision
            or metadata.get("conversation_resolved")
            or metadata.get("conversation_staff_replied")
            or metadata.get("conversation_staff_replied_after_draft")
            or metadata.get("conversation_delivery_uncertain")
            or metadata.get("conversation_admission_pending")
        ):
            return "conversation_changed"
        if (
            now_ms is not None
            and metadata.get("conversation_last_requester_at_ms", 0)
            > snapshot.last_requester_at_ms
            and metadata["conversation_last_requester_at_ms"] + self.delay_ms > now_ms
        ):
            return "conversation_quiet_period_restarted"
        return None

    def _admission_snapshot(
        self, case: Any, metadata: dict[str, Any], *, now_ms: int
    ) -> RequestSnapshot:
        excluded = self._excluded_event_ids(metadata, now_ms=now_ms)
        pending = [
            ConversationTurn.from_dict(item)
            for item in metadata.get("conversation_admission_pending", [])
            if item["timestamp_ms"] <= now_ms
            and item["event_id"] not in excluded
            and item.get("replaces_event_id") not in excluded
        ]
        effective = effective_turns(pending)
        own = [
            turn
            for turn in effective
            if turn.sender_id == case.user_id and not turn.is_staff
        ]
        # Edits replace authored text, not the time the request first existed.
        # Keep assistance that arrived between the original and its correction.
        own_source_ids = {
            event_id
            for turn in own
            for event_id in (turn.event_id, turn.replaces_event_id)
            if event_id
        }
        start = min(
            (turn.timestamp_ms for turn in pending if turn.event_id in own_source_ids),
            default=now_ms,
        )
        pending_ids = {turn.event_id for turn in effective}
        parent_ids = {
            target
            for turn in own
            for target in (turn.reply_to_event_id, turn.thread_root_event_id)
            if target
        }
        neighbors = effective_turns(
            [
                ConversationTurn.from_dict(item)
                for item in metadata.get("conversation_exchange", [])
                if item["timestamp_ms"] <= now_ms
                and (
                    (
                        start <= item["timestamp_ms"]
                        and item["sender_id"] != case.user_id
                    )
                    or (
                        (
                            item["sender_id"] == case.user_id
                            and item.get("non_text")
                            and item["event_id"] in parent_ids
                        )
                        or item.get("replaces_event_id") in parent_ids
                        or item.get("redacts_event_id") in parent_ids
                    )
                )
                and item["event_id"] not in excluded
                and item.get("replaces_event_id") not in excluded
            ]
        )
        selected = [
            *effective,
            *(turn for turn in neighbors if turn.event_id not in pending_ids),
        ]
        selected.sort(key=lambda turn: (turn.timestamp_ms, turn.event_id))
        prior = [
            ConversationTurn.from_dict(item)
            for item in metadata.get("incident_messages", [])
            if item["timestamp_ms"] <= now_ms
            and item["event_id"] not in excluded
            and item.get("replaces_event_id") not in excluded
        ]
        prior_payload = {
            "case_id": case.id,
            "status": case.status.value,
            "staff_replied": bool(
                metadata.get("conversation_staff_replied")
                or metadata.get("conversation_staff_replied_after_draft")
            ),
            "generation_count": metadata.get("conversation_generation_count", 0),
            "messages": [
                {
                    "event_id": turn.event_id,
                    "role": (
                        "requester"
                        if turn.sender_id == case.user_id
                        else "staff" if turn.is_staff else "participant"
                    ),
                    "text": turn.text,
                }
                for turn in effective_turns(prior)
            ],
            "unassessed_candidate_event_ids": [
                item["event_id"]
                for item in metadata.get("conversation_admission_observed", [])
            ],
        }
        overflow = (
            len(selected) > MAX_EXCHANGE_TURNS
            or sum(len(turn.text.encode("utf-8")) for turn in [*selected, *prior])
            > MAX_EXCHANGE_BYTES
        )
        return RequestSnapshot(
            case_id=case.id,
            room_id=metadata["room_id"],
            requester_id=case.user_id,
            revision=metadata.get("conversation_admission_revision", 0),
            turns=tuple(selected),
            last_requester_at_ms=metadata.get(
                "conversation_admission_last_requester_at_ms", 0
            ),
            kind="admission",
            overflow=overflow,
            observed_at_ms=now_ms,
            speaker_aliases=metadata.get("conversation_speaker_aliases", {}),
            request_started_at_ms=start,
            admission_event_ids=tuple(turn.event_id for turn in own),
            prior_request=prior_payload,
        )

    async def _claim_admission(self, snapshot: RequestSnapshot) -> bool:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (
                await db.execute(
                    "SELECT channel_metadata FROM escalations WHERE id=?",
                    (snapshot.case_id,),
                )
            ).fetchone()
            metadata = json.loads(row[0] or "{}") if row else {}
            if (
                not metadata.get("conversation_admission_pending")
                or metadata.get("conversation_admission_revision") != snapshot.revision
                or metadata.get("conversation_admission_last_gate_revision", -1)
                >= snapshot.revision
                or metadata.get("conversation_admission_running_revision") is not None
                or metadata.get("conversation_admission_uncertain")
                or metadata.get("conversation_delivery_uncertain")
                or metadata.get("conversation_running_revision") is not None
                or metadata.get("conversation_admission_last_requester_at_ms", 0)
                + self.delay_ms
                > snapshot.observed_at_ms
            ):
                return False
            metadata["conversation_admission_running_revision"] = snapshot.revision
            await db.execute(
                "UPDATE escalations SET channel_metadata=? WHERE id=?",
                (json.dumps(metadata), snapshot.case_id),
            )
            await db.commit()
            return True

    async def record_admission(
        self,
        snapshot: RequestSnapshot,
        decision: Any = None,
        *,
        failure: dict[str, Any] | None = None,
        usage: Any = None,
    ) -> IntakeResult:
        """Settle a claimed boundary once; promotion and parent receipt commit together."""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (
                await db.execute(
                    "SELECT channel_metadata FROM escalations WHERE id=?",
                    (snapshot.case_id,),
                )
            ).fetchone()
            metadata = json.loads(row[0] or "{}") if row else {}
            history = list(metadata.get("conversation_admission_history", []))
            if any(item["snapshot_version"] == snapshot.version for item in history):
                return IntakeResult()
            if (
                metadata.get("conversation_admission_running_revision")
                != snapshot.revision
            ):
                return IntakeResult()
            current = (
                metadata.get("conversation_admission_revision") == snapshot.revision
                and not metadata.get("conversation_delivery_uncertain")
                and not metadata.get("conversation_admission_uncertain")
            )
            receipt = {
                "snapshot_version": snapshot.version,
                "revision": snapshot.revision,
                "candidate_event_ids": list(snapshot.admission_event_ids),
                "decision": decision.model_dump() if decision else None,
                "failure": failure,
                "usage": usage,
                "current_at_settlement": current,
                "new_case_id": None,
            }
            new_case_id = None
            if current:
                pending = list(metadata.get("conversation_admission_pending", []))
                if decision is not None and decision.relation == "new_request":
                    selected_ids = set(decision.new_request_event_ids)
                    known = {turn.event_id: turn for turn in snapshot.turns}
                    if not snapshot.valid_new_request_evidence(
                        decision.new_request_event_ids
                    ):
                        raise ValueError("invalid_admission_requester_evidence")
                    # Preserve original events needed to project a selected edit.
                    selected_ids.update(
                        known[key].replaces_event_id
                        for key in list(selected_ids)
                        if known[key].replaces_event_id
                    )
                    members = [
                        item
                        for item in pending
                        if item["event_id"] in selected_ids
                        or item.get("replaces_event_id") in selected_ids
                        or item.get("redacts_event_id") in selected_ids
                    ]
                    own = [known[key] for key in decision.new_request_event_ids]
                    parent_ids = {
                        target
                        for turn in own
                        for target in (
                            turn.reply_to_event_id,
                            turn.thread_root_event_id,
                        )
                        if target
                    }
                    anchor = min(
                        own, key=lambda turn: (turn.timestamp_ms, turn.event_id)
                    )
                    promoted_exchange = [
                        asdict(turn)
                        for turn in snapshot.turns
                        if turn.sender_id != snapshot.requester_id
                        or turn.event_id in selected_ids
                        or (
                            turn.non_text
                            and (
                                turn.event_id in parent_ids
                                or turn.replaces_event_id in parent_ids
                            )
                        )
                    ]
                    # Effective attachment edits need their captured originals
                    # when the child's snapshot projects the exchange again.
                    edited_parents = {
                        turn.replaces_event_id: turn
                        for turn in snapshot.turns
                        if turn.non_text
                        and turn.sender_id == snapshot.requester_id
                        and turn.replaces_event_id in parent_ids
                    }
                    promoted_exchange.extend(
                        item
                        for item in metadata.get("conversation_exchange", [])
                        if item["event_id"] in edited_parents
                        and item["sender_id"] == snapshot.requester_id
                        and item.get("non_text")
                    )
                    promoted_exchange.extend(
                        item for item in members if item["event_id"] not in known
                    )
                    promoted_exchange = list(
                        {item["event_id"]: item for item in promoted_exchange}.values()
                    )
                    new_metadata: dict[str, Any] = {
                        "response_kind": "public_context",
                        "delivery_audience": "staff_room",
                        "context_workflow_version": WORKFLOW_VERSION,
                        "context_trial_id": self.trial_id,
                        "room_id": snapshot.room_id,
                        "source_event_id": anchor.event_id,
                        "conversation_requester_id": snapshot.requester_id,
                        "conversation_request_started_at_ms": min(
                            item["timestamp_ms"] for item in members
                        ),
                        "conversation_revision": 1,
                        "conversation_last_gate_revision": -1,
                        "conversation_last_requester_at_ms": max(
                            turn.timestamp_ms for turn in own
                        ),
                        "conversation_exchange": promoted_exchange,
                        "incident_messages": members,
                        "conversation_speaker_aliases": dict(snapshot.speaker_aliases),
                        "conversation_admitted_from_case_id": snapshot.case_id,
                        "conversation_admission_snapshot_version": snapshot.version,
                        "context_status": "preparing",
                        "context_reason": "request_waiting",
                        "model_called": False,
                        "model_call_status": "not_started",
                    }
                    native_ids = native_request_ids(
                        snapshot.turns, selected_ids, projected=True
                    )
                    native_staff_ids = [
                        turn.event_id
                        for turn in snapshot.turns
                        if turn.is_staff
                        and not turn.is_bot
                        and turn.timestamp_ms
                        >= new_metadata["conversation_request_started_at_ms"]
                        and turn.event_id in native_ids
                    ]
                    if native_staff_ids:
                        new_metadata["conversation_staff_replied"] = True
                        new_metadata["conversation_staff_reply_event_ids"] = (
                            native_staff_ids
                        )
                    data = EscalationCreate(
                        message_id="matrix-context:"
                        + _digest([snapshot.room_id, anchor.event_id]),
                        channel="matrix",
                        user_id=snapshot.requester_id,
                        username=None,
                        question="\n".join(turn.text for turn in own)[:4000],
                        ai_draft_answer="No Staff draft generated yet.",
                        confidence_score=0,
                        routing_action="needs_human",
                        routing_reason="request_waiting",
                        channel_metadata=new_metadata,
                    )
                    created = await self.service.repository.create_in_transaction(
                        db, data
                    )
                    new_case_id = created.id
                    receipt["new_case_id"] = new_case_id
                    receipt["unassigned_candidate_event_ids"] = [
                        item["event_id"]
                        for item in pending
                        if item["event_id"]
                        not in {member["event_id"] for member in members}
                    ]
                    if receipt["unassigned_candidate_event_ids"]:
                        metadata["conversation_unassigned_candidates"] = list(
                            dict.fromkeys(
                                [
                                    *metadata.get(
                                        "conversation_unassigned_candidates", []
                                    ),
                                    *receipt["unassigned_candidate_event_ids"],
                                ]
                            )
                        )
                        metadata["context_status"] = "needs_human"
                        metadata["context_reason"] = (
                            "unassigned_request_candidates_review_required"
                        )
                elif decision is not None and decision.relation == "same_request":
                    members = metadata.get("incident_messages", [])
                    existing = {item["event_id"] for item in members}
                    metadata["incident_messages"] = [
                        *members,
                        *(item for item in pending if item["event_id"] not in existing),
                    ]
                    metadata["conversation_revision"] = (
                        metadata.get("conversation_revision", 0) + 1
                    )
                    metadata["conversation_last_requester_at_ms"] = metadata.get(
                        "conversation_admission_last_requester_at_ms", 0
                    )
                if (
                    (
                        new_case_id is not None
                        or (failure or {}).get("reason")
                        == "conversation_no_text_anchor"
                    )
                    and not metadata.get("conversation_admission_request_pending", True)
                    and not metadata.get("conversation_replacement_allowed")
                ):
                    # Neither a promoted nor an invalidated candidate adds
                    # facts to an already handled parent request.
                    metadata["conversation_last_gate_revision"] = metadata.get(
                        "conversation_revision", 0
                    )
                metadata["conversation_admission_observed"] = [
                    *metadata.get("conversation_admission_observed", []),
                    *pending,
                ]
                metadata["conversation_admission_pending"] = []
            history.append(receipt)
            metadata["conversation_admission_history"] = history
            metadata["conversation_admission_last_gate_revision"] = snapshot.revision
            await db.execute(
                "UPDATE escalations SET channel_metadata=? WHERE id=?",
                (json.dumps(metadata), snapshot.case_id),
            )
            await db.commit()
            return IntakeResult(
                new_case_id,
                new_case_id is not None,
                True,
                (new_case_id,) if new_case_id else (snapshot.case_id,),
            )

    async def due(self, *, now_ms: int) -> list[RequestSnapshot]:
        result = []
        for row in await self._rows():
            metadata = json.loads(row["channel_metadata"] or "{}")
            if metadata.get("conversation_admission_pending"):
                if (
                    not metadata.get("conversation_admission_uncertain")
                    and not metadata.get("conversation_delivery_uncertain")
                    and metadata.get("conversation_admission_running_revision") is None
                    and metadata.get("conversation_admission_revision", 0)
                    > metadata.get("conversation_admission_last_gate_revision", -1)
                    and now_ms
                    >= metadata.get("conversation_admission_last_requester_at_ms", 0)
                    + self.delay_ms
                ):
                    result.append(await self.snapshot(row["id"], now_ms=now_ms))
                continue
            if (
                row["status"] not in {"pending", "in_review"}
                or metadata.get("conversation_resolved")
                or metadata.get("conversation_delivery_uncertain")
                or metadata.get("conversation_staff_replied_after_draft")
                or metadata.get("conversation_staff_replied")
            ):
                continue
            if (
                metadata.get("conversation_running_revision") is not None
                or metadata.get("conversation_generation_count", 0) >= 2
            ):
                continue
            if (
                metadata.get("conversation_revision", 0)
                <= metadata.get("conversation_last_gate_revision", -1)
                or now_ms
                < metadata.get("conversation_last_requester_at_ms", 0) + self.delay_ms
            ):
                continue
            snapshot = await self.snapshot(row["id"], now_ms=now_ms)
            if snapshot.staff_reply_event_ids():
                continue
            if any(
                turn.sender_id == snapshot.requester_id
                and not turn.is_staff
                and not acknowledgement_only(turn.text)
                for turn in snapshot.turns
            ):
                result.append(snapshot)
        return result

    async def claim(self, snapshot: RequestSnapshot) -> bool:
        if snapshot.kind == "admission":
            return await self._claim_admission(snapshot)
        if snapshot.staff_replied or snapshot.staff_reply_event_ids():
            return False
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (
                await db.execute(
                    "SELECT channel_metadata, status FROM escalations WHERE id=?",
                    (snapshot.case_id,),
                )
            ).fetchone()
            metadata = json.loads(row[0] or "{}") if row else {}
            if (
                not row
                or row[1] not in {"pending", "in_review"}
                or metadata.get("conversation_resolved")
                or metadata.get("conversation_last_gate_revision", -1)
                >= snapshot.revision
                or metadata.get("conversation_revision") != snapshot.revision
                or metadata.get("conversation_admission_pending")
                or metadata.get("conversation_running_revision") is not None
                or metadata.get("conversation_delivery_uncertain")
                or metadata.get("conversation_staff_replied_after_draft")
                or metadata.get("conversation_staff_replied")
                or metadata.get("conversation_last_requester_at_ms", 0) + self.delay_ms
                > snapshot.observed_at_ms
            ):
                return False
            metadata["conversation_running_revision"] = snapshot.revision
            await db.execute(
                "UPDATE escalations SET channel_metadata=? WHERE id=?",
                (json.dumps(metadata), snapshot.case_id),
            )
            await db.commit()
            return True

    async def record_gate(self, snapshot: RequestSnapshot, decision: Any) -> bool:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (
                await db.execute(
                    "SELECT channel_metadata, status FROM escalations WHERE id=?",
                    (snapshot.case_id,),
                )
            ).fetchone()
            metadata = json.loads(row[0] or "{}") if row else {}
            if (
                not row
                or row[1] not in {"pending", "in_review"}
                or metadata.get("conversation_revision") != snapshot.revision
                or metadata.get("conversation_admission_pending")
                or metadata.get("conversation_staff_replied")
                or metadata.get("conversation_staff_replied_after_draft")
            ):
                return False
            staff_reply_ids = snapshot.staff_reply_event_ids(
                decision.selected_event_ids
            )
            if staff_reply_ids:
                metadata["conversation_staff_replied"] = True
                metadata["conversation_staff_reply_event_ids"] = list(staff_reply_ids)
                if metadata.get("conversation_generation_count", 0):
                    metadata["conversation_staff_replied_after_draft"] = True
            metadata.update(
                conversation_last_gate_revision=snapshot.revision,
                conversation_gate=decision.model_dump(),
                # Filtering commentary is not resolution of a support request.
                # The handled revision already prevents repeat work; a later
                # requester question must still reach ordinary eligibility.
                conversation_resolved=getattr(decision, "request_resolved", False),
            )
            await db.execute(
                "UPDATE escalations SET channel_metadata=? WHERE id=?",
                (json.dumps(metadata), snapshot.case_id),
            )
            await db.commit()
            return True

    async def record_draft(
        self,
        snapshot: RequestSnapshot,
        preview: Any,
        *,
        selected_event_ids: list[str] | None = None,
        presented: bool = True,
    ) -> None:
        case = await self.service.repository.get_by_id(snapshot.case_id)
        metadata = case.channel_metadata or {}
        # A verified handoff consumes the same revision allowance as a
        # generated draft. Provider usage is tracked separately.
        count = metadata.get("conversation_generation_count", 0) + int(
            preview.model_called or bool(getattr(preview, "rendered_note", None))
        )
        selected = set(selected_event_ids or [turn.event_id for turn in snapshot.turns])
        await self._change(
            snapshot.case_id,
            conversation_generation_count=count,
            conversation_last_preview_renderable=bool(
                getattr(preview, "rendered_note", None)
            ),
            conversation_replacement_allowed=False,
            conversation_draft_presented=bool(
                metadata.get("conversation_draft_presented")
                or (presented and getattr(preview, "rendered_note", None))
            ),
            conversation_generated_revision=snapshot.revision,
            conversation_generated_edits={
                turn.event_id: turn.replaces_event_id
                for turn in snapshot.turns
                if turn.event_id in selected and turn.replaces_event_id
            },
            conversation_generated_snapshot={
                "observed_at_ms": snapshot.observed_at_ms,
                "messages": [
                    item
                    for item in snapshot.prompt_payload()["messages"]
                    if item["event_id"] in selected
                ],
            },
            conversation_last_gate_revision=snapshot.revision,
        )

    async def record_withheld(self, snapshot: RequestSnapshot) -> None:
        """Allow one replacement only for a renderable draft invalidated by input."""
        case = await self.service.repository.get_by_id(snapshot.case_id)
        metadata = case.channel_metadata or {}
        delivery = metadata.get("staff_note_delivery")
        not_attempted = delivery is None or delivery.get("operation_started") is False
        allowed = (
            metadata.get("conversation_generation_count") == 1
            and metadata.get("conversation_last_preview_renderable")
            and metadata.get("conversation_revision") != snapshot.revision
            and metadata.get("context_status") == "deferred"
            and not metadata.get("staff_note_event_id")
            and not_attempted
        )
        await self._change(
            snapshot.case_id, conversation_replacement_allowed=bool(allowed)
        )

    async def record_delivery(self, snapshot: RequestSnapshot) -> None:
        """Record sink acceptance; never a claim about Staff judgment or reuse."""
        await self._change(snapshot.case_id, conversation_draft_presented=True)

    async def finish(
        self, snapshot: RequestSnapshot, *, uncertain: bool = False
    ) -> None:
        if snapshot.kind == "admission":
            await self._change(
                snapshot.case_id,
                conversation_admission_running_revision=None,
                conversation_admission_uncertain=uncertain,
            )
            return
        await self._change(
            snapshot.case_id,
            conversation_running_revision=None,
            conversation_delivery_uncertain=uncertain,
        )

    async def is_current(self, snapshot: RequestSnapshot) -> bool:
        case = await self.service.repository.get_by_id(snapshot.case_id)
        metadata = case.channel_metadata or {} if case else {}
        if snapshot.kind == "admission":
            return bool(
                case
                and not metadata.get("conversation_admission_uncertain")
                and metadata.get("conversation_admission_revision") == snapshot.revision
            )
        return bool(
            case
            and case.status.value in {"pending", "in_review"}
            and metadata.get("conversation_revision") == snapshot.revision
            and not metadata.get("conversation_resolved")
            and not metadata.get("conversation_admission_pending")
            and not metadata.get("conversation_delivery_uncertain")
            and not metadata.get("conversation_staff_replied")
            and not metadata.get("conversation_staff_replied_after_draft")
        )
