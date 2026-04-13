from __future__ import annotations

import os
from typing import Any

import requests

from ..llm_agent import _get_secret_value_maybe
from ..settings import Settings


def embed_texts(*, settings: Settings, texts: list[str]) -> list[list[float]]:
    """
    OpenAI-compatible embeddings endpoint.
    Uses the same API key sources as llm_agent.
    """
    raw_key = ""
    if settings.LLM_API_KEY is not None:
        raw_key = _get_secret_value_maybe(settings.LLM_API_KEY).strip()
    if not raw_key:
        raw_key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    if not raw_key:
        raise RuntimeError("LLM_API_KEY/OPENAI_API_KEY missing; required for embeddings.")

    endpoint = (settings.LLM_ENDPOINT or "").strip()
    # If user configured chat-completions endpoint, derive embeddings endpoint; otherwise default OpenAI.
    if not endpoint:
        endpoint = "https://api.openai.com/v1/embeddings"
    elif endpoint.endswith("/chat/completions"):
        endpoint = endpoint[: -len("/chat/completions")] + "/embeddings"
    elif endpoint.endswith("/v1/chat/completions"):
        endpoint = endpoint[: -len("/chat/completions")] + "/embeddings"

    headers = {"Authorization": f"Bearer {raw_key}", "Content-Type": "application/json"}
    payload: dict[str, Any] = {"model": settings.EMBEDDING_MODEL, "input": texts}
    resp = requests.post(endpoint, headers=headers, json=payload, timeout=60)
    resp.raise_for_status()
    data = resp.json()
    items = data.get("data") or []
    # Ensure correct order by index.
    items_sorted = sorted(items, key=lambda x: int(x.get("index") or 0))
    return [list(it.get("embedding") or []) for it in items_sorted]

