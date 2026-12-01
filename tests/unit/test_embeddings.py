from rag_lab.config import Settings
from rag_lab.embeddings import SentenceTransformerEmbeddingProvider


class FakeVector:
    def __init__(self, values):
        self.values = values

    def tolist(self):
        return self.values


class FakeSentenceTransformer:
    def __init__(self, model_identifier, revision, device):
        self.model_identifier = model_identifier
        self.revision = revision
        self.device = device

    def get_sentence_embedding_dimension(self):
        return 3

    def encode(self, texts, **kwargs):
        return [FakeVector([float(index), 1.0, 2.0]) for index, _ in enumerate(texts)]


def test_sentence_transformer_provider_loads_pinned_model(monkeypatch) -> None:
    import rag_lab.embeddings as embeddings_module

    monkeypatch.setattr(embeddings_module, "SentenceTransformer", FakeSentenceTransformer)
    config = Settings(
        embedding_model="test/model",
        embedding_model_revision="revision-123",
        embedding_dimension=3,
        embedding_batch_size=4,
    )

    provider = SentenceTransformerEmbeddingProvider(config)

    assert provider.model_identifier == "test/model"
    assert provider.model_revision == "revision-123"
    assert provider.dimension == 3
    assert provider.embed(["one", "two"]) == [[0.0, 1.0, 2.0], [1.0, 1.0, 2.0]]
