import uuid

from fastapi.testclient import TestClient

from rag_lab import main as main_module
from rag_lab.db import get_session
from rag_lab.retrieval import Evidence, SearchResult


class FakeQdrant:
    def close(self):
        return None


class FakeProvider:
    pass


def test_search_route_returns_evidence_contract(monkeypatch) -> None:
    evidence = Evidence(
        document_id=uuid.UUID("00000000-0000-4000-8000-000000000123"),
        version=2,
        page_number=3,
        chunk_index=4,
        text="authorized evidence",
        score=0.88,
    )
    monkeypatch.setattr(main_module, "create_qdrant_client", lambda: FakeQdrant())
    monkeypatch.setattr(main_module, "create_embedding_provider", lambda: FakeProvider())
    monkeypatch.setattr(
        main_module,
        "search_evidence",
        lambda **kwargs: SearchResult(evidence=(evidence,), reason=None),
    )

    def override_get_session():
        yield object()

    main_module.app.dependency_overrides[get_session] = override_get_session

    try:
        with TestClient(main_module.app) as client:
            response = client.post("/api/v1/search", json={"query": "policy", "top_k": 1})
    finally:
        main_module.app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json() == {
        "evidence": [
            {
                "document_id": str(evidence.document_id),
                "version": 2,
                "page_number": 3,
                "chunk_index": 4,
                "text": "authorized evidence",
                "score": 0.88,
            }
        ],
        "reason": None,
    }
