"""Document text extraction — a thin dispatch adapter over existing parsers.

No new parsing logic lives here; each extension is routed to the parser already
used elsewhere in the codebase (services/vector_db.py, services/csv_to_markdown.py).
"""
import csv
import io
import logging
from typing import List

import openpyxl

from services.csv_to_markdown import csv_bytes_to_markdown
from services.vector_db import extract_docx, extract_pdf, process_structured_schema

logger = logging.getLogger(__name__)


def _extract_txt_or_md(content: bytes) -> str:
    return content.decode("utf-8", errors="ignore")


def _extract_xlsx(content: bytes, filename: str) -> str:
    workbook = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
    sections: List[str] = []
    for sheet in workbook.worksheets:
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        for row in sheet.iter_rows(values_only=True):
            writer.writerow(["" if cell is None else cell for cell in row])
        sheet_csv = buffer.getvalue().encode("utf-8")
        sections.append(csv_bytes_to_markdown(sheet_csv, f"{filename}#{sheet.title}"))
    return "\n\n".join(sections)


def _extract_structured(content: bytes) -> str:
    chunks = process_structured_schema(content)
    return "\n\n".join(chunk["text"] for chunk in chunks if chunk.get("text"))


_DISPATCH = {
    "pdf": lambda content, filename: extract_pdf(content),
    "docx": lambda content, filename: extract_docx(content),
    "csv": lambda content, filename: csv_bytes_to_markdown(content, filename),
    "txt": lambda content, filename: _extract_txt_or_md(content),
    "md": lambda content, filename: _extract_txt_or_md(content),
    "xlsx": _extract_xlsx,
    "yaml": lambda content, filename: _extract_structured(content),
    "yml": lambda content, filename: _extract_structured(content),
    "json": lambda content, filename: _extract_structured(content),
}


def extract_document(filename: str, content: bytes) -> str:
    """Dispatch to the appropriate existing parser by file extension.

    Raises ValueError for unsupported extensions so callers can surface a clear
    error to the admin rather than silently skipping the file.
    """
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    handler = _DISPATCH.get(extension)
    if handler is None:
        raise ValueError(f"Unsupported document type for onboarding: '{filename}'")
    return handler(content, filename)
