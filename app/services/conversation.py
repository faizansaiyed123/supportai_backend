"""Conversation lifecycle services shared by staff and public customer channels."""
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Actor
from app.models.conversation import Conversation, Message, MessageCitation
from app.models.knowledge import Chunk
from app.models.ticket import Ticket
from app.services.audit import record_audit_event


class ConversationNotFoundError(Exception):
    pass


class ConversationNotAssignedError(Exception):
    pass


class ConversationClosedError(Exception):
    pass


class ConversationMissingCustomerError(Exception):
    pass


async def create_conversation(
    db: AsyncSession, *, actor: Actor, customer_id: uuid.UUID | None = None
) -> Conversation:
    if customer_id is not None:
        from app.models.ticket import Customer
        result = await db.execute(
            select(Customer).where(Customer.id == customer_id, Customer.org_id == actor.org_id)
        )
        if result.scalar_one_or_none() is None:
            raise ConversationNotFoundError()
    conversation = Conversation(
        org_id=actor.org_id,
        customer_id=customer_id,
        status="open",
        assigned_agent_id=actor.user_id if actor.role == "agent" else None,
    )
    db.add(conversation)
    await db.commit()
    await db.refresh(conversation)
    return conversation


async def get_conversation(db: AsyncSession, *, actor: Actor, conversation_id: uuid.UUID) -> Conversation:
    query = select(Conversation).where(
        Conversation.id == conversation_id, Conversation.org_id == actor.org_id
    )
    if actor.role == "agent":
        query = query.where(Conversation.assigned_agent_id == actor.user_id)
    result = await db.execute(query)
    conversation = result.scalar_one_or_none()
    if conversation is None:
        raise ConversationNotFoundError()
    return conversation


async def get_linked_ticket_id(db: AsyncSession, *, org_id: uuid.UUID, conversation_id: uuid.UUID):
    result = await db.execute(
        select(Ticket.id).where(Ticket.org_id == org_id, Ticket.conversation_id == conversation_id)
        .order_by(Ticket.created_at.desc()).limit(1)
    )
    return result.scalar_one_or_none()


async def escalate_conversation(
    db: AsyncSession, *, actor: Actor | None, conversation_id: uuid.UUID, priority: str = "normal"
) -> Conversation:
    query = select(Conversation).where(Conversation.id == conversation_id)
    if actor is not None:
        query = query.where(Conversation.org_id == actor.org_id)
        if actor.role == "agent":
            query = query.where(Conversation.assigned_agent_id == actor.user_id)
    result = await db.execute(query.with_for_update())
    conversation = result.scalar_one_or_none()
    if conversation is None:
        raise ConversationNotFoundError()
    if conversation.status in {"resolved", "closed"}:
        raise ConversationClosedError()
    if conversation.customer_id is None:
        raise ConversationMissingCustomerError()

    ticket_result = await db.execute(
        select(Ticket).where(Ticket.org_id == conversation.org_id, Ticket.conversation_id == conversation.id)
        .order_by(Ticket.created_at.asc()).limit(1).with_for_update()
    )
    ticket = ticket_result.scalar_one_or_none()
    if ticket is None:
        first_message_result = await db.execute(
            select(Message.content).where(
                Message.conversation_id == conversation.id, Message.role == "customer"
            ).order_by(Message.created_at.asc()).limit(1)
        )
        first_message = first_message_result.scalar_one_or_none() or "Customer support request"
        ticket_title = " ".join(first_message.split())[:120] or "Customer support request"
        ticket = Ticket(
            org_id=conversation.org_id,
            customer_id=conversation.customer_id,
            conversation_id=conversation.id,
            title=ticket_title,
            priority=priority,
            status="in_progress" if conversation.assigned_agent_id else "open",
            assigned_agent_id=conversation.assigned_agent_id,
        )
        db.add(ticket)
        await db.flush()
        action = "ticket.created_from_escalation"
    else:
        if conversation.assigned_agent_id:
            ticket.assigned_agent_id = conversation.assigned_agent_id
            if ticket.status == "open":
                ticket.status = "in_progress"
        action = "conversation.escalated"

    conversation.status = "in_progress" if conversation.assigned_agent_id else "escalated"
    await record_audit_event(
        db, org_id=conversation.org_id, actor_user_id=actor.user_id if actor else None,
        action=action, target_type="conversation", target_id=conversation.id,
        metadata={"ticket_id": str(ticket.id), "priority": priority},
    )
    await db.commit()
    await db.refresh(conversation)
    return conversation


async def add_agent_reply(
    db: AsyncSession, *, actor: Actor, conversation_id: uuid.UUID, content: str
) -> Message:
    conversation_query = select(Conversation).where(
        Conversation.id == conversation_id, Conversation.org_id == actor.org_id
    )
    if actor.role == "agent":
        conversation_query = conversation_query.where(Conversation.assigned_agent_id == actor.user_id)
    conversation_result = await db.execute(conversation_query.with_for_update())
    conversation = conversation_result.scalar_one_or_none()
    if conversation is None:
        raise ConversationNotFoundError()
    if conversation.status in {"resolved", "closed"}:
        raise ConversationClosedError()
    if conversation.customer_id is None:
        raise ConversationMissingCustomerError()
    if actor.role == "agent" and conversation.assigned_agent_id != actor.user_id:
        raise ConversationNotAssignedError()

    message = Message(
        org_id=actor.org_id, conversation_id=conversation.id, role="agent", content=content.strip()
    )
    db.add(message)
    conversation.status = "in_progress"
    ticket_result = await db.execute(
        select(Ticket).where(Ticket.org_id == actor.org_id, Ticket.conversation_id == conversation.id).with_for_update()
    )
    ticket = ticket_result.scalar_one_or_none()
    if ticket is not None:
        ticket.status = "in_progress"
        if ticket.assigned_agent_id is None and actor.role == "agent":
            ticket.assigned_agent_id = actor.user_id
            conversation.assigned_agent_id = actor.user_id
    await record_audit_event(
        db, org_id=actor.org_id, actor_user_id=actor.user_id, action="conversation.agent_replied",
        target_type="conversation", target_id=conversation.id,
    )
    await db.commit()
    await db.refresh(message)
    return message


async def list_conversations(
    db: AsyncSession, *, actor: Actor, status_filter: str | None = None
) -> list[Conversation]:
    query = select(Conversation).where(Conversation.org_id == actor.org_id)
    if actor.role == "agent":
        query = query.where(Conversation.assigned_agent_id == actor.user_id)
    if status_filter:
        query = query.where(Conversation.status == status_filter)
    result = await db.execute(query.order_by(Conversation.created_at.desc()))
    return list(result.scalars().all())


async def list_messages(db: AsyncSession, *, actor: Actor, conversation_id: uuid.UUID) -> list[dict]:
    await get_conversation(db, actor=actor, conversation_id=conversation_id)
    result = await db.execute(
        select(Message).where(Message.org_id == actor.org_id, Message.conversation_id == conversation_id)
        .order_by(Message.created_at.asc())
    )
    messages = list(result.scalars().all())
    if not messages:
        return []
    message_ids = [message.id for message in messages]
    citation_result = await db.execute(
        select(MessageCitation, Chunk)
        .join(Chunk, Chunk.id == MessageCitation.chunk_id)
        .where(MessageCitation.message_id.in_(message_ids))
        .order_by(MessageCitation.rank.asc())
    )
    citations_by_message: dict[uuid.UUID, list[dict]] = {}
    for citation, chunk in citation_result.all():
        citations_by_message.setdefault(citation.message_id, []).append(
            {
                "chunk_id": chunk.id, "document_id": chunk.document_id,
                "heading_path": chunk.heading_path, "excerpt": chunk.content[:300],
            }
        )
    return [
        {
            "id": message.id, "role": message.role, "content": message.content,
            "created_at": message.created_at, "citations": citations_by_message.get(message.id, []),
        }
        for message in messages
    ]
