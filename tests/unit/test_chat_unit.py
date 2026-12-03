import uuid

from rag_lab.chat import answer_question
from rag_lab.config import Settings
from rag_lab.generation import GenerationProviderError
from rag_lab.indexing import IndexConfiguration
from rag_lab.retrieval import Evidence, SearchResult


class FakeProvider:
    def __init__(self, answer: str):
        self.answer = answer
        self.calls = 0

    def generate(self, *, system_prompt: str, user_prompt: str) -> str:
        self.calls += 1
        return self.answer


def test_empty_retrieval_does_not_call_llm(monkeypatch) -> None:
    provider = FakeProvider("should not run")
    monkeypatch.setattr(
        "rag_lab.chat.search_evidence",
        lambda **kwargs: SearchResult(evidence=(), reason="no_matching_chunks"),
    )

    result = answer_question(
        session=object(),
        qdrant_client=object(),
        question="question",
        tenant_id=uuid.uuid4(),
        provider=provider,
        embedding_provider=object(),
        index_config=IndexConfiguration("collection", "model", "rev", 3, "Cosine", 10, 2),
        config=Settings(llm_context_max_characters=100),
    )

    assert result.status == "insufficient_evidence"
    assert result.reason == "no_matching_chunks"
    assert provider.calls == 0


def test_chat_passes_only_retrieved_evidence_to_provider(monkeypatch) -> None:
    item = Evidence(uuid.uuid4(), 1, 4, 0, "validated source", 0.8)
    provider = FakeProvider("The answer is validated [C1].")
    monkeypatch.setattr(
        "rag_lab.chat.search_evidence",
        lambda **kwargs: SearchResult(evidence=(item,), reason=None),
    )
    monkeypatch.setattr("rag_lab.chat.revalidate_evidence", lambda *args, **kwargs: (item,))

    result = answer_question(
        session=object(),
        qdrant_client=object(),
        question="question",
        tenant_id=uuid.uuid4(),
        provider=provider,
        embedding_provider=object(),
        index_config=IndexConfiguration("collection", "model", "rev", 3, "Cosine", 10, 2),
        config=Settings(llm_context_max_characters=1000),
    )

    assert result.status == "grounded"
    assert result.generation is not None
    assert result.generation.citations[0].evidence == item
    assert provider.calls == 1


def test_provider_failures_propagate_as_controlled_generation_errors(monkeypatch) -> None:
    item = Evidence(uuid.uuid4(), 1, 1, 0, "validated source", 0.8)

    class FailingProvider:
        def generate(self, *, system_prompt: str, user_prompt: str) -> str:
            raise GenerationProviderError("provider timed out")

    monkeypatch.setattr(
        "rag_lab.chat.search_evidence",
        lambda **kwargs: SearchResult(evidence=(item,), reason=None),
    )

    try:
        answer_question(
            session=object(),
            qdrant_client=object(),
            question="question",
            tenant_id=uuid.uuid4(),
            provider=FailingProvider(),
            embedding_provider=object(),
            index_config=IndexConfiguration("collection", "model", "rev", 3, "Cosine", 10, 2),
        )
    except GenerationProviderError as exc:
        assert str(exc) == "provider timed out"
    else:
        raise AssertionError("provider error was not propagated")
