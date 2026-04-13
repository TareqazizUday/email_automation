from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from ..settings import Settings
from .embedder import embed_texts
from .store import RetrievedChunk, VectorStore


@dataclass(frozen=True)
class RetrievalResult:
    chunks: list[RetrievedChunk]

    def as_prompt_context(self) -> str:
        parts: list[str] = []
        for i, c in enumerate(self.chunks, start=1):
            src = c.url or c.title or c.doc_id
            parts.append(f"[{i}] source={src} score={c.score:.3f}\n{c.chunk_text}")
        return "\n\n".join(parts).strip()


def retrieve_for_email(
    *,
    settings: Settings,
    vector_store: VectorStore,
    subject: str,
    body_text: str,
    top_k: int = 6,
) -> RetrievalResult:
    q = (subject or "").strip() + "\n" + (body_text or "").strip()
    q = q.strip()
    if not q:
        return RetrievalResult(chunks=[])
    q_emb = embed_texts(settings=settings, texts=[q])[0]
    chunks = vector_store.search(query_embedding=q_emb, top_k=top_k)
    return RetrievalResult(chunks=chunks)

