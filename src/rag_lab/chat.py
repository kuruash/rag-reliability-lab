import uuid
from dataclasses import dataclass

from qdrant_client import QdrantClient
from sqlalchemy.orm import Session

from rag_lab.config import Settings, settings
from rag_lab.generation import (
    SYSTEM_PROMPT,
    LLMProvider,
    ValidatedGeneration,
    build_evidence_context,
    build_generation_prompt,
    validate_generation,
)
from rag_lab.indexing import IndexConfiguration
from rag_lab.retrieval import SearchResult, revalidate_evidence, search_evidence


@dataclass(frozen=True, slots=True)
class ChatResult:
    answer: str
    status: str
    reason: str | None
    generation: ValidatedGeneration | None


def answer_question(
    *,
    session: Session,
    qdrant_client: QdrantClient,
    question: str,
    tenant_id: uuid.UUID,
    provider: LLMProvider,
    embedding_provider: object,
    index_config: IndexConfiguration,
    config: Settings = settings,
    top_k: int = 5,
) -> ChatResult:
    retrieval: SearchResult = search_evidence(
        session=session,
        qdrant_client=qdrant_client,
        query=question,
        tenant_id=tenant_id,
        provider=embedding_provider,
        config=index_config,
        top_k=top_k,
        overfetch_factor=config.search_overfetch_factor,
        max_top_k=config.search_max_top_k,
        max_candidates=config.search_max_candidates,
        consistency_retries=config.search_consistency_retries,
    )
    if not retrieval.evidence:
        return ChatResult(
            answer="I do not have enough validated evidence to answer that question.",
            status="insufficient_evidence",
            reason=retrieval.reason or "no_valid_evidence",
            generation=None,
        )

    context = build_evidence_context(
        retrieval.evidence,
        max_characters=config.llm_context_max_characters,
    )
    if not context.items:
        return ChatResult(
            answer="I do not have enough validated evidence to answer that question.",
            status="insufficient_evidence",
            reason="context_budget_exhausted",
            generation=None,
        )
    answer = provider.generate(
        system_prompt=SYSTEM_PROMPT,
        user_prompt=build_generation_prompt(question, context),
    )
    generation = validate_generation(answer, context)
    final_evidence = revalidate_evidence(
        session,
        tuple(item.evidence for item in context.items),
        tenant_id=tenant_id,
        config=index_config,
    )
    if len(final_evidence) != len(context.items):
        return ChatResult(
            answer="I could not return an answer because the supporting evidence changed.",
            status="abstained",
            reason="evidence_changed_during_generation",
            generation=None,
        )
    return ChatResult(
        answer=generation.answer,
        status=generation.status,
        reason=generation.reason,
        generation=generation,
    )
