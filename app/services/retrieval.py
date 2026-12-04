"""
Tenant-scoped hybrid retrieval with reciprocal-rank fusion and fail-closed reranking.
"""
import math
import uuid
from dataclasses import dataclass

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.factory import get_rerank_provider
from app.api.deps import Actor
from app.core.config import get_settings
from app.core.logging import get_logger
from app.models.knowledge import Chunk, Document

logger = get_logger(__name__)
_RRF_K = 60


@dataclass
class RetrievedChunk:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    content: str
    heading_path: str | None
    score: float


def _published_chunk_filter(actor: Actor):
    return (
        Chunk.org_id == actor.org_id,
        Document.org_id == actor.org_id,
        Document.status == "ready",
        Document.current_version_id == Chunk.document_version_id,
        Chunk.embedding.is_not(None),
    )


async def _vector_search(
    db: AsyncSession,
    *,
    actor: Actor,
    query_embedding: list[float],
    limit: int,
):
    distance_expr = Chunk.embedding.cosine_distance(query_embedding)
    result = await db.execute(
        select(Chunk, distance_expr.label("distance"))
        .join(Document, Document.id == Chunk.document_id)
        .where(*_published_chunk_filter(actor))
        .order_by(distance_expr)
        .limit(limit)
    )
    return result.all()


async def _fulltext_search(
    db: AsyncSession,
    *,
    actor: Actor,
    query: str,
    limit: int,
):
    vector = func.to_tsvector(text("'english'"), Chunk.content)
    parsed_query = func.plainto_tsquery(text("'english'"), query)
    rank_expr = func.ts_rank_cd(vector, parsed_query)
    result = await db.execute(
        select(Chunk, rank_expr.label("ts_rank_score"))
        .join(Document, Document.id == Chunk.document_id)
        .where(
            Chunk.org_id == actor.org_id,
            Document.org_id == actor.org_id,
            Document.status == "ready",
            Document.current_version_id == Chunk.document_version_id,
            vector.op("@@")(parsed_query),
        )
        .order_by(text("ts_rank_score DESC"))
        .limit(limit)
    )
    return result.all()


async def hybrid_search(
    db: AsyncSession,
    *,
    actor: Actor,
    query: str,
    query_embedding: list[float],
    top_n: int | None = None,
) -> list[RetrievedChunk]:
    settings = get_settings()
    candidate_limit = (
        top_n if top_n is not None else settings.rerank_candidate_pool_size
    )
    vector_rows = await _vector_search(
        db,
        actor=actor,
        query_embedding=query_embedding,
        limit=candidate_limit,
    )
    fulltext_rows = await _fulltext_search(
        db,
        actor=actor,
        query=query,
        limit=candidate_limit,
    )

    scores: dict[uuid.UUID, float] = {}
    chunks: dict[uuid.UUID, Chunk] = {}
    for rank, (chunk, _distance) in enumerate(vector_rows):
        scores[chunk.id] = scores.get(chunk.id, 0.0) + 1.0 / (_RRF_K + rank)
        chunks[chunk.id] = chunk
    for rank, (chunk, _rank_score) in enumerate(fulltext_rows):
        scores[chunk.id] = scores.get(chunk.id, 0.0) + 1.0 / (_RRF_K + rank)
        chunks[chunk.id] = chunk

    ordered_ids = sorted(scores, key=scores.__getitem__, reverse=True)
    return [
        RetrievedChunk(
            chunk_id=chunk_id,
            document_id=chunks[chunk_id].document_id,
            content=chunks[chunk_id].content,
            heading_path=chunks[chunk_id].heading_path,
            score=scores[chunk_id],
        )
        for chunk_id in ordered_ids[:candidate_limit]
    ]


def rerank(query: str, candidates: list[RetrievedChunk]) -> list[RetrievedChunk]:
    if not candidates:
        return []

    settings = get_settings()
    try:
        raw_scores = list(
            get_rerank_provider().score(
                query=query,
                documents=[candidate.content for candidate in candidates],
            )
        )
        numeric_scores = [float(score) for score in raw_scores]
    except Exception as exc:
        # Reranking is an optional quality gate. Any provider/model contract failure must
        # result in an abstention at the RAG layer, never an unverified hybrid-order answer.
        logger.warning(
            "rerank_failed_abstaining",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return []

    if len(numeric_scores) != len(candidates):
        logger.warning(
            "rerank_score_count_mismatch_abstaining",
            expected=len(candidates),
            got=len(numeric_scores),
        )
        return []

    if not all(math.isfinite(score) for score in numeric_scores):
        logger.warning("rerank_returned_non_finite_score_abstaining")
        return []

    ranked_pairs = sorted(
        zip(candidates, numeric_scores, strict=True),
        key=lambda pair: pair[1],
        reverse=True,
    )
    return [
        RetrievedChunk(
            chunk_id=candidate.chunk_id,
            document_id=candidate.document_id,
            content=candidate.content,
            heading_path=candidate.heading_path,
            score=score,
        )
        for candidate, score in ranked_pairs[: settings.rerank_top_n]
    ]
