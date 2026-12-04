"""Idempotently seed the system permission matrix."""
import asyncio

from sqlalchemy import select

from app.db.base import AsyncSessionLocal
from app.models.organization import Role

SYSTEM_ROLES = {
    "owner": ["*"],
    "admin": [
        "org:manage", "members:manage", "members:read",
        "knowledge:manage", "knowledge:read",
        "conversations:manage", "conversations:read", "conversations:respond",
        "tickets:manage", "tickets:read",
        "customers:manage", "customers:read",
    ],
    "agent": [
        "members:read", "conversations:read", "conversations:respond",
        "tickets:read", "tickets:manage", "knowledge:read",
        "customers:read", "customers:manage",
    ],
    "viewer": [
        "members:read", "conversations:read", "tickets:read",
        "knowledge:read", "customers:read",
    ],
}


async def seed_roles() -> None:
    async with AsyncSessionLocal() as db:
        for name, permissions in SYSTEM_ROLES.items():
            result = await db.execute(select(Role).where(Role.org_id.is_(None), Role.name == name))
            role = result.scalar_one_or_none()
            if role is None:
                db.add(Role(org_id=None, name=name, permissions=permissions))
            else:
                role.permissions = permissions
        await db.commit()


if __name__ == "__main__":
    asyncio.run(seed_roles())
