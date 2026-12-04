"""Public customer support service with per-thread bearer-token authorization."""
import hashlib
import hmac
import secrets
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Actor
from app.core.logging import get_logger
from app.models.conversation import Conversation, Message, MessageCitation
from app.models.knowledge import Chunk
from app.models.organization import Organization
from app.models.ticket import Customer, Ticket
from app.services import conversation as conversation_service
from app.services import rag as rag_service

logger = get_logger(__name__)


class PublicOrganizationNotFoundError(Exception):
    pass


class InvalidCustomerTokenError(Exception):
    pass


class PublicConversationClosedError(Exception):
    pass


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def _get_authorized_conversation(
    db: AsyncSession,
    *,
    conversation_id: uuid.UUID,
    access_token: str,
) -> Conversation:
    result = await db.execute(
        select(Conversation).where(Conversation.id == conversation_id)
    )
    conversation = result.scalar_one_or_none()
    if (
        conversation is None
        or conversation.customer_access_token_hash is None
        or not hmac.compare_digest(
            conversation.customer_access_token_hash,
            _token_hash(access_token),
        )
    ):
        raise InvalidCustomerTokenError()
    return conversation


async def _thread_snapshot(
    db: AsyncSession,
    *,
    conversation: Conversation,
) -> dict:
    messages_result = await db.execute(
        select(Message)
        .where(
            Message.org_id == conversation.org_id,
            Message.conversation_id == conversation.id,
            Message.role.in_(["customer", "ai", "agent"]),
        )
        .order_by(Message.created_at.asc())
    )
    messages = list(messages_result.scalars().all())
    citations_by_message: dict[uuid.UUID, list[dict]] = {}
    if messages:
        message_ids = [message.id for message in messages]
        citations_result = await db.execute(
            select(MessageCitation, Chunk)
            .join(Chunk, Chunk.id == MessageCitation.chunk_id)
            .join(Message, Message.id == MessageCitation.message_id)
            .where(
                Message.org_id == conversation.org_id,
                Message.conversation_id == conversation.id,
                MessageCitation.message_id.in_(message_ids),
            )
            .order_by(MessageCitation.rank.asc())
        )
        for citation, chunk in citations_result.all():
            citations_by_message.setdefault(citation.message_id, []).append(
                {
                    "chunk_id": chunk.id,
                    "document_id": chunk.document_id,
                    "heading_path": chunk.heading_path,
                    "excerpt": chunk.content[:300],
                }
            )

    ticket_result = await db.execute(
        select(Ticket.id)
        .where(
            Ticket.org_id == conversation.org_id,
            Ticket.conversation_id == conversation.id,
        )
        .order_by(Ticket.created_at.asc())
        .limit(1)
    )
    return {
        "conversation_id": conversation.id,
        "status": conversation.status,
        "ticket_id": ticket_result.scalar_one_or_none(),
        "messages": [
            {
                "id": message.id,
                "role": message.role,
                "content": message.content,
                "created_at": message.created_at,
                "citations": citations_by_message.get(message.id, []),
            }
            for message in messages
        ],
    }


async def _answer_customer_message(
    db: AsyncSession,
    *,
    org_id: uuid.UUID,
    conversation_id: uuid.UUID,
    question: str,
) -> bool:
    """Run RAG or persist a safe abstention and request human help on unexpected failure."""
    public_actor = Actor(
        user_id=uuid.UUID(int=0),
        org_id=org_id,
        role="customer",
    )
    try:
        result = await rag_service.answer_question(
            db,
            actor=public_actor,
            conversation_id=conversation_id,
            question=question,
        )
        return result.low_confidence
    except Exception as exc:
        logger.error(
            "public_support_rag_runtime_failure",
            conversation_id=str(conversation_id),
            error_type=type(exc).__name__,
            error=str(exc),
        )
        await db.rollback()
        conversation_result = await db.execute(
            select(Conversation).where(
                Conversation.id == conversation_id,
                Conversation.org_id == org_id,
            )
        )
        if conversation_result.scalar_one_or_none() is None:
            raise PublicOrganizationNotFoundError(
                "Conversation disappeared during answer generation."
            ) from None
        db.add(
            Message(
                org_id=org_id,
                conversation_id=conversation_id,
                role="customer",
                content=question,
            )
        )
        db.add(
            Message(
                org_id=org_id,
                conversation_id=conversation_id,
                role="ai",
                content=(
                    "We're unable to verify an answer right now because the support assistant "
                    "is temporarily unavailable. I've sent your request to the support team."
                ),
            )
        )
        await db.commit()
        return True


async def start_public_conversation(
    db: AsyncSession,
    *,
    organization_slug: str,
    name: str,
    email: str,
    message: str,
) -> dict:
    normalized_email = email.strip().lower()
    if (
        "@" not in normalized_email
        or normalized_email.startswith("@")
        or normalized_email.endswith("@")
    ):
        raise ValueError("Enter a valid email address.")

    org_result = await db.execute(
        select(Organization)
        .where(Organization.slug == organization_slug)
        .with_for_update()
    )
    organization = org_result.scalar_one_or_none()
    if organization is None:
        raise PublicOrganizationNotFoundError()

    customer_result = await db.execute(
        select(Customer)
        .where(
            Customer.org_id == organization.id,
            func.lower(Customer.email) == normalized_email,
        )
        .order_by(Customer.created_at.asc())
        .limit(1)
    )
    customer = customer_result.scalar_one_or_none()
    if customer is None:
        customer = Customer(
            org_id=organization.id,
            email=normalized_email,
            name=name.strip(),
        )
        db.add(customer)
        await db.flush()
    elif not customer.name and name.strip():
        customer.name = name.strip()

    raw_token = secrets.token_urlsafe(32)
    conversation = Conversation(
        org_id=organization.id,
        customer_id=customer.id,
        status="open",
        customer_access_token_hash=_token_hash(raw_token),
    )
    db.add(conversation)
    await db.commit()
    await db.refresh(conversation)

    needs_human = await _answer_customer_message(
        db,
        org_id=organization.id,
        conversation_id=conversation.id,
        question=message.strip(),
    )
    if needs_human:
        await conversation_service.escalate_conversation(
            db,
            actor=None,
            conversation_id=conversation.id,
            priority="high",
        )
    await db.refresh(conversation)
    snapshot = await _thread_snapshot(db, conversation=conversation)
    return {**snapshot, "customer_access_token": raw_token}


async def get_public_conversation(
    db: AsyncSession,
    *,
    conversation_id: uuid.UUID,
    access_token: str,
) -> dict:
    conversation = await _get_authorized_conversation(
        db,
        conversation_id=conversation_id,
        access_token=access_token,
    )
    return await _thread_snapshot(db, conversation=conversation)


async def send_public_message(
    db: AsyncSession,
    *,
    conversation_id: uuid.UUID,
    access_token: str,
    message: str,
) -> dict:
    conversation = await _get_authorized_conversation(
        db,
        conversation_id=conversation_id,
        access_token=access_token,
    )
    # Serialize every customer reply with escalation, assignment and resolution. Otherwise
    # a request that read "open" before a concurrent handoff could still generate an AI
    # answer after the conversation had already been assigned to a human.
    locked_result = await db.execute(
        select(Conversation)
        .where(
            Conversation.id == conversation.id,
            Conversation.org_id == conversation.org_id,
        )
        .with_for_update()
    )
    conversation = locked_result.scalar_one_or_none()
    if conversation is None:
        raise InvalidCustomerTokenError()
    if conversation.status in {"resolved", "closed"}:
        raise PublicConversationClosedError()

    content = message.strip()
    if not content:
        raise ValueError("Message cannot be empty.")

    if conversation.status in {"escalated", "in_progress", "pending"}:
        db.add(
            Message(
                org_id=conversation.org_id,
                conversation_id=conversation.id,
                role="customer",
                content=content,
            )
        )
        ticket_result = await db.execute(
            select(Ticket)
            .where(
                Ticket.org_id == conversation.org_id,
                Ticket.conversation_id == conversation.id,
            )
            .order_by(Ticket.created_at.asc())
            .limit(1)
            .with_for_update()
        )
        ticket = ticket_result.scalar_one_or_none()
        if ticket is None:
            await conversation_service.escalate_conversation(
                db,
                actor=None,
                conversation_id=conversation.id,
                priority="normal",
            )
            await db.commit()
        else:
            if ticket.status not in {"resolved", "closed"}:
                ticket.status = (
                    "in_progress" if ticket.assigned_agent_id else "open"
                )
                conversation.status = (
                    "in_progress" if ticket.assigned_agent_id else "escalated"
                )
            await db.commit()
    else:
        needs_human = await _answer_customer_message(
            db,
            org_id=conversation.org_id,
            conversation_id=conversation.id,
            question=content,
        )
        if needs_human:
            await conversation_service.escalate_conversation(
                db,
                actor=None,
                conversation_id=conversation.id,
                priority="high",
            )

    await db.refresh(conversation)
    return await _thread_snapshot(db, conversation=conversation)
