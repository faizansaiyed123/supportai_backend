"""Support lifecycle: customer thread credentials and organization-bound refresh sessions.

Revision ID: 20261204
Revises: 0002
Create Date: 2026-12-04
"""
from collections.abc import Sequence
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261204"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("conversations", sa.Column("customer_access_token_hash", sa.String(length=64), nullable=True))
    op.create_unique_constraint("uq_conversations_customer_access_token_hash", "conversations", ["customer_access_token_hash"])
    # Legacy refresh sessions lacked tenant context; invalidate them rather than guess a tenant.
    op.add_column("refresh_tokens", sa.Column("org_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.execute("DELETE FROM refresh_tokens")
    op.alter_column("refresh_tokens", "org_id", nullable=False)
    op.create_foreign_key("fk_refresh_tokens_org_id_organizations", "refresh_tokens", "organizations", ["org_id"], ["id"], ondelete="CASCADE")
    op.create_index("ix_refresh_tokens_org_id", "refresh_tokens", ["org_id"], unique=False)
    op.create_index(
        "uq_ticket_org_conversation", "tickets", ["org_id", "conversation_id"], unique=True,
        postgresql_where=sa.text("conversation_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_ticket_org_conversation", table_name="tickets")
    op.drop_index("ix_refresh_tokens_org_id", table_name="refresh_tokens")
    op.drop_constraint("fk_refresh_tokens_org_id_organizations", "refresh_tokens", type_="foreignkey")
    op.drop_column("refresh_tokens", "org_id")
    op.drop_constraint("uq_conversations_customer_access_token_hash", "conversations", type_="unique")
    op.drop_column("conversations", "customer_access_token_hash")
