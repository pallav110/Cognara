from __future__ import annotations

import hashlib
import mimetypes
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

import requests

from services.file_ingestion.models import FileAccessKind, FileFormat, FileHandle, FileSource


def normalize_gsheet_csv_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url:
        raise ValueError("Google Sheet URL is required.")
    parsed = urlparse(url)
    if "docs.google.com" in parsed.netloc and "/spreadsheets/d/" in parsed.path:
        path_parts = [part for part in parsed.path.split("/") if part]
        try:
            sheet_id = path_parts[path_parts.index("d") + 1]
        except (ValueError, IndexError):
            raise ValueError("Invalid Google Sheet URL format.") from None
        gid = (parse_qs(parsed.query or "").get("gid") or ["0"])[0]
        return f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}"
    return url


def _hash_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _detect_file_format(path: Path, explicit: Optional[FileFormat]) -> FileFormat:
    if explicit is not None:
        return explicit
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return FileFormat.CSV
    if suffix == ".xlsx":
        return FileFormat.XLSX
    raise ValueError("Unsupported file type. Only .csv and .xlsx are allowed.")


def _build_handle(
    *,
    source: FileSource,
    path: Path,
    format_hint: Optional[FileFormat],
    cleanup_callback=None,
) -> FileHandle:
    file_format = _detect_file_format(path, format_hint)
    stat = path.stat()
    content_type = mimetypes.guess_type(path.name)[0]
    return FileHandle(
        source=source,
        local_path=path,
        file_format=file_format,
        file_name=path.name,
        content_type=content_type,
        size_bytes=int(stat.st_size),
        fingerprint=_hash_file(path),
        fetched_at=datetime.now(timezone.utc),
        cleanup_callback=cleanup_callback,
    )


class LocalFileConnector:
    def fetch(self, source: FileSource) -> FileHandle:
        path = Path(source.locator).expanduser().resolve()
        if not path.exists() or not path.is_file():
            raise FileNotFoundError(f"File not found: {path}")
        return _build_handle(
            source=source,
            path=path,
            format_hint=source.format_hint,
        )


class RemoteFileConnector:
    def fetch(self, source: FileSource) -> FileHandle:
        url = source.locator
        response = requests.get(url, timeout=30, stream=True)
        response.raise_for_status()
        response.raw.decode_content = True

        suffix = Path(urlparse(url).path).suffix or (
            ".csv" if source.format_hint == FileFormat.CSV else ".xlsx"
        )
        tmp_dir = Path(tempfile.mkdtemp(prefix="spxbiai-file-fetch-"))
        tmp_path = tmp_dir / f"source{suffix}"
        with tmp_path.open("wb") as handle:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    handle.write(chunk)

        return _build_handle(
            source=source,
            path=tmp_path,
            format_hint=source.format_hint,
            cleanup_callback=lambda: shutil.rmtree(tmp_dir, ignore_errors=True),
        )


def build_file_source_from_connection(connection) -> FileSource:
    conn_type = str(getattr(connection, "type", "") or "").lower()
    locator = str(getattr(connection, "host", "") or getattr(connection, "database", "") or "").strip()
    if not locator:
        raise ValueError("File source locator is missing.")

    if conn_type == "gsheet":
        return FileSource(
            connection_id=int(getattr(connection, "id")),
            user_id=getattr(connection, "user_id", None),
            locator=normalize_gsheet_csv_url(locator),
            access_kind=FileAccessKind.GSHEET,
            format_hint=FileFormat.CSV,
            source_name=Path(urlparse(locator).path).name or "google_sheet.csv",
            connection_name=getattr(connection, "connection_name", None),
        )

    access_kind = (
        FileAccessKind.HTTP_URL
        if str(locator).lower().startswith(("http://", "https://"))
        else FileAccessKind.LOCAL_PATH
    )
    format_hint: Optional[FileFormat] = None
    suffix = Path(urlparse(locator).path).suffix.lower()
    if suffix == ".csv":
        format_hint = FileFormat.CSV
    elif suffix == ".xlsx":
        format_hint = FileFormat.XLSX

    return FileSource(
        connection_id=int(getattr(connection, "id")),
        user_id=getattr(connection, "user_id", None),
        locator=locator,
        access_kind=access_kind,
        format_hint=format_hint,
        source_name=Path(urlparse(locator).path).name or Path(locator).name,
        connection_name=getattr(connection, "connection_name", None),
    )


def fetch_file_handle(source: FileSource) -> FileHandle:
    if source.access_kind == FileAccessKind.LOCAL_PATH:
        return LocalFileConnector().fetch(source)
    if source.access_kind in {FileAccessKind.HTTP_URL, FileAccessKind.GSHEET}:
        return RemoteFileConnector().fetch(source)
    raise ValueError(f"Unsupported file access kind: {source.access_kind}")
