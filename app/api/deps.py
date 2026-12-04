"""
Shared API dependencies. Access tokens identify a user and organization, but active membership
and the current role are always reloaded from the database so revoked or downgraded members
lose access immediately.
"""
import uuid
from dataclasses import dataclass

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import InvalidTokenError, decode_access_token
from app.db.base import get_db
from app.models.organization import Membership, Role
from app.models.user import User

_bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Actor:
    user_id: uuid.UUID
    org_id: uuid.UUID
    role: str


async def get_current_actor(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> Actor:
    if credentials is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    try:
        payload = decode_access_token(credentials.credentials)
        user_id = uuid.UUID(payload["sub"])
        org_id = uuid.UUID(payload["org_id"])
    except (InvalidTokenError, KeyError, ValueError, TypeError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token") from None

    result = await db.execute(
        select(Role.name)
        .join(Membership, Membership.role_id == Role.id)
        .join(User, User.id == Membership.user_id)
        .where(
            Membership.user_id == user_id,
            Membership.org_id == org_id,
            Membership.status == "active",
            User.is_active.is_(True),
        )
    )
    role_name = result.scalar_one_or_none()
    if role_name is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Active organization membership required")

    return Actor(user_id=user_id, org_id=org_id, role=role_name)


def require_role(*allowed_roles: str):
    async def _check(actor: Actor = Depends(get_current_actor)) -> Actor:
        if actor.role not in allowed_roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permissions")
        return actor
    return _check


def require_permission(permission: str):
    async def _check(
        actor: Actor = Depends(get_current_actor), db: AsyncSession = Depends(get_db)
    ) -> Actor:
        from app.services.authz import actor_has_permission

        if not await actor_has_permission(db, actor_role=actor.role, org_id=actor.org_id, permission=permission):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permissions")
        return actor
    return _check
