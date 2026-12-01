from collections.abc import Sequence
from typing import Protocol

from sentence_transformers import SentenceTransformer

from rag_lab.config import Settings, settings


class EmbeddingError(RuntimeError):
    """Raised when text cannot be embedded or the provider is incompatible."""


class EmbeddingProvider(Protocol):
    model_identifier: str
    model_revision: str
    dimension: int

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class SentenceTransformerEmbeddingProvider:
    """Local Sentence Transformers provider loaded at an explicit model revision."""

    def __init__(self, config: Settings = settings) -> None:
        self.model_identifier = config.embedding_model
        self.model_revision = config.embedding_model_revision
        self._batch_size = config.embedding_batch_size
        try:
            self._model = SentenceTransformer(
                self.model_identifier,
                revision=self.model_revision,
                device="cpu",
            )
            if hasattr(self._model, "get_embedding_dimension"):
                model_dimension = self._model.get_embedding_dimension()
            else:
                model_dimension = self._model.get_sentence_embedding_dimension()
        except Exception as exc:
            raise EmbeddingError(
                "embedding model could not be loaded; verify model revision and local cache"
            ) from exc
        if model_dimension is None or model_dimension != config.embedding_dimension:
            raise EmbeddingError(
                f"embedding model dimension {model_dimension} does not match "
                f"configured dimension {config.embedding_dimension}"
            )
        self.dimension = model_dimension

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        try:
            vectors = self._model.encode(
                list(texts),
                batch_size=self._batch_size,
                convert_to_numpy=True,
                normalize_embeddings=False,
                show_progress_bar=False,
            )
        except Exception as exc:
            raise EmbeddingError("embedding generation failed") from exc
        return [vector.tolist() for vector in vectors]


def create_embedding_provider(config: Settings = settings) -> SentenceTransformerEmbeddingProvider:
    return SentenceTransformerEmbeddingProvider(config)
