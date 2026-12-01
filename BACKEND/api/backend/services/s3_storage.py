from __future__ import annotations

import base64
import time
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse

import boto3
from botocore.client import Config
from fastapi import HTTPException, UploadFile, status

from services.runtime_settings import get_s3_runtime_config

ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
ALLOWED_IMAGE_MIME_TYPES = {"image/png", "image/jpeg", "image/webp"}

# The document extensions S3 storage accepts. This was a fifth copy of the
# allow-list, and it rejected a format the document pipeline had already
# accepted -- an HTML file got "doc_intel must be one of: csv, doc, docx,
# json, md, pdf, sql, txt, xls, xlsx, yaml, yml" from the storage layer
# while the pipeline above it was ready to parse it.
#
# The list now derives from the same tuple the uploader, the citation
# formatter, the stripper and the ingest layer all use. The text/config
# formats it used to carry (.sql, .yaml, .yml) are still readable by
# Docling as plain text, and the shared tuple covers the document
# formats; the storage layer accepts the union so it never rejects a
# file the pipeline can handle.
from document_intelligence.file_types import DOCUMENT_UPLOAD_EXTENSIONS

ALLOWED_DOC_EXTENSIONS = set(DOCUMENT_UPLOAD_EXTENSIONS) | {
    ".sql",
    ".yaml",
    ".yml",
}


def validate_image_upload(upload: UploadFile, field_name: str) -> str:
    if not upload or not upload.filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field_name} file is missing",
        )

    ext = Path(upload.filename).suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field_name} must be one of: png, jpg, jpeg, webp",
        )

    if upload.content_type and not upload.content_type.lower().startswith("image/"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field_name} must be an image",
        )

    return ext


def _validate_doc_extension(filename: Optional[str], field_name: str) -> str:
    if not filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field_name} file is missing",
        )

    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_DOC_EXTENSIONS:
        allowed = ", ".join(e.lstrip(".") for e in sorted(ALLOWED_DOC_EXTENSIONS))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field_name} must be one of: {allowed}",
        )
    return ext


_s3_client_instance = None
_s3_client_signature = None


def _get_s3_client():
    global _s3_client_instance, _s3_client_signature
    runtime_config = get_s3_runtime_config()
    config_signature = (
        runtime_config["bucket_name"],
        runtime_config["region"],
        runtime_config["access_key_id"],
        runtime_config["secret_access_key"],
    )
    if _s3_client_instance is not None and _s3_client_signature == config_signature:
        return _s3_client_instance

    if not runtime_config["bucket_name"] or not runtime_config["region"]:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="S3 storage is not configured. Missing AWS_BUCKET_NAME or AWS_REGION.",
        )

    session_kwargs = {}
    if runtime_config["access_key_id"] and runtime_config["secret_access_key"]:
        session_kwargs.update(
            {
                "aws_access_key_id": runtime_config["access_key_id"],
                "aws_secret_access_key": runtime_config["secret_access_key"],
            }
        )

    session = boto3.session.Session(
        region_name=runtime_config["region"], **session_kwargs
    )
    _s3_client_instance = session.client(
        "s3", config=Config(s3={"addressing_style": "virtual"})
    )
    _s3_client_signature = config_signature
    return _s3_client_instance


async def upload_company_image_to_s3(
    company_code: str,
    kind: str,
    upload: UploadFile,
) -> str:
    """
    Upload a company image (logo/avatar/og) to S3 and return its public URL.
    """
    ext = validate_image_upload(upload, kind)
    timestamp = int(time.time())

    # Key pattern: [prefix/]companies/<company_code>/<kind>_<timestamp>.<ext>
    key_parts = ["companies", company_code, f"{kind}_{timestamp}{ext}"]
    key = "/".join(part.strip("/") for part in key_parts)
    runtime_config = get_s3_runtime_config()
    if runtime_config["assets_prefix"]:
        key = "/".join(
            [str(runtime_config["assets_prefix"]).strip("/")]
            + [p for p in key_parts if p.strip("/")]
        )

    data = await upload.read()

    content_type = upload.content_type or "application/octet-stream"

    try:
        s3_client = _get_s3_client()
        s3_client.put_object(
            Bucket=runtime_config["bucket_name"],
            Key=key,
            Body=data,
            ContentType=content_type,
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to upload image to storage: {e}",
        )

    # Build a public URL using the virtual-hosted–style URL
    url = f"https://{runtime_config['bucket_name']}.s3.{runtime_config['region']}.amazonaws.com/{key}"
    return url


async def upload_company_base64_image_to_s3(
    company_code: str,
    kind: str,
    image_data: str,
) -> str:
    """
    Upload a base64 data URL image to S3 and return its public URL.
    """
    if not image_data or not image_data.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{kind} image data is missing",
        )

    raw = image_data.strip()
    if not raw.startswith("data:image/") or ";base64," not in raw:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{kind} must be a base64 data URL (e.g. data:image/png;base64,...)",
        )

    header, encoded_data = raw.split(",", 1)
    mime_type = header.split(";")[0].replace("data:", "").lower()
    if mime_type not in ALLOWED_IMAGE_MIME_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{kind} must be png, jpeg, or webp",
        )

    extension_map = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
    }
    ext = extension_map[mime_type]
    timestamp = time.time_ns()
    key_parts = ["companies", company_code, f"{kind}_{timestamp}{ext}"]
    key = "/".join(part.strip("/") for part in key_parts)

    runtime_config = get_s3_runtime_config()
    if runtime_config["assets_prefix"]:
        key = "/".join(
            [str(runtime_config["assets_prefix"]).strip("/")]
            + [p for p in key_parts if p.strip("/")]
        )

    try:
        binary_data = base64.b64decode(encoded_data, validate=True)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{kind} contains invalid base64 image data",
        )

    try:
        s3_client = _get_s3_client()
        s3_client.put_object(
            Bucket=runtime_config["bucket_name"],
            Key=key,
            Body=binary_data,
            ContentType=mime_type,
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to upload image to storage: {e}",
        )

    return f"https://{runtime_config['bucket_name']}.s3.{runtime_config['region']}.amazonaws.com/{key}"


async def upload_company_document_to_s3(
    company_code: str,
    kind: str,
    upload: UploadFile,
) -> str:
    """
    Backward-compatible wrapper returning URL only.
    """
    url, _ = await upload_company_document_to_s3_with_key(company_code, kind, upload)
    return url


async def upload_company_document_to_s3_with_key(
    company_code: str,
    kind: str,
    upload: UploadFile,
) -> tuple[str, str]:
    """
    Upload a company document (PDF/DOC/XLS, etc.) to S3 and return its public URL.
    """
    ext = _validate_doc_extension(upload.filename, kind)
    timestamp = time.time_ns()
    safe_stem = Path(upload.filename or "document").stem[:100].replace(" ", "_")
    safe_stem = (
        "".join(ch for ch in safe_stem if ch.isalnum() or ch in ("_", "-"))
        or "document"
    )

    # Key pattern: [prefix/]companies/<company_code>/docs/<kind>_<name>_<timestamp>.<ext>
    key_parts = [
        "companies",
        company_code,
        "docs",
        f"{kind}_{safe_stem}_{timestamp}{ext}",
    ]
    key = "/".join(part.strip("/") for part in key_parts)
    runtime_config = get_s3_runtime_config()
    if runtime_config["assets_prefix"]:
        key = "/".join(
            [str(runtime_config["assets_prefix"]).strip("/")]
            + [p for p in key_parts if p.strip("/")]
        )

    data = await upload.read()

    content_type = upload.content_type or "application/octet-stream"

    try:
        s3_client = _get_s3_client()
        s3_client.put_object(
            Bucket=runtime_config["bucket_name"],
            Key=key,
            Body=data,
            ContentType=content_type,
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to upload document to storage: {e}",
        )

    url = f"https://{runtime_config['bucket_name']}.s3.{runtime_config['region']}.amazonaws.com/{key}"
    return url, key


def extract_s3_key_from_url(file_url: str) -> str:
    parsed = urlparse(file_url)
    return unquote(parsed.path.lstrip("/"))


async def download_company_document_from_s3(file_key: str) -> bytes:
    """Fetch a previously uploaded document's raw bytes by its S3 key.

    Used by background workers (e.g. onboarding ingestion) that receive only the
    S3 key from the tracking row, not the original UploadFile.
    """
    runtime_config = get_s3_runtime_config()
    s3_client = _get_s3_client()
    try:
        response = s3_client.get_object(
            Bucket=runtime_config["bucket_name"],
            Key=file_key,
        )
        return response["Body"].read()
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to download document from storage: {e}",
        )


async def delete_company_document_from_s3(file_key: str) -> None:
    if not file_key:
        return
    try:
        runtime_config = get_s3_runtime_config()
        s3_client = _get_s3_client()
        s3_client.delete_object(
            Bucket=runtime_config["bucket_name"],
            Key=file_key,
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to delete document from storage: {e}",
        )
