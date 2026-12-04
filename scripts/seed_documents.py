#!/usr/bin/env python3
"""Upload bank policy documents to Azure Blob Storage through document-service (as ADMIN), then ingest.

    python scripts/seed_documents.py                         # all files in sample-docs/ (not the demo doc)
    python scripts/seed_documents.py --file sample-docs/demo-new-document/fixed-deposit-and-locker-rules.pdf
    python scripts/seed_documents.py --no-ingest             # upload only

Standard library only. Reads ADMIN_EMAIL / ADMIN_PASSWORD from .env.
"""
import argparse
import glob
import json
import mimetypes
import os
import sys
import urllib.error
import urllib.request
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = os.getenv("BASE_URL", "http://127.0.0.1:8080")


def load_env():
    path = os.path.join(ROOT, ".env")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.strip().split("=", 1)
                os.environ.setdefault(k, v)


def request(method, path, token=None, body=None, content_type="application/json", timeout=600):
    req = urllib.request.Request(BASE + path, data=body, method=method)
    req.add_header("Content-Type", content_type)
    req.add_header("X-Correlation-ID", f"seed-{uuid.uuid4().hex[:12]}")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def upload(path, token):
    boundary = uuid.uuid4().hex
    name = os.path.basename(path)
    ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
    with open(path, "rb") as fh:
        data = fh.read()
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\n"
            f"Content-Type: {ctype}\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    return request("POST", "/documents", token, body, f"multipart/form-data; boundary={boundary}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", action="append", help="upload only this file (repeatable)")
    parser.add_argument("--no-ingest", action="store_true")
    parser.add_argument("--force", action="store_true", help="re-embed every document even if unchanged")
    args = parser.parse_args()
    load_env()

    status, body = request("POST", "/auth/login", body=json.dumps(
        {"email": os.environ["ADMIN_EMAIL"], "password": os.environ["ADMIN_PASSWORD"]}).encode())
    if status != 200:
        sys.exit(f"Admin login failed ({status}): {body}")
    token = body["access_token"]

    files = args.file or sorted(f for ext in ("pdf", "docx", "txt")
                                for f in glob.glob(os.path.join(ROOT, "sample-docs", f"*.{ext}")))
    for path in files:
        status, body = upload(path, token)
        print(f"upload {os.path.basename(path):40s} -> {status} {body.get('blob_path') or body.get('error')}")
        if status >= 300:
            sys.exit(1)

    status, body = request("GET", "/documents", token)
    print(f"\nBlob container '{body.get('container')}' now holds {body.get('count')} documents")

    if not args.no_ingest:
        print("\nRunning ingestion (POST /ai/ingest) ...")
        status, report = request("POST", "/ai/ingest", token, json.dumps({"force": args.force}).encode())
        if status != 200:
            sys.exit(f"Ingestion failed ({status}): {report}")
        for doc in report["documents"]:
            print(f"  {doc['document']:40s} {doc['status']:10s} pages={doc.get('pages', '-')} chunks={doc.get('chunks', '-')}")
        print(f"Collection '{report['collection']}': {report['vector_count']} vectors "
              f"(chunk {report['chunk_size_tokens']}/{report['chunk_overlap_tokens']} tokens, "
              f"{report['embedding_tokens']} embedding tokens, {report['duration_s']} s)")


if __name__ == "__main__":
    main()
