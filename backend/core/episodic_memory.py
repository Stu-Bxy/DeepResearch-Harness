from datetime import datetime, timezone
import logging
import math
import os
from threading import Lock
from uuid import UUID

from qdrant_client import QdrantClient, models

from core.config import BACKEND_DIR
from core.embeddings import embeddings

logger = logging.getLogger(__name__)
# Version the collection because earlier releases stored OpenAI vectors (with a
# different dimension) under ``research_episodes``.  Keeping it preserves old
# data and makes this migration safe for an existing local Qdrant directory.
COLLECTION_NAME = "research_episodes_bge_small_zh_v1"
QDRANT_PATH = BACKEND_DIR / "qdrant_storage"
EPISODIC_MEMORY_ENABLED = os.getenv("EPISODIC_MEMORY_ENABLED", "true").strip().lower() in {
    "1", "true", "yes", "on"
}
_collection_lock = Lock()
_client_lock = Lock()
_client: QdrantClient | None = None


def get_qdrant_client() -> QdrantClient:
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                qdrant_url = os.getenv("QDRANT_URL")
                _client = (
                    QdrantClient(
                        url=qdrant_url,
                        api_key=os.getenv("QDRANT_API_KEY") or None,
                    )
                    if qdrant_url
                    else QdrantClient(path=str(QDRANT_PATH))
                )
    return _client


def _ensure_collection(client: QdrantClient, vector_size: int) -> None:
    if client.collection_exists(COLLECTION_NAME):
        return
    with _collection_lock:
        if not client.collection_exists(COLLECTION_NAME):
            client.create_collection(
                collection_name=COLLECTION_NAME,
                vectors_config=models.VectorParams(
                    size=vector_size, distance=models.Distance.COSINE
                ),
            )
            client.create_payload_index(
                collection_name=COLLECTION_NAME,
                field_name="session_id",
                field_schema=models.PayloadSchemaType.KEYWORD,
            )
            client.create_payload_index(
                collection_name=COLLECTION_NAME,
                field_name="user_id",
                field_schema=models.PayloadSchemaType.KEYWORD,
            )


def index_episode(
    task_id: str, user_id: str, session_id: str, question: str, answer: str,
    created_at: str | None = None,
) -> None:
    if not EPISODIC_MEMORY_ENABLED:
        return
    episode_time = created_at or datetime.now(timezone.utc).isoformat()
    text = f"用户问题：{question}\n研究报告：{answer[:6000]}"
    vector = embeddings.embed_query(text)
    client = get_qdrant_client()
    _ensure_collection(client, len(vector))
    client.upsert(
        collection_name=COLLECTION_NAME,
        points=[
            models.PointStruct(
                id=str(UUID(task_id)),
                vector=vector,
                payload={
                    "task_id": task_id,
                    "user_id": user_id,
                    "session_id": session_id,
                    "question": question,
                    "answer": answer[:3000],
                    "created_at": episode_time,
                },
            )
        ],
        wait=True,
    )


def retrieve_episodes(
    query: str,
    user_id: str,
    session_id: str,
    as_of: str,
    top_k: int = 3,
    half_life_days: float = 30.0,
) -> list[dict]:
    if not EPISODIC_MEMORY_ENABLED:
        return []
    client = get_qdrant_client()
    if not client.collection_exists(COLLECTION_NAME):
        return []
    vector = embeddings.embed_query(query)
    result = client.query_points(
        collection_name=COLLECTION_NAME,
        query=vector,
        query_filter=models.Filter(
            must=[
                models.FieldCondition(
                    key="user_id", match=models.MatchValue(value=user_id)
                ),
                models.FieldCondition(
                    key="session_id", match=models.MatchValue(value=session_id)
                ),
            ]
        ),
        limit=max(top_k * 4, top_k),
        with_payload=True,
    )
    reference_time = datetime.fromisoformat(as_of)
    ranked = []
    for point in result.points:
        payload = point.payload or {}
        created_at = payload.get("created_at")
        try:
            age_days = max(
                0.0,
                (reference_time - datetime.fromisoformat(created_at)).total_seconds()
                / 86400,
            )
        except (TypeError, ValueError):
            age_days = 0.0
        recency = math.exp(-math.log(2) * age_days / half_life_days)
        semantic_score = max(0.0, float(point.score or 0.0))
        score = semantic_score * (0.8 + 0.2 * recency)
        if semantic_score < 0.30:
            continue
        ranked.append(
            {
                "task_id": payload.get("task_id"),
                "question": payload.get("question", ""),
                "answer": payload.get("answer", ""),
                "created_at": created_at,
                "semantic_score": semantic_score,
                "score": score,
            }
        )
    ranked.sort(key=lambda episode: episode["score"], reverse=True)
    return ranked[:top_k]
