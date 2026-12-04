"""Staff conversation endpoints for private AI assistance and human handoff."""
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Actor, require_permission
from app.core.rate_limit import rate_limit_ask_question
from app.db.base import get_db
from app.schemas.conversation import (
    AgentReplyRequest,
    AnswerResponse,
    AskQuestionRequest,
    CitationPublic,
    ConversationCreateRequest,
    ConversationListResponse,
    ConversationPublic,
    MessageListResponse,
    MessagePublic,
)
from app.services import conversation as conversation_service
from app.services import rag as rag_service

router = APIRouter()


@router.post(
    "/orgs/{org_id}/conversations",
    response_model=ConversationPublic,
    status_code=status.HTTP_201_CREATED,
)
async def create_conversation(
    org_id: uuid.UUID,
    payload: ConversationCreateRequest,
    actor: Actor = Depends(require_permission("conversations:respond")),
    db: AsyncSession = Depends(get_db),
):
    if org_id != actor.org_id:
        raise HTTPException(status_code=403, detail="Organization mismatch")
    try:
        return await conversation_service.create_conversation(
            db,
            actor=actor,
            customer_id=payload.customer_id,
        )
    except conversation_service.ConversationNotFoundError:
        raise HTTPException(status_code=404, detail="Customer not found") from None


@router.get(
    "/orgs/{org_id}/conversations",
    response_model=ConversationListResponse,
)
async def list_conversations(
    org_id: uuid.UUID,
    status_filter: str | None = Query(default=None, alias="status"),
    actor: Actor = Depends(require_permission("conversations:read")),
    db: AsyncSession = Depends(get_db),
):
    if org_id != actor.org_id:
        raise HTTPException(status_code=403, detail="Organization mismatch")
    conversations = await conversation_service.list_conversations(
        db,
        actor=actor,
        status_filter=status_filter,
    )
    return ConversationListResponse(conversations=conversations)


@router.get(
    "/orgs/{org_id}/conversations/{conversation_id}",
    response_model=ConversationPublic,
)
async def get_conversation(
    org_id: uuid.UUID,
    conversation_id: uuid.UUID,
    actor: Actor = Depends(require_permission("conversations:read")),
    db: AsyncSession = Depends(get_db),
):
    if org_id != actor.org_id:
        raise HTTPException(status_code=403, detail="Organization mismatch")
    try:
        return await conversation_service.get_conversation(
            db,
            actor=actor,
            conversation_id=conversation_id,
        )
    except conversation_service.ConversationNotFoundError:
        raise HTTPException(status_code=404, detail="Conversation not found") from None


@router.post(
    "/orgs/{org_id}/conversations/{conversation_id}/messages",
    response_model=AnswerResponse,
)
async def ask_question(
    org_id: uuid.UUID,
    conversation_id: uuid.UUID,
    payload: AskQuestionRequest,
    actor: Actor = Depends(require_permission("conversations:respond")),
    db: AsyncSession = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_ask_question),
):
    if org_id != actor.org_id:
        raise HTTPException(status_code=403, detail="Organization mismatch")
    try:
        result = await rag_service.answer_question(
            db,
            actor=actor,
            conversation_id=conversation_id,
            question=payload.question,
        )
        escalated = False
        ticket_id = None
        if result.low_confidence and actor.role == "customer":
            await conversation_service.escalate_conversation(
                db,
                actor=actor,
                conversation_id=conversation_id,
                priority="high",
            )
            escalated = True
            ticket_id = await conversation_service.get_linked_ticket_id(
                db,
                org_id=org_id,
                conversation_id=conversation_id,
            )
        return AnswerResponse(
            message=result.answer_text,
            low_confidence=result.low_confidence,
            escalated=escalated,
            ticket_id=ticket_id,
            citations=[
                CitationPublic(
                    chunk_id=citation.chunk_id,
                    document_id=citation.document_id,
                    heading_path=citation.heading_path,
                    excerpt=citation.content[:300],
                )
                for citation in result.citations
            ],
        )
    except ValueError as exc:
        if "closed" in str(exc):
            raise HTTPException(
                status_code=409,
                detail="Conversation is closed",
            ) from None
        raise HTTPException(status_code=404, detail="Conversation not found") from None
    except conversation_service.ConversationNotFoundError:
        raise HTTPException(status_code=404, detail="Conversation not found") from None
    except conversation_service.ConversationMissingCustomerError:
        raise HTTPException(
            status_code=422,
            detail="A customer must be linked before escalation",
        ) from None


@router.post(
    "/orgs/{org_id}/conversations/{conversation_id}/escalate",
    response_model=ConversationPublic,
)
async def escalate(
    org_id: uuid.UUID,
    conversation_id: uuid.UUID,
    actor: Actor = Depends(require_permission("conversations:respond")),
    db: AsyncSession = Depends(get_db),
):
    if org_id != actor.org_id:
        raise HTTPException(status_code=403, detail="Organization mismatch")
    try:
        return await conversation_service.escalate_conversation(
            db,
            actor=actor,
            conversation_id=conversation_id,
        )
    except conversation_service.ConversationNotFoundError:
        raise HTTPException(status_code=404, detail="Conversation not found") from None
    except conversation_service.ConversationMissingCustomerError:
        raise HTTPException(
            status_code=422,
            detail="A customer must be linked before escalation",
        ) from None
    except conversation_service.ConversationClosedError:
        raise HTTPException(
            status_code=409,
            detail="Conversation is already resolved or closed",
        ) from None


@router.post(
    "/orgs/{org_id}/conversations/{conversation_id}/replies",
    response_model=MessagePublic,
    status_code=status.HTTP_201_CREATED,
)
async def reply_to_customer(
    org_id: uuid.UUID,
    conversation_id: uuid.UUID,
    payload: AgentReplyRequest,
    actor: Actor = Depends(require_permission("conversations:respond")),
    db: AsyncSession = Depends(get_db),
):
    if org_id != actor.org_id:
        raise HTTPException(status_code=403, detail="Organization mismatch")
    try:
        message = await conversation_service.add_agent_reply(
            db,
            actor=actor,
            conversation_id=conversation_id,
            content=payload.message,
        )
        return MessagePublic(
            id=message.id,
            role=message.role,
            content=message.content,
            created_at=message.created_at,
            citations=[],
        )
    except conversation_service.ConversationNotFoundError:
        raise HTTPException(status_code=404, detail="Conversation not found") from None
    except conversation_service.ConversationNotAssignedError:
        raise HTTPException(
            status_code=403,
            detail="This conversation is not assigned to you",
        ) from None
    except conversation_service.ConversationMissingCustomerError:
        raise HTTPException(
            status_code=422,
            detail="A customer must be linked before replying",
        ) from None
    except conversation_service.ConversationClosedError:
        raise HTTPException(
            status_code=409,
            detail="Conversation is resolved or closed",
        ) from None


@router.get(
    "/orgs/{org_id}/conversations/{conversation_id}/messages",
    response_model=MessageListResponse,
)
async def list_messages(
    org_id: uuid.UUID,
    conversation_id: uuid.UUID,
    actor: Actor = Depends(require_permission("conversations:read")),
    db: AsyncSession = Depends(get_db),
):
    if org_id != actor.org_id:
        raise HTTPException(status_code=403, detail="Organization mismatch")
    try:
        messages = await conversation_service.list_messages(
            db,
            actor=actor,
            conversation_id=conversation_id,
        )
    except conversation_service.ConversationNotFoundError:
        raise HTTPException(status_code=404, detail="Conversation not found") from None
    return MessageListResponse(
        messages=[MessagePublic(**message) for message in messages]
    )
