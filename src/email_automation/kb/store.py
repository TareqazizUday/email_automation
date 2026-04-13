from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, Optional

import psycopg

from ..settings import Settings


@dataclass(frozen=True)
class RetrievedChunk:
    doc_id: str
    chunk_id: str
    source: str
    url: Optional[str]
    title: str
    chunk_text: str
    score: float
    metadata: dict[str, Any]


def _vector_literal(v: list[float]) -> str:
    # pgvector accepts: '[1,2,3]'::vector
    return "[" + ",".join(f"{x:.8f}" for x in v) + "]"


class VectorStore:
    def __init__(self, *, settings: Settings) -> None:
        self._settings = settings
        self._dsn = (settings.VECTOR_DB_DSN or "").strip()
        if not self._dsn:
            raise RuntimeError("VECTOR_DB_DSN is not set. Configure Postgres+pgvector DSN in .env")
        self._ensure_schema()

    def _connect(self):
        return psycopg.connect(self._dsn, autocommit=True)

    def _ensure_schema(self) -> None:
        dim = int(self._settings.EMBEDDING_DIM or 1536)
        with self._connect() as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS kb_documents (
                  doc_id TEXT PRIMARY KEY,
                  source TEXT NOT NULL,
                  url TEXT,
                  title TEXT NOT NULL,
                  metadata_json TEXT NOT NULL
                );
                """
            )
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS kb_chunks (
                  chunk_id TEXT PRIMARY KEY,
                  doc_id TEXT NOT NULL REFERENCES kb_documents(doc_id) ON DELETE CASCADE,
                  chunk_index INT NOT NULL,
                  chunk_text TEXT NOT NULL,
                  embedding vector({dim}) NOT NULL
                );
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS kb_chunks_doc_id_idx ON kb_chunks(doc_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS kb_chunks_embedding_idx ON kb_chunks USING ivfflat (embedding vector_cosine_ops);")

    def upsert_document_with_chunks(
        self,
        *,
        doc_id: str,
        source: str,
        url: Optional[str],
        title: str,
        metadata: dict[str, Any],
        chunks: list[tuple[str, list[float]]],  # (chunk_text, embedding)
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kb_documents (doc_id, source, url, title, metadata_json)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (doc_id) DO UPDATE SET
                  source = EXCLUDED.source,
                  url = EXCLUDED.url,
                  title = EXCLUDED.title,
                  metadata_json = EXCLUDED.metadata_json
                """,
                (doc_id, source, url, title, json.dumps(metadata, ensure_ascii=False)),
            )
            # Replace chunks for doc.
            conn.execute("DELETE FROM kb_chunks WHERE doc_id = %s", (doc_id,))
            for idx, (chunk_text, emb) in enumerate(chunks):
                chunk_id = f"{doc_id}:{idx}"
                conn.execute(
                    "INSERT INTO kb_chunks (chunk_id, doc_id, chunk_index, chunk_text, embedding) VALUES (%s, %s, %s, %s, %s::vector)",
                    (chunk_id, doc_id, idx, chunk_text, _vector_literal(emb)),
                )

    def stats(self) -> dict[str, int]:
        with self._connect() as conn:
            d = conn.execute("SELECT COUNT(*) FROM kb_documents").fetchone()[0]
            c = conn.execute("SELECT COUNT(*) FROM kb_chunks").fetchone()[0]
        return {"documents": int(d or 0), "chunks": int(c or 0)}

    def search(
        self,
        *,
        query_embedding: list[float],
        top_k: int = 6,
    ) -> list[RetrievedChunk]:
        top_k = max(1, min(int(top_k), 20))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                  c.chunk_id,
                  c.doc_id,
                  c.chunk_text,
                  d.source,
                  d.url,
                  d.title,
                  d.metadata_json,
                  1 - (c.embedding <=> %s::vector) AS cosine_sim
                FROM kb_chunks c
                JOIN kb_documents d ON d.doc_id = c.doc_id
                ORDER BY c.embedding <=> %s::vector
                LIMIT %s
                """,
                (_vector_literal(query_embedding), _vector_literal(query_embedding), top_k),
            ).fetchall()
        out: list[RetrievedChunk] = []
        for r in rows:
            meta = {}
            try:
                meta = json.loads(r[6] or "{}")
            except Exception:
                meta = {}
            score = float(r[7] or 0.0)
            if math.isnan(score) or math.isinf(score):
                score = 0.0
            out.append(
                RetrievedChunk(
                    chunk_id=r[0],
                    doc_id=r[1],
                    chunk_text=r[2],
                    source=r[3],
                    url=r[4],
                    title=r[5],
                    metadata=meta,
                    score=score,
                )
            )
        return out

