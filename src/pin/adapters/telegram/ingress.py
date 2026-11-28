"""Gateway-owned Telegram ingress state and authenticated identity resolution."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from logging import getLogger
from typing import Any, Protocol, cast, get_args
from uuid import UUID, uuid4

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Update
from pydantic import BaseModel, TypeAdapter
from sqlalchemy import BigInteger, CheckConstraint, String, UniqueConstraint, Uuid, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from pin.contexts.billing.api import RestoreReturningPaidAccess, SqlAlchemyAccessUsageStore
from pin.contexts.identity.api import current_processing_authorization
from pin.contexts.identity.infrastructure.store import SqlAlchemyIdentityStore
from pin.persistence.models import Base
from pin.platform.jobs import InboxResult, JobLane, receive_update

logger = getLogger("pin.telegram.ingress")
CALLBACK_ACK_TIMEOUT_SECONDS = 2
WIDGET_QUERY_ACK_TIMEOUT_SECONDS = 2


async def acknowledge_callback(bot: Bot, callback_query_id: str) -> bool:
    """Bound spinner acknowledgement; durable update delivery does not depend on it."""
    try:
        return await bot.answer_callback_query(
            callback_query_id=callback_query_id,
            request_timeout=CALLBACK_ACK_TIMEOUT_SECONDS,
        )
    except TelegramBadRequest:
        logger.info("telegram_callback_ack_terminal_rejection")
    except Exception as error:
        logger.warning("telegram_callback_ack_failed error=%s", type(error).__name__)
    return False


async def acknowledge_widget_query(bot: Bot, widget_query_id: str, *, data: str) -> bool:
    """Return a short widget response after its durable ingress decision."""
    from pin.adapters.telegram.widget_api import AnswerWidgetQuery

    try:
        return await bot(
            AnswerWidgetQuery(widget_query_id=widget_query_id, data=data),
            request_timeout=WIDGET_QUERY_ACK_TIMEOUT_SECONDS,
        )
    except TelegramBadRequest:
        logger.info("telegram_widget_query_ack_terminal_rejection")
    except Exception as error:
        logger.warning("telegram_widget_query_ack_failed error=%s", type(error).__name__)
    return False


class TelegramIngressBotRecord(Base):
    __tablename__ = "ingress_bots"
    __table_args__ = (
        CheckConstraint("bot_id > 0", name="ck_telegram_ingress_bot_id"),
        CheckConstraint("mode IN ('webhook', 'polling')", name="ck_telegram_ingress_mode"),
        CheckConstraint(
            "(mode = 'webhook' AND next_update_offset IS NULL) OR "
            "(mode = 'polling' AND next_update_offset IS NOT NULL AND next_update_offset >= 0)",
            name="ck_telegram_ingress_offset_mode",
        ),
        {"schema": "pin_telegram"},
    )

    bot_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    next_update_offset: Mapped[int | None] = mapped_column(BigInteger)


class TelegramOwnerRecord(Base):
    __tablename__ = "owners"
    __table_args__ = (
        CheckConstraint("bot_id > 0", name="ck_telegram_owner_bot_id"),
        CheckConstraint("telegram_user_id > 0", name="ck_telegram_owner_user_id"),
        UniqueConstraint("owner_id", name="uq_telegram_owner_id"),
        {"schema": "pin_telegram"},
    )

    bot_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)


class TelegramOwnerResolver(Protocol):
    """Resolve an authenticated Telegram actor to its opaque application owner."""

    async def resolve(
        self,
        session: AsyncSession,
        *,
        bot_id: int,
        telegram_user_id: int,
        expected_owner_id: UUID | None = None,
    ) -> UUID: ...


class OwnerMappingRetry(RuntimeError):
    """Concurrent first mapping chose another owner; retry after rolling back this UoW."""


class PostgresTelegramOwnerResolver:
    async def resolve(
        self,
        session: AsyncSession,
        *,
        bot_id: int,
        telegram_user_id: int,
        expected_owner_id: UUID | None = None,
    ) -> UUID:
        """Create a server-generated opaque owner ID once for this bot/user pair."""
        if bot_id < 1 or telegram_user_id < 1:
            raise ValueError("Telegram identity must use positive IDs")
        existing = await session.scalar(
            select(TelegramOwnerRecord.owner_id).where(
                TelegramOwnerRecord.bot_id == bot_id,
                TelegramOwnerRecord.telegram_user_id == telegram_user_id,
            )
        )
        if existing is not None:
            if expected_owner_id is not None and existing != expected_owner_id:
                raise RuntimeError("Telegram mapping changed from the claimed owner")
            await SqlAlchemyIdentityStore(session).lock_processing_consent(existing)
            billing = SqlAlchemyAccessUsageStore(session)
            retained = await billing.resolve_returning_owner(telegram_user_id)
            if retained is not None and retained != existing:
                raise RuntimeError(
                    "Telegram identity mapping conflicts with retained billing owner"
                )
            await billing.restore_returning_paid_access(
                RestoreReturningPaidAccess(existing, telegram_user_id, datetime.now(UTC))
            )
            return existing
        if expected_owner_id is not None:
            raise RuntimeError("Telegram mapping disappeared from the claimed owner")
        billing = SqlAlchemyAccessUsageStore(session)
        retained = await billing.resolve_returning_owner(telegram_user_id)
        owner_id = retained or uuid4()
        await SqlAlchemyIdentityStore(session).lock_processing_consent(owner_id)
        inserted = await session.execute(
            insert(TelegramOwnerRecord)
            .values(bot_id=bot_id, telegram_user_id=telegram_user_id, owner_id=owner_id)
            .on_conflict_do_nothing(
                index_elements=[TelegramOwnerRecord.bot_id, TelegramOwnerRecord.telegram_user_id]
            )
            .returning(TelegramOwnerRecord.owner_id)
        )
        resolved = inserted.scalar_one_or_none()
        if resolved is not None:
            await billing.restore_returning_paid_access(
                RestoreReturningPaidAccess(resolved, telegram_user_id, datetime.now(UTC))
            )
            return resolved
        saved = await session.scalar(
            select(TelegramOwnerRecord.owner_id).where(
                TelegramOwnerRecord.bot_id == bot_id,
                TelegramOwnerRecord.telegram_user_id == telegram_user_id,
            )
        )
        if saved is None:
            raise RuntimeError("Telegram identity mapping was not visible after insert conflict")
        if retained is not None and retained != saved:
            raise RuntimeError("Telegram identity mapping conflicts with retained billing owner")
        if saved != owner_id:
            raise OwnerMappingRetry("Telegram owner mapping was concurrently created")
        await billing.restore_returning_paid_access(
            RestoreReturningPaidAccess(saved, telegram_user_id, datetime.now(UTC))
        )
        return saved


async def select_ingress_mode(
    session: AsyncSession, *, bot_id: int, mode: str
) -> TelegramIngressBotRecord:
    if mode not in {"webhook", "polling"}:
        raise ValueError("Telegram ingress mode must be webhook or polling")
    statement = (
        insert(TelegramIngressBotRecord)
        .values(
            bot_id=bot_id,
            mode=mode,
            next_update_offset=0 if mode == "polling" else None,
        )
        .on_conflict_do_nothing(index_elements=[TelegramIngressBotRecord.bot_id])
    )
    await session.execute(statement)
    record = await session.scalar(
        select(TelegramIngressBotRecord)
        .where(TelegramIngressBotRecord.bot_id == bot_id)
        .with_for_update()
    )
    if record is None or record.mode != mode:
        raise IngressModeConflict("Telegram bot is already assigned to another ingress mode")
    return record


class IngressModeConflict(RuntimeError):
    """A bot already has a persistent webhook or polling owner."""


@dataclass(frozen=True, slots=True)
class IngressReceipt:
    accepted: bool
    update_id: int
    callback_query_id: str | None = None
    widget_query_id: str | None = None
    widget_query_ack_data: str | None = None


def validate_update(payload: object, bot: Bot) -> dict[str, Any]:
    if isinstance(payload, Update):
        result = cast(dict[str, Any], _trusted_model_dump(payload))
        extras = getattr(payload, "__pydantic_extra__", None)
        if isinstance(extras, Mapping) and "widget_query" in extras:
            result["widget_query"] = extras["widget_query"]
        return result
    if not isinstance(payload, Mapping):
        raise ValueError("Telegram update must be an object")
    try:
        update = Update.model_validate(payload, context={"bot": bot})
    except Exception as error:
        raise ValueError("Telegram update is malformed") from error
    result = cast(dict[str, Any], _trusted_model_dump(update))
    if "widget_query" in payload:
        result["widget_query"] = payload["widget_query"]
    return result


def _trusted_model_dump(value: object, annotation: Any | None = None) -> Any:
    """Serialize Telegram's declared fields only; aiogram retains unknown extras."""
    if isinstance(value, BaseModel):
        result: dict[str, Any] = {}
        for name, field in type(value).model_fields.items():
            if field.exclude:
                continue
            item = getattr(value, name)
            if item is None:
                continue
            key = field.serialization_alias or field.alias or name
            result[key] = _trusted_model_dump(item, field.annotation)
        return result
    if isinstance(value, (list, tuple)):
        arguments = get_args(annotation) if annotation is not None else ()
        item_annotation = arguments[0] if arguments else None
        return [_trusted_model_dump(item, item_annotation) for item in value]
    if isinstance(value, dict):
        arguments = get_args(annotation) if annotation is not None else ()
        value_annotation = arguments[1] if len(arguments) > 1 else None
        return {
            str(key): _trusted_model_dump(item, value_annotation) for key, item in value.items()
        }
    if isinstance(value, datetime):
        return int(value.timestamp())
    if value is None:
        return None
    return TypeAdapter(annotation or type(value)).dump_python(value, mode="json")


async def persist_update(
    session: AsyncSession,
    *,
    bot_id: int,
    payload: Mapping[str, Any],
    owner_resolver: TelegramOwnerResolver,
    received_at: datetime | None = None,
) -> IngressReceipt | None:
    receipt_instant = received_at or datetime.now(UTC)
    if receipt_instant.tzinfo is None or receipt_instant.utcoffset() is None:
        raise ValueError("received_at must be timezone-aware")
    update_id = _positive_or_zero_id(payload.get("update_id"))
    if update_id is None:
        raise ValueError("Telegram update has no valid update_id")
    actor = private_actor(payload)
    if actor is None:
        callback_id = _callback_query_id(payload)
        widget_id = _widget_query_id(payload)
        return (
            IngressReceipt(
                False,
                update_id,
                callback_id,
                widget_id,
                '{"status":"invalid"}' if widget_id else None,
            )
            if callback_id or widget_id
            else None
        )
    telegram_user_id, update_type, callback_query_id = actor
    widget_id = _widget_query_id(payload) if update_type == "widget_query" else None
    owner_id = await owner_resolver.resolve(
        session, bot_id=bot_id, telegram_user_id=telegram_user_id
    )
    processing_authorization = await current_processing_authorization(
        SqlAlchemyIdentityStore(session), owner_id=owner_id
    )
    speech = update_type == "speech_message"
    fast_path = update_type in {"pre_checkout_query", "successful_payment"}
    stored_payload = dict(payload)
    if update_type == "widget_query":
        query = payload.get("widget_query")
        if not isinstance(query, Mapping):
            raise ValueError("widget query is malformed")
        stored_payload["widget_query"] = _normalized_widget_query(query)
    result: InboxResult = await receive_update(
        session,
        bot_id=bot_id,
        update_id=update_id,
        owner_id=owner_id,
        processing_grant_id=(
            processing_authorization.grant_id if processing_authorization is not None else None
        ),
        processing_policy_version=(
            processing_authorization.policy_version
            if processing_authorization is not None
            else None
        ),
        update_type=update_type,
        payload=stored_payload,
        received_at=receipt_instant,
        lane=JobLane.SPEECH if speech else JobLane.APPLICATION,
        conversation_ordered=not fast_path,
        priority=100 if fast_path else 0,
    )
    return IngressReceipt(
        result.accepted,
        update_id,
        callback_query_id,
        widget_id,
        '{"status":"queued"}' if widget_id else None,
    )


async def persist_update_with_owner_retry(
    sessions: async_sessionmaker[AsyncSession],
    *,
    bot_id: int,
    payload: Mapping[str, Any],
    owner_resolver: TelegramOwnerResolver,
    received_at: datetime | None = None,
) -> IngressReceipt | None:
    """Retry a concurrent first mapping only after the losing UoW rolls back."""
    for attempt in range(2):
        try:
            async with sessions() as session, session.begin():
                return await persist_update(
                    session,
                    bot_id=bot_id,
                    payload=payload,
                    owner_resolver=owner_resolver,
                    received_at=received_at,
                )
        except OwnerMappingRetry:
            if attempt:
                raise
    raise AssertionError("unreachable owner mapping retry state")


def private_actor(update: Mapping[str, Any]) -> tuple[int, str, str | None] | None:
    """Return a private-chat actor and typed update, ignoring unsupported groups."""
    widget = update.get("widget_query")
    if isinstance(widget, Mapping):
        actor_id = _private_widget_actor(widget)
        if actor_id is not None:
            return actor_id, "widget_query", None

    query = update.get("pre_checkout_query")
    if isinstance(query, Mapping):
        sender = query.get("from")
        actor_id = _positive_id(sender.get("id")) if isinstance(sender, Mapping) else None
        if actor_id is None:
            raise ValueError("payment query has no valid sender")
        return actor_id, "pre_checkout_query", None

    callback = update.get("callback_query")
    if isinstance(callback, Mapping):
        sender = callback.get("from")
        actor_id = _positive_id(sender.get("id")) if isinstance(sender, Mapping) else None
        message = callback.get("message")
        if actor_id is None or not isinstance(message, Mapping):
            return None
        chat = message.get("chat")
        if not isinstance(chat, Mapping) or chat.get("type") != "private":
            return None
        if _positive_id(chat.get("id")) != actor_id:
            return None
        callback_id = _callback_query_id(update)
        if callback_id is None:
            raise ValueError("callback query has no valid identifier")
        return actor_id, "callback_query", callback_id

    message = update.get("message")
    if isinstance(message, Mapping):
        chat = message.get("chat")
        sender = message.get("from")
        if not isinstance(chat, Mapping) or chat.get("type") != "private":
            return None
        if not isinstance(sender, Mapping):
            return None
        actor_id = _positive_id(sender.get("id"))
        if actor_id is None or _positive_id(chat.get("id")) != actor_id:
            return None
        content = message.get("voice") or message.get("audio")
        kind = "speech_message" if isinstance(content, Mapping) else "message"
        if isinstance(message.get("successful_payment"), Mapping):
            kind = "successful_payment"
        elif isinstance(message.get("web_app_data"), Mapping):
            if sender.get("is_bot") is not False:
                return None
            kind = "web_app_data"
        return actor_id, kind, None
    return None


def _private_widget_actor(query: Mapping[str, Any]) -> int | None:
    """Accept only ordinary data requests attached to the sender's private message."""
    if set(query) - {"id", "from", "chat", "message_id", "chat_instance", "type", "data"}:
        return None
    query_id = query.get("id")
    sender = query.get("from")
    chat = query.get("chat")
    query_type = query.get("type")
    data = query.get("data")
    chat_instance = query.get("chat_instance")
    if (
        not isinstance(query_id, str)
        or not query_id
        or len(query_id) > 256
        or not isinstance(sender, Mapping)
        or sender.get("is_bot") is not False
        or not isinstance(chat, Mapping)
        or query_type != {"type": "data"}
        or chat.get("type") != "private"
        or not isinstance(chat_instance, str)
        or not chat_instance
        or not isinstance(data, str)
        or not _widget_data_is_valid(data)
    ):
        return None
    actor_id = _positive_id(sender.get("id"))
    if actor_id is None or _positive_id(chat.get("id")) != actor_id:
        return None
    if _positive_id(query.get("message_id")) is None:
        return None
    return actor_id


def _widget_data_is_valid(data: str) -> bool:
    try:
        return 1 <= len(data.encode("utf-8")) <= 64
    except UnicodeEncodeError:
        return False


def _widget_query_id(update: Mapping[str, Any]) -> str | None:
    query = update.get("widget_query")
    if not isinstance(query, Mapping):
        return None
    query_id = query.get("id")
    return query_id if isinstance(query_id, str) and 0 < len(query_id) <= 256 else None


def _normalized_widget_query(query: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only the sender, private message binding, query ID and opaque data."""
    sender = cast(Mapping[str, Any], query["from"])
    chat = cast(Mapping[str, Any], query["chat"])
    return {
        "id": query["id"],
        "from": {"id": sender["id"], "is_bot": False},
        "chat": {"id": chat["id"], "type": "private"},
        "message_id": query["message_id"],
        "chat_instance": query["chat_instance"],
        "type": query["type"],
        "data": query["data"],
    }


def _positive_id(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _callback_query_id(update: Mapping[str, Any]) -> str | None:
    callback = update.get("callback_query")
    if not isinstance(callback, Mapping):
        return None
    callback_id = callback.get("id")
    if not isinstance(callback_id, str) or not callback_id or len(callback_id) > 256:
        return None
    return callback_id


def _positive_or_zero_id(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value
