"""RAG pipeline: Azure Blob Storage -> text extraction -> token chunking -> Azure OpenAI embeddings -> Qdrant.

Ingestion is incremental: each blob's SHA-256 + chunk configuration is recorded in a manifest. Unchanged
blobs are skipped, changed blobs have their old chunks deleted before new ones are written, and blobs
removed from the container have their chunks removed. Point IDs are deterministic (uuid5), so even a
repeated write of the same chunk overwrites instead of duplicating.
"""
import hashlib
import io
import re
import time
import uuid
from dataclasses import dataclass

import tiktoken
from azure.storage.blob import BlobServiceClient
from docx import Document as DocxDocument
from pypdf import PdfReader
from qdrant_client import QdrantClient, models

import config
import llm
import store
from common import get_logger, log_event

log = get_logger("rag")
_ENC = tiktoken.get_encoding("cl100k_base")  # tokenizer used by Azure OpenAI embedding models
_NAMESPACE = uuid.UUID("5b0c2a8e-6a51-4f7e-9d0c-3d7e9c1b2a40")
_qdrant: QdrantClient | None = None


class RagError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def qdrant() -> QdrantClient:
    global _qdrant
    if _qdrant is None:
        _qdrant = QdrantClient(url=config.QDRANT_URL, timeout=10)
    return _qdrant


def blob_container():
    if not config.BLOB_CONNECTION:
        raise RagError(503, "BLOB_NOT_CONFIGURED", "AZURE_STORAGE_CONNECTION_STRING is not configured")
    return BlobServiceClient.from_connection_string(config.BLOB_CONNECTION).get_container_client(config.BLOB_CONTAINER)


def count_tokens(text: str) -> int:
    return len(_ENC.encode(text))


# ------------------------------------------------------------------ extraction

def _clean(text: str) -> str:
    text = text.replace(" ", " ")
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def extract_pages(name: str, data: bytes) -> list[tuple[int, str]]:
    """Return [(page_number, text)]. PDF: real pages. DOCX: explicit page breaks. TXT: form-feed separated."""
    lower = name.lower()
    if lower.endswith(".pdf"):
        pages = [(i + 1, page.extract_text() or "") for i, page in enumerate(PdfReader(io.BytesIO(data)).pages)]
    elif lower.endswith(".docx"):
        doc = DocxDocument(io.BytesIO(data))
        pages, current, page_no = [], [], 1
        for para in doc.paragraphs:
            if para.text.strip():
                current.append(para.text)
            if 'w:type="page"' in para._p.xml:  # explicit page break ends the current page
                pages.append((page_no, "\n".join(current)))
                current, page_no = [], page_no + 1
        for table in doc.tables:
            current.extend(" | ".join(cell.text for cell in row.cells) for row in table.rows)
        pages.append((page_no, "\n".join(current)))
    else:
        text = data.decode("utf-8", errors="replace")
        pages = [(i + 1, part) for i, part in enumerate(text.split("\f"))]
    return [(n, _clean(t)) for n, t in pages if _clean(t)]


# ------------------------------------------------------------------ chunking

@dataclass
class Chunk:
    index: int
    text: str
    page_start: int
    page_end: int
    tokens: int


def chunk_pages(pages: list[tuple[int, str]], size: int, overlap: int) -> list[Chunk]:
    """Token-based sliding window over the whole document; each token remembers its page, so a chunk can
    be cited with the page range it spans."""
    if size <= 0 or overlap < 0 or overlap >= size:
        raise ValueError("chunk size must be > 0 and 0 <= overlap < size")
    tokens: list[int] = []
    page_of: list[int] = []
    for page_no, text in pages:
        ids = _ENC.encode(text + "\n\n")
        tokens.extend(ids)
        page_of.extend([page_no] * len(ids))
    chunks, start, idx = [], 0, 0
    while start < len(tokens):
        end = min(start + size, len(tokens))
        text = _ENC.decode(tokens[start:end]).strip()
        if text:
            chunks.append(Chunk(idx, text, page_of[start], page_of[end - 1], end - start))
            idx += 1
        if end == len(tokens):
            break
        start = end - overlap
    return chunks


# ------------------------------------------------------------------ ingestion

def _ensure_collection(name: str, dim: int) -> None:
    client = qdrant()
    if not client.collection_exists(name):
        client.create_collection(name, vectors_config=models.VectorParams(size=dim, distance=models.Distance.COSINE))
        client.create_payload_index(name, "blob_path", models.PayloadSchemaType.KEYWORD)
        log_event(log, "vector collection created", collection=name, dimensions=dim)


def _delete_blob_points(collection: str, blob_path: str) -> None:
    if qdrant().collection_exists(collection):
        qdrant().delete(collection, points_selector=models.FilterSelector(filter=models.Filter(
            must=[models.FieldCondition(key="blob_path", match=models.MatchValue(value=blob_path))])), wait=True)


def collection_count(collection: str) -> int:
    if not qdrant().collection_exists(collection):
        return 0
    return qdrant().count(collection, exact=True).count


def ingest(*, collection: str | None = None, chunk_size: int | None = None, chunk_overlap: int | None = None,
           force: bool = False, user_id: str | None = None, correlation_id: str = "-") -> dict:
    collection = collection or config.QDRANT_COLLECTION
    size = chunk_size or config.CHUNK_SIZE_TOKENS
    overlap = config.CHUNK_OVERLAP_TOKENS if chunk_overlap is None else chunk_overlap
    chunk_config = f"{config.EMBEDDING_DEPLOYMENT}|size={size}|overlap={overlap}"
    started = time.perf_counter()
    container = blob_container()
    known = store.manifest(collection)
    seen: set[str] = set()
    documents, embedding_tokens = [], 0
    log_event(log, "ingestion started", collection=collection, chunk_size=size, chunk_overlap=overlap, force=force)

    for item in container.list_blobs(include=["metadata"]):
        blob_path = f"{config.BLOB_CONTAINER}/{item.name}"
        seen.add(blob_path)
        if not item.name.lower().endswith((".pdf", ".docx", ".txt")):
            documents.append({"document": item.name, "status": "skipped_unsupported_type"})
            continue
        data = container.download_blob(item.name).readall()
        sha = hashlib.sha256(data).hexdigest()
        prior = known.get(blob_path)
        if prior and not force and prior["content_sha256"] == sha and prior["chunk_config"] == chunk_config:
            documents.append({"document": item.name, "status": "unchanged", "chunks": prior["chunk_count"]})
            log_event(log, "blob unchanged; skipped", document=item.name)
            continue
        pages = extract_pages(item.name, data)
        if not pages:
            documents.append({"document": item.name, "status": "no_extractable_text"})
            log_event(log, "no extractable text", level=30, document=item.name)
            continue
        chunks = chunk_pages(pages, size, overlap)
        uploaded_at = (item.metadata or {}).get("uploaded_at") or (item.last_modified.isoformat() if item.last_modified else None)
        points = []
        for i in range(0, len(chunks), config.EMBEDDING_BATCH):
            batch = chunks[i:i + config.EMBEDDING_BATCH]
            vectors, tokens = llm.embed([c.text for c in batch], purpose="ingestion")
            embedding_tokens += tokens
            for chunk, vector in zip(batch, vectors):
                chunk_id = f"{item.name}#chunk-{chunk.index:03d}"
                points.append(models.PointStruct(
                    id=str(uuid.uuid5(_NAMESPACE, f"{collection}|{blob_path}|{sha}|{chunk.index}")),
                    vector=vector,
                    payload={"document_name": item.name, "blob_path": blob_path, "page": chunk.page_start,
                             "page_end": chunk.page_end, "chunk_id": chunk_id, "chunk_index": chunk.index,
                             "upload_date": uploaded_at, "content_sha256": sha, "chunk_tokens": chunk.tokens,
                             "chunk_config": chunk_config, "text": chunk.text}))
        _ensure_collection(collection, len(points[0].vector))
        _delete_blob_points(collection, blob_path)   # changed blob: remove stale chunks first
        qdrant().upsert(collection, points=points, wait=True)
        store.upsert_manifest(collection, blob_path, item.name, sha, item.etag, chunk_config, len(pages), len(chunks), uploaded_at)
        status = "updated" if prior else "indexed"
        documents.append({"document": item.name, "status": status, "pages": len(pages), "chunks": len(chunks)})
        log_event(log, f"blob {status}", document=item.name, blob_path=blob_path, pages=len(pages), chunks=len(chunks),
                  upload_date=uploaded_at, sha256=sha[:12])

    for blob_path, prior in known.items():
        if blob_path not in seen:
            _delete_blob_points(collection, blob_path)
            store.delete_manifest(collection, blob_path)
            documents.append({"document": prior["document_name"], "status": "removed"})
            log_event(log, "blob removed from index", blob_path=blob_path)

    report = {"collection": collection, "chunk_size_tokens": size, "chunk_overlap_tokens": overlap,
              "embedding_deployment": config.EMBEDDING_DEPLOYMENT, "documents": documents,
              "vector_count": collection_count(collection), "embedding_tokens": embedding_tokens,
              "estimated_cost_usd": round(llm.cost(0, 0, embedding_tokens), 6),
              "duration_s": round(time.perf_counter() - started, 2)}
    run_id = uuid.uuid4()
    store.record_run(run_id, collection, chunk_config, user_id, correlation_id, report)
    log_event(log, "ingestion finished", run_id=str(run_id), collection=collection, vector_count=report["vector_count"],
              embedding_tokens=embedding_tokens)
    return {"run_id": str(run_id), **report}


# ------------------------------------------------------------------ retrieval

@dataclass
class Hit:
    label: str
    score: float
    payload: dict

    def citation(self) -> dict:
        p = self.payload
        pages = str(p["page"]) if p["page"] == p.get("page_end", p["page"]) else f"{p['page']}-{p['page_end']}"
        return {"label": self.label, "document": p["document_name"], "page": pages, "blob_path": p["blob_path"],
                "chunk_id": p["chunk_id"], "score": round(self.score, 4)}


def retrieve(question: str, *, top_k: int, threshold: float, collection: str | None = None) -> tuple[list[Hit], list[Hit], int]:
    """Return (all_hits, hits_passing_threshold, embedding_tokens)."""
    collection = collection or config.QDRANT_COLLECTION
    if not qdrant().collection_exists(collection):
        raise RagError(409, "INDEX_EMPTY", f"Vector collection '{collection}' does not exist yet. Run POST /ai/ingest first.")
    [vector], tokens = llm.embed([question], purpose="query")
    points = qdrant().query_points(collection, query=vector, limit=top_k, with_payload=True).points
    hits = [Hit(f"S{i + 1}", p.score, p.payload) for i, p in enumerate(points)]
    passing = [h for h in hits if h.score >= threshold]
    log_event(log, "retrieval", collection=collection, top_k=top_k, threshold=threshold,
              scores=[round(h.score, 4) for h in hits], passing=len(passing))
    return hits, passing, tokens


def build_context(hits: list[Hit]) -> str:
    blocks = []
    for h in hits:
        c = h.citation()
        blocks.append(f"[{h.label}] document: {c['document']} | page: {c['page']}\n{h.payload['text']}")
    return "\n\n---\n\n".join(blocks)
