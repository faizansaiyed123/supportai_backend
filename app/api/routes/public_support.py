"""Public customer support routes and permission-checked staff portal link."""
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Actor, require_permission
from app.core.rate_limit import rate_limit_public_support
from app.db.base import get_db
from app.models.organization import Organization
from app.schemas.conversation import (
    PublicConversationSnapshot,
    PublicSupportMessageRequest,
    PublicSupportStartRequest,
    PublicSupportStartResponse,
)
from app.services import public_support as public_support_service

router = APIRouter()


@router.get("/orgs/{org_id}/support-link")
async def get_support_link(
    org_id: uuid.UUID,
    actor: Actor = Depends(require_permission("org:manage")),
    db: AsyncSession = Depends(get_db),
):
    if org_id != actor.org_id:
        raise HTTPException(status_code=403, detail="Organization mismatch")
    result = await db.execute(
        select(Organization.slug).where(Organization.id == actor.org_id)
    )
    slug = result.scalar_one_or_none()
    if slug is None:
        raise HTTPException(status_code=404, detail="Organization not found")
    return {"organization_slug": slug, "path": f"/support/{slug}"}


def _token_or_401(token: str | None) -> str:
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Customer conversation token required",
        )
    return token


@router.post(
    "/public/orgs/{organization_slug}/conversations",
    response_model=PublicSupportStartResponse,
    status_code=status.HTTP_201_CREATED,
)
async def start_conversation(
    organization_slug: str,
    payload: PublicSupportStartRequest,
    db: AsyncSession = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_public_support),
):
    try:
        return await public_support_service.start_public_conversation(
            db,
            organization_slug=organization_slug,
            name=payload.name,
            email=str(payload.email),
            message=payload.message,
        )
    except public_support_service.PublicOrganizationNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Support organization not found",
        ) from None
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc


@router.get(
    "/public/conversations/{conversation_id}",
    response_model=PublicConversationSnapshot,
)
async def get_public_conversation(
    conversation_id: uuid.UUID,
    customer_token: str | None = Header(
        default=None,
        alias="X-Support-Conversation-Token",
    ),
    db: AsyncSession = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_public_support),
):
    try:
        return await public_support_service.get_public_conversation(
            db,
            conversation_id=conversation_id,
            access_token=_token_or_401(customer_token),
        )
    except public_support_service.InvalidCustomerTokenError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found",
        ) from None


@router.post(
    "/public/conversations/{conversation_id}/messages",
    response_model=PublicConversationSnapshot,
)
async def send_public_message(
    conversation_id: uuid.UUID,
    payload: PublicSupportMessageRequest,
    customer_token: str | None = Header(
        default=None,
        alias="X-Support-Conversation-Token",
    ),
    db: AsyncSession = Depends(get_db),
    _rate_limit: None = Depends(rate_limit_public_support),
):
    try:
        return await public_support_service.send_public_message(
            db,
            conversation_id=conversation_id,
            access_token=_token_or_401(customer_token),
            message=payload.message,
        )
    except public_support_service.InvalidCustomerTokenError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found",
        ) from None
    except public_support_service.PublicConversationClosedError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This conversation is closed",
        ) from None
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
