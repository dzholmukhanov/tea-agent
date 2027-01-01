"""Telegram gateway: message handling, voice-note hook, and HITL inline callbacks."""

from __future__ import annotations

import asyncio
import importlib
import logging
from dataclasses import dataclass
from typing import Any, Protocol

from .auth import AuthorizationError, AuthRouter, Origin
from .hitl import (
    ApprovalAuthorizationError,
    ApprovalError,
    ApprovalExpiredError,
    ApprovalNotFoundError,
    ApprovalStateError,
    build_approval_keyboard,
    parse_approval_callback,
)
from .mcp_client import MCPError
from .orchestrator import AssistantOrchestrator

logger = logging.getLogger(__name__)

MAX_TELEGRAM_MESSAGE_LENGTH = 4000


def _chunk_telegram_text(text: str, max_length: int = MAX_TELEGRAM_MESSAGE_LENGTH) -> list[str]:
    """Split a reply into Telegram-safe chunks without breaking short messages."""
    if not text:
        return ["Done."]
    if len(text) <= max_length:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_length:
        split_at = remaining.rfind("\n", 0, max_length)
        if split_at <= 0:
            split_at = remaining.rfind(" ", 0, max_length)
        if split_at <= 0:
            split_at = max_length
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks or ["Done."]


@dataclass(frozen=True)
class VoiceAttachment:
    """Incoming Telegram voice note metadata and optional audio payload."""

    file_id: str
    duration_seconds: int = 0
    mime_type: str = "audio/ogg"
    audio_bytes: bytes | None = None


@dataclass(frozen=True)
class IncomingMessage:
    """Transport-agnostic incoming Telegram text or voice message."""

    telegram_user_id: int
    chat_id: int
    chat_type: str
    text: str | None = None
    voice: VoiceAttachment | None = None
    origin: Origin = "user_message"


@dataclass(frozen=True)
class IncomingCallback:
    """Transport-agnostic incoming Telegram inline keyboard callback."""

    telegram_user_id: int
    chat_id: int
    chat_type: str
    callback_data: str
    message_id: int | None = None


@dataclass(frozen=True)
class OutgoingReply:
    """Outgoing response rendered to Telegram (or inspected by tests)."""

    chat_id: int
    text: str
    inline_keyboard: list[list[dict[str, str]]] | None = None
    authorized: bool = True


class VoiceTranscriber(Protocol):
    """Pluggable hook for transcribing incoming Telegram voice notes."""

    def transcribe(self, voice: VoiceAttachment) -> str: ...


class TelegramGateway:
    """Authorizes Telegram events and routes them to the orchestrator."""

    def __init__(
        self,
        *,
        auth_router: AuthRouter,
        orchestrator: AssistantOrchestrator,
        voice_transcriber: VoiceTranscriber | None = None,
    ) -> None:
        self._auth_router = auth_router
        self._orchestrator = orchestrator
        self._voice_transcriber = voice_transcriber

    def handle_message(self, message: IncomingMessage) -> OutgoingReply:
        """Validate allowlist, transcribe voice notes if present, and run a turn."""
        try:
            context = self._auth_router.authorize_message(
                message.telegram_user_id,
                message.chat_id,
                message.chat_type,
                origin=message.origin,
            )
        except AuthorizationError:
            logger.warning(
                "Rejected unauthorized message from user=%s chat=%s type=%s",
                message.telegram_user_id,
                message.chat_id,
                message.chat_type,
            )
            return OutgoingReply(
                chat_id=message.chat_id,
                text="Unauthorized user or chat.",
                authorized=False,
            )

        prompt = (message.text or "").strip()
        if not prompt and message.voice is not None:
            if self._voice_transcriber is None:
                return OutgoingReply(
                    chat_id=message.chat_id,
                    text="Voice transcription is not configured.",
                )
            prompt = self._voice_transcriber.transcribe(message.voice).strip()

        if not prompt:
            return OutgoingReply(
                chat_id=message.chat_id,
                text="Please send a text message or voice note.",
            )

        state = self._orchestrator.handle_turn(context, prompt)
        if state.status == "awaiting_approval" and state.pending_approval is not None:
            keyboard = build_approval_keyboard(state.pending_approval.approval_id)
            return OutgoingReply(
                chat_id=message.chat_id,
                text=state.final_response or f"Approval required: {state.pending_approval.summary}",
                inline_keyboard=keyboard,
            )

        return OutgoingReply(
            chat_id=message.chat_id,
            text=state.final_response or "Done.",
        )

    def handle_callback(self, callback: IncomingCallback) -> OutgoingReply:
        """Process inline [Approve] / [Reject] callbacks from Telegram."""
        try:
            context = self._auth_router.authorize_message(
                callback.telegram_user_id,
                callback.chat_id,
                callback.chat_type,
            )
        except AuthorizationError:
            logger.warning(
                "Rejected unauthorized callback from user=%s chat=%s",
                callback.telegram_user_id,
                callback.chat_id,
            )
            return OutgoingReply(
                chat_id=callback.chat_id,
                text="Unauthorized user or chat.",
                authorized=False,
            )

        parsed = parse_approval_callback(callback.callback_data)
        if parsed is None:
            return OutgoingReply(
                chat_id=callback.chat_id,
                text="Unsupported action callback.",
            )

        action, approval_id = parsed

        try:
            resolution = self._orchestrator.resolve_approval(
                approval_id,
                action,
                actor_telegram_user_id=context.telegram_user_id,
                expected_chat_id=context.chat_id,
            )
        except ApprovalExpiredError:
            return OutgoingReply(
                chat_id=callback.chat_id,
                text="This approval request has expired.",
            )
        except ApprovalNotFoundError:
            return OutgoingReply(
                chat_id=callback.chat_id,
                text="Approval request not found.",
            )
        except ApprovalStateError as exc:
            return OutgoingReply(
                chat_id=callback.chat_id,
                text=str(exc),
            )
        except ApprovalAuthorizationError:
            return OutgoingReply(
                chat_id=callback.chat_id,
                text="You are not authorized to decide this approval request.",
                authorized=False,
            )
        except (ApprovalError, MCPError, PermissionError) as exc:
            return OutgoingReply(
                chat_id=callback.chat_id,
                text=f"Action failed: {exc}",
            )

        return OutgoingReply(
            chat_id=callback.chat_id,
            text=resolution.message,
        )


def build_telegram_application(bot_token: str, gateway: TelegramGateway) -> Any:
    """Wire ``TelegramGateway`` into a ``python-telegram-bot`` ``Application``."""
    if not bot_token.strip():
        raise ValueError("TELEGRAM_BOT_TOKEN must be non-empty")

    telegram = importlib.import_module("telegram")
    tg_ext = importlib.import_module("telegram.ext")

    def _to_markup(keyboard: list[list[dict[str, str]]] | None) -> Any:
        if not keyboard:
            return None
        rows = [
            [
                telegram.InlineKeyboardButton(text=btn["text"], callback_data=btn["callback_data"])
                for btn in row
            ]
            for row in keyboard
        ]
        return telegram.InlineKeyboardMarkup(rows)

    async def _on_message(update: Any, _context: Any) -> None:
        msg = update.effective_message
        user = update.effective_user
        chat = update.effective_chat
        if msg is None or user is None or chat is None:
            return

        voice_attachment: VoiceAttachment | None = None
        if getattr(msg, "voice", None) is not None:
            voice_file = await msg.voice.get_file()
            audio_bytes = bytes(await voice_file.download_as_bytearray())
            voice_attachment = VoiceAttachment(
                file_id=str(msg.voice.file_id),
                duration_seconds=int(getattr(msg.voice, "duration", 0) or 0),
                mime_type=str(getattr(msg.voice, "mime_type", "audio/ogg") or "audio/ogg"),
                audio_bytes=audio_bytes,
            )

        incoming = IncomingMessage(
            telegram_user_id=int(user.id),
            chat_id=int(chat.id),
            chat_type=str(chat.type),
            text=getattr(msg, "text", None),
            voice=voice_attachment,
        )
        try:
            reply = await asyncio.to_thread(gateway.handle_message, incoming)
        except Exception:
            logger.exception(
                "Unhandled error while processing Telegram message from user=%s chat=%s",
                user.id,
                chat.id,
            )
            await msg.reply_text(
                "Sorry, something went wrong while handling your request. "
                "Please check the assistant logs."
            )
            return

        if reply.authorized:
            chunks = _chunk_telegram_text(reply.text)
            markup = _to_markup(reply.inline_keyboard)
            for idx, chunk in enumerate(chunks):
                is_last = idx == len(chunks) - 1
                await msg.reply_text(chunk, reply_markup=markup if is_last else None)

    async def _on_callback(update: Any, _context: Any) -> None:
        query = update.callback_query
        user = update.effective_user
        chat = update.effective_chat
        if query is None or user is None or chat is None:
            return
        await query.answer()
        incoming = IncomingCallback(
            telegram_user_id=int(user.id),
            chat_id=int(chat.id),
            chat_type=str(chat.type),
            callback_data=str(query.data or ""),
            message_id=getattr(query.message, "message_id", None),
        )
        try:
            reply = await asyncio.to_thread(gateway.handle_callback, incoming)
        except Exception:
            logger.exception(
                "Unhandled error while processing Telegram callback from user=%s chat=%s",
                user.id,
                chat.id,
            )
            await query.edit_message_text(
                "Sorry, something went wrong while processing that action."
            )
            return

        if reply.authorized:
            await query.edit_message_text(reply.text)

    app = tg_ext.Application.builder().token(bot_token).build()
    app.add_handler(tg_ext.MessageHandler(tg_ext.filters.TEXT | tg_ext.filters.VOICE, _on_message))
    app.add_handler(tg_ext.CallbackQueryHandler(_on_callback))
    return app
