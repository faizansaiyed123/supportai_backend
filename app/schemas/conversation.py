import uuid
from datetime import datetime

from pydantic import BaseModel, EmailStr, Field


class ConversationCreateRequest(BaseModel):
    customer_id: uuid.UUID | None = None


class ConversationPublic(BaseModel):
    id: uuid.UUID
    customer_id: uuid.UUID | None = None
    status: str
    assigned_agent_id: uuid.UUID | None
    created_at: datetime

    model_config = {"from_attributes": True}


class AskQuestionRequest(BaseModel):
    question: str = Field(min_length=1, max_length=5000)


class AgentReplyRequest(BaseModel):
    message: str = Field(min_length=1, max_length=5000)


class CitationPublic(BaseModel):
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    heading_path: str | None
    excerpt: str


class AnswerResponse(BaseModel):
    message: str
    citations: list[CitationPublic]
    low_confidence: bool
    escalated: bool = False
    ticket_id: uuid.UUID | None = None


class MessagePublic(BaseModel):
    id: uuid.UUID
    role: str
    content: str
    created_at: datetime
    citations: list[CitationPublic]


class MessageListResponse(BaseModel):
    messages: list[MessagePublic]


class ConversationListResponse(BaseModel):
    conversations: list[ConversationPublic]


class PublicSupportStartRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    email: EmailStr
    message: str = Field(min_length=1, max_length=5000)


class PublicSupportMessageRequest(BaseModel):
    message: str = Field(min_length=1, max_length=5000)


class PublicConversationSnapshot(BaseModel):
    conversation_id: uuid.UUID
    status: str
    ticket_id: uuid.UUID | None
    messages: list[MessagePublic]


class PublicSupportStartResponse(PublicConversationSnapshot):
    customer_access_token: str
