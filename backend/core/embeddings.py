"""Local embeddings used by memory retrieval.

The research gateway only needs chat-completions access.  Memory vectors are
generated locally, so a gateway without an embeddings endpoint still works.
"""

from collections.abc import Iterable
import os
from threading import Lock


DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"


class LocalEmbeddings:
    """Thread-safe lazy wrapper around FastEmbed's ONNX Runtime encoder."""

    def __init__(self, model_name: str | None = None) -> None:
        self.model_name = model_name or os.getenv(
            "LOCAL_EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL
        )
        self._model = None
        self._lock = Lock()

    def _get_model(self):
        if self._model is None:
            with self._lock:
                if self._model is None:
                    # Import lazily: starting the API does not download or load a
                    # model until memory is first indexed or searched.
                    from fastembed import TextEmbedding

                    self._model = TextEmbedding(model_name=self.model_name)
        return self._model

    def embed_documents(self, texts: Iterable[str]) -> list[list[float]]:
        values = [text.strip() for text in texts if text and text.strip()]
        if not values:
            return []
        return [vector.tolist() for vector in self._get_model().embed(values)]

    def embed_query(self, text: str) -> list[float]:
        vectors = self.embed_documents([text])
        if not vectors:
            raise ValueError("Cannot embed an empty memory query")
        return vectors[0]


embeddings = LocalEmbeddings()
