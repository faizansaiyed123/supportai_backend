"""Tenant-safe support ticket lifecycle and assignment services."""
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Actor
from app.models.conversation import Conversation
from app.models.organization import Membership, Role
from app.models.ticket import Customer, Ticket, TicketNote
from app.models.user import User
from app.services.audit import record_audit_event

_VALID_PRIORITIES = {"low", "normal", "high", "urgent"}
_VALID_STATUSES = {"open", "in_progress", "pending", "resolved", "closed"}
_TRANSITIONS = {
    "open": {"in_progress", "closed"},
    "in_progress": {"pending", "resolved", "open", "closed"},
    "pending": {"in_progress", "resolved", "closed"},
    "resolved": {"closed", "open"},
    "closed": set(),
}


class TicketNotFoundError(Exception):
    pass


class InvalidTicketStateError(Exception):
    pass


class InvalidAssigneeError(Exception):
    pass


async def _require_ticket_access(db: AsyncSession, *, actor: Actor, ticket: Ticket) -> None:
    if actor.role == "agent" and ticket.assigned_agent_id != actor.user_id:
        raise TicketNotFoundError()


async def _require_active_agent(db: AsyncSession, *, org_id: uuid.UUID, agent_id: uuid.UUID) -> None:
    result = await db.execute(
        select(Membership.id)
        .join(Role, Role.id == Membership.role_id)
        .join(User, User.id == Membership.user_id)
        .where(
            Membership.org_id == org_id, Membership.user_id == agent_id, Membership.status == "active",
            Role.name == "agent", User.is_active.is_(True),
        )
    )
    if result.scalar_one_or_none() is None:
        raise InvalidAssigneeError("The selected user is not an active agent in this organization.")



async def _lock_ticket_for_update(
    db: AsyncSession, *, actor: Actor, ticket_id: uuid.UUID
) -> tuple[Ticket, Conversation | None]:
    """Lock conversation first, then ticket, so all lifecycle mutations use one lock order."""
    ticket = await get_ticket(db, actor=actor, ticket_id=ticket_id)
    conversation = None
    if ticket.conversation_id is not None:
        result = await db.execute(
            select(Conversation).where(
                Conversation.id == ticket.conversation_id, Conversation.org_id == actor.org_id
            ).with_for_update()
        )
        conversation = result.scalar_one_or_none()
        if conversation is None:
            raise TicketNotFoundError()
    result = await db.execute(
        select(Ticket).where(
            Ticket.id == ticket_id, Ticket.org_id == actor.org_id
        ).with_for_update()
    )
    locked_ticket = result.scalar_one_or_none()
    if locked_ticket is None:
        raise TicketNotFoundError()
    await _require_ticket_access(db, actor=actor, ticket=locked_ticket)
    return locked_ticket, conversation


async def create_ticket(
    db: AsyncSession, *, actor: Actor, customer_id: uuid.UUID, title: str,
    conversation_id: uuid.UUID | None = None, priority: str = "normal",
) -> Ticket:
    if priority not in _VALID_PRIORITIES:
        raise InvalidTicketStateError(f"Invalid priority: {priority}")
    customer_result = await db.execute(
        select(Customer).where(Customer.id == customer_id, Customer.org_id == actor.org_id)
    )
    customer = customer_result.scalar_one_or_none()
    if customer is None:
        raise TicketNotFoundError()
    conversation = None
    if conversation_id is not None:
        conversation_result = await db.execute(
            select(Conversation).where(
                Conversation.id == conversation_id, Conversation.org_id == actor.org_id
            ).with_for_update()
        )
        conversation = conversation_result.scalar_one_or_none()
        if conversation is None or conversation.customer_id != customer_id:
            raise TicketNotFoundError()
        existing_result = await db.execute(
            select(Ticket).where(Ticket.org_id == actor.org_id, Ticket.conversation_id == conversation_id)
        )
        if existing_result.scalar_one_or_none() is not None:
            raise InvalidTicketStateError("A ticket is already linked to this conversation.")
    ticket = Ticket(
        org_id=actor.org_id, customer_id=customer_id, customer=customer,
        conversation_id=conversation_id, title=title.strip(),
        priority=priority, status="in_progress" if actor.role == "agent" else "open",
        assigned_agent_id=actor.user_id if actor.role == "agent" else None,
    )
    db.add(ticket)
    await db.flush()
    if conversation is not None:
        conversation.assigned_agent_id = ticket.assigned_agent_id
        conversation.status = "in_progress" if ticket.assigned_agent_id else "escalated"
    await record_audit_event(
        db, org_id=actor.org_id, actor_user_id=actor.user_id, action="ticket.created",
        target_type="ticket", target_id=ticket.id, metadata={"priority": priority},
    )
    await db.commit()
    await db.refresh(ticket)
    return ticket


async def get_ticket(db: AsyncSession, *, actor: Actor, ticket_id: uuid.UUID) -> Ticket:
    result = await db.execute(
        select(Ticket).where(Ticket.id == ticket_id, Ticket.org_id == actor.org_id)
    )
    ticket = result.scalar_one_or_none()
    if ticket is None:
        raise TicketNotFoundError()
    await _require_ticket_access(db, actor=actor, ticket=ticket)
    return ticket


async def list_tickets(
    db: AsyncSession, *, actor: Actor, status_filter: str | None = None, assigned_to_me: bool = False
) -> list[Ticket]:
    query = select(Ticket).where(Ticket.org_id == actor.org_id)
    if actor.role == "agent" or assigned_to_me:
        query = query.where(Ticket.assigned_agent_id == actor.user_id)
    if status_filter:
        if status_filter not in _VALID_STATUSES:
            raise InvalidTicketStateError(f"Invalid status: {status_filter}")
        query = query.where(Ticket.status == status_filter)
    result = await db.execute(query.order_by(Ticket.updated_at.desc(), Ticket.created_at.desc()))
    return list(result.scalars().all())


async def assign_ticket(
    db: AsyncSession, *, actor: Actor, ticket_id: uuid.UUID, agent_id: uuid.UUID
) -> Ticket:
    if actor.role not in {"owner", "admin"}:
        raise InvalidAssigneeError("Only an owner or admin can assign tickets.")
    ticket, conversation = await _lock_ticket_for_update(db, actor=actor, ticket_id=ticket_id)
    if ticket.status in {"resolved", "closed"}:
        raise InvalidTicketStateError(
            "Reopen a resolved or closed ticket before assigning it."
        )
    await _require_active_agent(db, org_id=actor.org_id, agent_id=agent_id)
    ticket.assigned_agent_id = agent_id
    if ticket.status in {"open", "pending"}:
        ticket.status = "in_progress"
    if conversation is not None:
        conversation.assigned_agent_id = agent_id
        conversation.status = "in_progress"
    await record_audit_event(
        db, org_id=actor.org_id, actor_user_id=actor.user_id, action="ticket.assigned",
        target_type="ticket", target_id=ticket.id, metadata={"assigned_agent_id": str(agent_id)},
    )
    await db.commit()
    await db.refresh(ticket)
    return ticket


async def update_ticket_status(
    db: AsyncSession, *, actor: Actor, ticket_id: uuid.UUID, new_status: str
) -> Ticket:
    if new_status not in _VALID_STATUSES:
        raise InvalidTicketStateError(f"Invalid status: {new_status}")
    ticket, conversation = await _lock_ticket_for_update(db, actor=actor, ticket_id=ticket_id)
    previous_status = ticket.status
    if new_status != previous_status and new_status not in _TRANSITIONS[previous_status]:
        raise InvalidTicketStateError(f"Cannot move a ticket from {previous_status} to {new_status}.")
    ticket.status = new_status
    if conversation is not None:
        conversation.status = {
            "open": "open", "in_progress": "in_progress", "pending": "pending",
            "resolved": "resolved", "closed": "closed",
        }[new_status]
    await record_audit_event(
        db, org_id=actor.org_id, actor_user_id=actor.user_id, action="ticket.status_changed",
        target_type="ticket", target_id=ticket.id, metadata={"from": previous_status, "to": new_status},
    )
    await db.commit()
    await db.refresh(ticket)
    return ticket


async def add_ticket_note(
    db: AsyncSession, *, actor: Actor, ticket_id: uuid.UUID, content: str
) -> TicketNote:
    ticket, _conversation = await _lock_ticket_for_update(db, actor=actor, ticket_id=ticket_id)
    if ticket.status == "closed":
        raise InvalidTicketStateError("Cannot add a note to a closed ticket.")
    note = TicketNote(
        org_id=actor.org_id, ticket_id=ticket.id, author_id=actor.user_id, content=content.strip()
    )
    db.add(note)
    await db.flush()
    await record_audit_event(
        db, org_id=actor.org_id, actor_user_id=actor.user_id, action="ticket.note_added",
        target_type="ticket", target_id=ticket.id, metadata={"note_id": str(note.id)},
    )
    await db.commit()
    await db.refresh(note)
    return note


async def list_ticket_notes(db: AsyncSession, *, actor: Actor, ticket_id: uuid.UUID) -> list[TicketNote]:
    await get_ticket(db, actor=actor, ticket_id=ticket_id)
    result = await db.execute(
        select(TicketNote).where(
            TicketNote.org_id == actor.org_id, TicketNote.ticket_id == ticket_id
        ).order_by(TicketNote.created_at.asc())
    )
    return list(result.scalars().all())
