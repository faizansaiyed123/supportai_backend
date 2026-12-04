"""End-to-end public customer -> RAG -> ticket -> agent -> resolution lifecycle."""
import uuid

import pytest

from app.ai.reranking import NoOpRerankProvider


class _FakeEmbeddingProvider:
    async def embed(self, texts):
        return [[0.01] * 384 for _ in texts]


async def _register_owner(client, *, slug: str, email: str):
    response = await client.post(
        "/api/auth/register",
        json={
            "email": email,
            "password": "a-strong-enough-password",
            "full_name": "Owner",
            "organization_name": "Support Company",
            "organization_slug": slug,
        },
    )
    assert response.status_code == 201
    login = await client.post(
        "/api/auth/login",
        json={"email": email, "password": "a-strong-enough-password", "organization_slug": slug},
    )
    assert login.status_code == 200
    import jwt

    from app.core.config import get_settings

    payload = jwt.decode(
        login.json()["access_token"],
        get_settings().jwt_secret,
        algorithms=[get_settings().jwt_algorithm],
    )
    return login.json()["access_token"], uuid.UUID(payload["org_id"])


@pytest.mark.asyncio
async def test_public_customer_to_agent_resolution_is_one_consistent_thread(
    client, db_session, seeded_roles, monkeypatch
):
    import app.services.rag as rag_module
    import app.services.retrieval as retrieval_module

    monkeypatch.setattr(rag_module, "get_embedding_provider", lambda: _FakeEmbeddingProvider())
    monkeypatch.setattr(retrieval_module, "get_rerank_provider", lambda: NoOpRerankProvider())

    owner_token, org_id = await _register_owner(
        client, slug="customer-lifecycle", email="owner@customer-lifecycle.com"
    )
    owner_headers = {"Authorization": f"Bearer {owner_token}"}

    # No knowledge documents exist, so RAG must abstain and create exactly one handoff ticket.
    start = await client.post(
        "/api/public/orgs/customer-lifecycle/conversations",
        json={
            "name": "Riya Customer",
            "email": "riya@example.com",
            "message": "I was charged twice and need help.",
        },
    )
    assert start.status_code == 201, start.text
    body = start.json()
    conversation_id = body["conversation_id"]
    customer_token = body["customer_access_token"]
    assert body["status"] == "escalated"
    assert body["ticket_id"]
    assert body["messages"][0]["role"] == "customer"
    assert body["messages"][1]["role"] == "ai"

    captured_queries: list[str] = []

    async def capture_hybrid_query(db, *, actor, query, query_embedding):
        captured_queries.append(query)
        return []

    monkeypatch.setattr(rag_module, "hybrid_search", capture_hybrid_query)

    tickets = await client.get(f"/api/orgs/{org_id}/tickets", headers=owner_headers)
    assert tickets.status_code == 200
    assert len([ticket for ticket in tickets.json()["tickets"] if ticket["conversation_id"] == conversation_id]) == 1
    ticket_id = body["ticket_id"]

    # Invite and activate a real agent, then assign the linked ticket.
    invite = await client.post(
        f"/api/orgs/{org_id}/memberships/invite",
        json={"email": "agent@customer-lifecycle.com", "full_name": "Support Agent", "role": "agent"},
        headers=owner_headers,
    )
    assert invite.status_code == 201, invite.text
    accepted = await client.post(
        "/api/auth/invites/accept",
        json={"token": invite.json()["invite_token"], "password": "a-strong-enough-password"},
    )
    assert accepted.status_code == 200, accepted.text
    agent_token = accepted.json()["access_token"]
    agent_headers = {"Authorization": f"Bearer {agent_token}"}

    assigned = await client.post(
        f"/api/orgs/{org_id}/tickets/{ticket_id}/assign",
        params={"agent_id": invite.json()["user_id"]},
        headers=owner_headers,
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["assigned_agent_id"] == invite.json()["user_id"]
    assert assigned.json()["status"] == "in_progress"

    pending = await client.post(
        f"/api/orgs/{org_id}/tickets/{ticket_id}/status",
        json={"status": "pending"},
        headers=agent_headers,
    )
    assert pending.status_code == 200, pending.text
    assert pending.json()["status"] == "pending"

    reassigned = await client.post(
        f"/api/orgs/{org_id}/tickets/{ticket_id}/assign",
        params={"agent_id": invite.json()["user_id"]},
        headers=owner_headers,
    )
    assert reassigned.status_code == 200, reassigned.text
    assert reassigned.json()["status"] == "in_progress"

    conversation_detail = await client.get(
        f"/api/orgs/{org_id}/conversations/{conversation_id}",
        headers=agent_headers,
    )
    assert conversation_detail.status_code == 200
    assert conversation_detail.json()["status"] == "in_progress"

    my_work = await client.get(
        f"/api/orgs/{org_id}/tickets", params={"mine": "true"}, headers=agent_headers
    )
    assert my_work.status_code == 200
    assert [ticket["id"] for ticket in my_work.json()["tickets"]] == [ticket_id]

    agent_conversations = await client.get(
        f"/api/orgs/{org_id}/conversations", headers=agent_headers
    )
    assert agent_conversations.status_code == 200
    assert [conversation["id"] for conversation in agent_conversations.json()["conversations"]] == [
        conversation_id
    ]

    # An agent can add an internal note and a separate customer-visible reply.
    note = await client.post(
        f"/api/orgs/{org_id}/tickets/{ticket_id}/notes",
        json={"content": "Internal: duplicate charge verified; refund requested."},
        headers=agent_headers,
    )
    assert note.status_code == 201, note.text
    reply = await client.post(
        f"/api/orgs/{org_id}/conversations/{conversation_id}/replies",
        json={"message": "I found the duplicate charge and requested a refund."},
        headers=agent_headers,
    )
    assert reply.status_code == 201, reply.text
    assert reply.json()["role"] == "agent"

    # Private AI-assist retrieval includes prior customer and human-agent context, but
    # excludes prior AI answers. This keeps follow-ups grounded in the support transcript.
    staff_ai = await client.post(
        f"/api/orgs/{org_id}/conversations/{conversation_id}/messages",
        json={"question": "What should I check before I reply?"},
        headers=agent_headers,
    )
    assert staff_ai.status_code == 200, staff_ai.text
    assert any(
        "I was charged twice" in query
        and "I found the duplicate charge" in query
        and "What should I check before I reply" in query
        for query in captured_queries
    )

    customer_headers = {"X-Support-Conversation-Token": customer_token}
    thread = await client.get(
        f"/api/public/conversations/{conversation_id}", headers=customer_headers
    )
    assert thread.status_code == 200, thread.text
    assert any(message["role"] == "agent" for message in thread.json()["messages"])
    assert "Internal: duplicate charge verified" not in thread.text

    # Ticket state is canonical and synchronizes the customer's conversation.
    resolved = await client.post(
        f"/api/orgs/{org_id}/tickets/{ticket_id}/status",
        json={"status": "resolved"},
        headers=agent_headers,
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["status"] == "resolved"

    closed_thread = await client.get(
        f"/api/public/conversations/{conversation_id}", headers=customer_headers
    )
    assert closed_thread.status_code == 200
    assert closed_thread.json()["status"] == "resolved"

    rejected_reply = await client.post(
        f"/api/public/conversations/{conversation_id}/messages",
        json={"message": "One more question"},
        headers=customer_headers,
    )
    assert rejected_reply.status_code == 409

    rejected_reassignment = await client.post(
        f"/api/orgs/{org_id}/tickets/{ticket_id}/assign",
        params={"agent_id": invite.json()["user_id"]},
        headers=owner_headers,
    )
    assert rejected_reassignment.status_code == 409


@pytest.mark.asyncio
async def test_public_thread_requires_its_secret_token(client, db_session, seeded_roles, monkeypatch):
    import app.services.rag as rag_module
    import app.services.retrieval as retrieval_module

    monkeypatch.setattr(rag_module, "get_embedding_provider", lambda: _FakeEmbeddingProvider())
    monkeypatch.setattr(retrieval_module, "get_rerank_provider", lambda: NoOpRerankProvider())
    await _register_owner(client, slug="private-thread", email="owner@private-thread.com")
    start = await client.post(
        "/api/public/orgs/private-thread/conversations",
        json={"name": "Customer", "email": "customer@example.com", "message": "Need support."},
    )
    conversation_id = start.json()["conversation_id"]

    without_token = await client.get(f"/api/public/conversations/{conversation_id}")
    with_wrong_token = await client.get(
        f"/api/public/conversations/{conversation_id}",
        headers={"X-Support-Conversation-Token": "not-the-token"},
    )
    assert without_token.status_code == 401
    assert with_wrong_token.status_code == 404


@pytest.mark.asyncio
async def test_existing_user_invite_does_not_replace_their_password(
    client, db_session, seeded_roles
):
    existing_password = "existing-user-password"
    await client.post(
        "/api/auth/register",
        json={
            "email": "shared@multi-org.com",
            "password": existing_password,
            "full_name": "Existing User",
            "organization_name": "First Org",
            "organization_slug": "first-org",
        },
    )
    first_owner, _ = await _register_owner(
        client, slug="second-org", email="owner@second-org.com"
    )
    import jwt

    from app.core.config import get_settings

    # The first user is already active and is invited to a second organization.
    first_login = await client.post(
        "/api/auth/login",
        json={
            "email": "shared@multi-org.com",
            "password": existing_password,
            "organization_slug": "first-org",
        },
    )
    assert first_login.status_code == 200
    second_org_id = jwt.decode(
        first_owner, get_settings().jwt_secret, algorithms=[get_settings().jwt_algorithm]
    )["org_id"]
    invite = await client.post(
        f"/api/orgs/{second_org_id}/memberships/invite",
        json={"email": "shared@multi-org.com", "full_name": "Existing User", "role": "agent"},
        headers={"Authorization": f"Bearer {first_owner}"},
    )
    assert invite.status_code == 201
    accepted = await client.post(
        "/api/auth/invites/accept",
        json={"token": invite.json()["invite_token"], "password": "ignored-new-password"},
    )
    assert accepted.status_code == 200

    old_password_login = await client.post(
        "/api/auth/login",
        json={
            "email": "shared@multi-org.com",
            "password": existing_password,
            "organization_slug": "second-org",
        },
    )
    new_password_login = await client.post(
        "/api/auth/login",
        json={
            "email": "shared@multi-org.com",
            "password": "ignored-new-password",
            "organization_slug": "second-org",
        },
    )
    assert old_password_login.status_code == 200
    assert new_password_login.status_code == 401


@pytest.mark.asyncio
async def test_public_support_persists_handoff_when_rag_raises_unexpected_error(
    client, db_session, seeded_roles, monkeypatch
):
    import app.services.rag as rag_module

    class _BrokenEmbeddingProvider:
        async def embed(self, texts):
            raise RuntimeError("embedding service is temporarily unavailable")

    monkeypatch.setattr(rag_module, "get_embedding_provider", lambda: _BrokenEmbeddingProvider())
    await _register_owner(
        client, slug="rag-runtime-failure", email="owner@rag-runtime-failure.com"
    )

    response = await client.post(
        "/api/public/orgs/rag-runtime-failure/conversations",
        json={
            "name": "Grace Customer",
            "email": "grace@example.com",
            "message": "I cannot access my account.",
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["ticket_id"]
    assert body["status"] == "escalated"
    assert body["messages"][0]["role"] == "customer"
    assert body["messages"][1]["role"] == "ai"
    assert "temporarily unavailable" in body["messages"][1]["content"].lower()

    thread = await client.get(
        f"/api/public/conversations/{body['conversation_id']}",
        headers={"X-Support-Conversation-Token": body["customer_access_token"]},
    )
    assert thread.status_code == 200
    assert thread.json()["ticket_id"] == body["ticket_id"]
