from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from bs4 import BeautifulSoup


@dataclass(frozen=True)
class KBDocument:
    doc_id: str
    source: str  # "website" | "json"
    url: Optional[str]
    title: str
    text: str
    metadata: dict[str, Any]


_WS_RE = re.compile(r"\s+")


def _norm_ws(s: str) -> str:
    return _WS_RE.sub(" ", (s or "").replace("\x00", " ")).strip()


def html_to_text(html: str) -> tuple[str, str]:
    """
    Convert HTML to clean text and a best-effort title.
    """
    soup = BeautifulSoup(html or "", "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    title = ""
    if soup.title and soup.title.string:
        title = _norm_ws(soup.title.string)

    text = _norm_ws(soup.get_text(" "))
    return text, title


def stable_doc_id(*, source: str, url: Optional[str], title: str, text: str) -> str:
    h = hashlib.sha256()
    h.update(source.encode("utf-8"))
    h.update(b"\n")
    h.update((url or "").encode("utf-8"))
    h.update(b"\n")
    h.update(title.encode("utf-8"))
    h.update(b"\n")
    h.update(text.encode("utf-8"))
    return h.hexdigest()[:32]


def chunk_text(text: str, *, max_chars: int = 2200, overlap_chars: int = 250) -> list[str]:
    """
    Simple char-based chunker with overlap. Good enough to start; we can upgrade later.
    """
    t = (text or "").strip()
    if not t:
        return []
    if max_chars <= 0:
        return [t]

    out: list[str] = []
    i = 0
    n = len(t)
    while i < n:
        j = min(n, i + max_chars)
        chunk = t[i:j].strip()
        if chunk:
            out.append(chunk)
        if j >= n:
            break
        i = max(0, j - overlap_chars)
        if i == j:
            i = j
    return out


def documents_from_json_upload(data: Any, *, source_name: str = "json_upload") -> list[KBDocument]:
    """
    Accept arbitrary JSON and flatten it into text docs.
    Strategy: one doc per top-level item if list; otherwise one doc for whole object.
    """
    docs: list[KBDocument] = []
    if isinstance(data, list):
        items: Iterable[Any] = data
    else:
        items = [data]

    for idx, item in enumerate(items):
        text = _norm_ws(json.dumps(item, ensure_ascii=False, indent=2))
        title = f"{source_name}:{idx}"
        doc_id = stable_doc_id(source="json", url=None, title=title, text=text)
        docs.append(
            KBDocument(
                doc_id=doc_id,
                source="json",
                url=None,
                title=title,
                text=text,
                metadata={"source_name": source_name, "index": idx},
            )
        )
    return docs

