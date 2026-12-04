"""document-service: upload, list, fetch and delete bank policy documents in Azure Blob Storage (ADMIN only).

Azure Blob Storage is this service's only data store. Upload metadata (uploader, upload date, content hash)
is kept as blob metadata so the ingestion job can record it and detect changed blobs.
"""
import hashlib
import os
import re
from datetime import datetime, timezone

from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from azure.storage.blob import BlobServiceClient, ContentSettings
from fastapi import File, Request, UploadFile
from fastapi.responses import Response

from common import ApiError, create_app, get_logger, log_event, require_user

CONNECTION = os.getenv("AZURE_STORAGE_CONNECTION_STRING", "")
CONTAINER = os.getenv("AZURE_STORAGE_CONTAINER", "bank-policies")
MAX_BYTES = int(os.getenv("MAX_DOCUMENT_BYTES", str(10 * 1024 * 1024)))
ALLOWED = {".pdf": "application/pdf", ".txt": "text/plain; charset=utf-8",
           ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")

log = get_logger()
_client: BlobServiceClient | None = None


def container():
    global _client
    if not CONNECTION:
        raise ApiError(503, "BLOB_NOT_CONFIGURED", "AZURE_STORAGE_CONNECTION_STRING is not configured")
    if _client is None:
        _client = BlobServiceClient.from_connection_string(CONNECTION)
        try:
            _client.create_container(CONTAINER)
            log_event(log, "blob container created", container=CONTAINER)
        except ResourceExistsError:
            pass
    return _client.get_container_client(CONTAINER)


def health() -> dict:
    if not CONNECTION:
        return {"blob_storage": "not_configured"}
    container().get_container_properties()  # raises -> degraded
    return {"blob_storage": "ok", "container": CONTAINER}


app = create_app("document-service", health_check=health)


def require_admin(request: Request) -> str:
    user_id, role = require_user(request)
    if role != "ADMIN":
        raise ApiError(403, "FORBIDDEN", "ADMIN role required")
    return user_id


def _describe(props) -> dict:
    meta = props.metadata or {}
    return {"name": props.name, "blob_path": f"{CONTAINER}/{props.name}", "size_bytes": props.size,
            "content_type": props.content_settings.content_type if props.content_settings else None,
            "last_modified": props.last_modified.isoformat() if props.last_modified else None,
            "etag": props.etag, "uploaded_by": meta.get("uploaded_by"), "uploaded_at": meta.get("uploaded_at"),
            "sha256": meta.get("sha256")}


@app.post("/documents", status_code=201)
async def upload(request: Request, file: UploadFile = File(...)):
    user_id = require_admin(request)
    name = os.path.basename(file.filename or "")
    ext = os.path.splitext(name)[1].lower()
    if not SAFE_NAME.match(name) or ext not in ALLOWED:
        raise ApiError(422, "UNSUPPORTED_DOCUMENT", "File name must be simple (letters, digits, . _ -) and end in .pdf, .docx or .txt")
    data = await file.read()
    if not data:
        raise ApiError(422, "EMPTY_DOCUMENT", "File is empty")
    if len(data) > MAX_BYTES:
        raise ApiError(413, "PAYLOAD_TOO_LARGE", f"Maximum document size is {MAX_BYTES} bytes")
    digest = hashlib.sha256(data).hexdigest()
    blob = container().get_blob_client(name)
    blob.upload_blob(data, overwrite=True, content_settings=ContentSettings(content_type=ALLOWED[ext]),
                     metadata={"uploaded_by": user_id, "uploaded_at": datetime.now(timezone.utc).isoformat(),
                               "sha256": digest})
    log_event(log, "document uploaded", document=name, size_bytes=len(data), sha256=digest[:12])
    return {**_describe(blob.get_blob_properties()), "next_step": "POST /ai/ingest to index the change"}


@app.get("/documents")
def list_documents(request: Request):
    require_admin(request)
    docs = [_describe(container().get_blob_client(b.name).get_blob_properties()) for b in container().list_blobs()]
    return {"container": CONTAINER, "count": len(docs), "documents": docs}


@app.get("/documents/{name}")
def fetch_document(name: str, request: Request, download: bool = False):
    require_admin(request)
    blob = container().get_blob_client(name)
    try:
        props = blob.get_blob_properties()
    except ResourceNotFoundError:
        raise ApiError(404, "DOCUMENT_NOT_FOUND", f"Document '{name}' not found")
    if not download:
        return _describe(props)
    data = blob.download_blob().readall()
    return Response(data, media_type=props.content_settings.content_type or "application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.delete("/documents/{name}")
def delete_document(name: str, request: Request):
    require_admin(request)
    try:
        container().delete_blob(name)
    except ResourceNotFoundError:
        raise ApiError(404, "DOCUMENT_NOT_FOUND", f"Document '{name}' not found")
    log_event(log, "document deleted", document=name)
    return {"deleted": name, "next_step": "POST /ai/ingest to remove its chunks from the vector index"}
