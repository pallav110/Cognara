"""Choosing which figures to show next to an answer.

A document can hold dozens of figures. Showing all of them would bury the
answer; showing none of them is what made "show me the architecture
diagram" produce no diagram at all.

The rule here is deliberately conservative: a figure is shown when the
question is *about* pictures, or when a figure's own description overlaps
the question's distinctive terms. Everything else is left out.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# How many figures may accompany one answer.
MAX_FIGURES_PER_ANSWER = 4

# A question that asks to see something visual.
_SHOW_REQUEST_RE = re.compile(
    r"\b(?:show|display|draw|render|see|view|find|give|get|want|"
    r"illustrate|diagramm?\w*|figure|figures|chart|charts|graph|graphs|"
    r"picture|pictures|image|images|photo|screenshot|sketch|diagramme|"
    r"layout|architecture\s+diagram|flow\s?chart|schematic)\b",
    re.IGNORECASE,
)

# A typo'd "diagram" is common ("diagras", "diagramm"). This is a spelling
# guard for the *word* itself, not a parser: it only rescues the token that
# means a picture, and never decides what the answer is.
_DIAGRAM_TYPO_RE = re.compile(
    r"\b(?:diag+ram?s?|diagramm?s?|digram\w*|diagrm\w*|diagrammes)\b",
    re.IGNORECASE,
)

# Terms that mean "a picture", used when the question is short and the
# only visual word in it is a misspelling.
_VISUAL_NOUNS = {
    "diagram",
    "diagrams",
    "figure",
    "figures",
    "chart",
    "charts",
    "graph",
    "graphs",
    "image",
    "images",
    "picture",
    "pictures",
    "photo",
    "photos",
    "sketch",
    "schematic",
    "schematics",
    "flowchart",
    "flowcharts",
    "architecture",
}


def asks_for_a_figure(query: str) -> bool:
    """True when the question is asking to be shown a picture."""
    text = (query or "").strip()
    if not text:
        return False
    if _SHOW_REQUEST_RE.search(text):
        return True
    # A misspelling of "diagram" still means a picture.
    if _DIAGRAM_TYPO_RE.search(text):
        return True
    return False


def _stem_set(text: str) -> set[str]:
    from document_intelligence.text_matching import stem

    return {stem(t) for t in re.findall(r"[a-z0-9]+", (text or "").lower())}


def _query_terms(query: str) -> set[str]:
    from document_intelligence.answerability import distinctive_query_terms

    return _stem_set(" ".join(distinctive_query_terms(query or "")))


def _figure_text(figure: dict[str, Any]) -> str:
    return " ".join(
        str(figure.get(key) or "")
        for key in ("caption", "heading", "description", "retrieval_text")
    )


def figure_matches_query(figure: dict[str, Any], query: str) -> bool:
    """True when a figure is relevant to the question.

    Matching is on stems, so "diagrams" and "diagram" match, and the
    description of a figure -- which names its title and labels -- is what
    is matched against.
    """
    query_stems = _query_terms(query)
    if not query_stems:
        return False
    hay_stems = _stem_set(_figure_text(figure))
    if not hay_stems:
        return False
    overlap = query_stems & hay_stems
    if not overlap:
        return False
    # A single shared stem is enough for a short question; a long one needs
    # more, so an unrelated long question does not drag in a figure that
    # merely shares a common word.
    return len(overlap) >= max(1, min(2, len(query_stems) // 3 + 1))


def no_figures_reply(query: str, *, filename: str = "") -> str:
    """What to say when the reader asked for a picture the document has none of.

    "Not enough evidence in the document to answer" is the wrong sentence for
    this case. The document was not searched and found wanting -- it was
    checked for pictures and has none. Saying so is honest, and it tells the
    reader what they can actually do next.
    """
    where = f" in {filename}" if filename else ""
    return (
        f"This document{where} contains no diagrams, figures or images, "
        "so there is nothing to show. It is made up of text and tables only — "
        "ask me a question about its contents and I will answer from the passages."
    )


def load_figures_for_job(job: Any) -> list[dict[str, Any]]:
    """The figures stored for one ingest job, from its manifest."""
    from document_intelligence import ingest as doc_ingest
    from document_intelligence.figures import load_figures_manifest

    company_code = str(getattr(job, "company_code", "") or "")
    job_id = str(getattr(job, "id", "") or "")
    attempt = int(getattr(job, "attempt", 0) or 0)
    try:
        manifest_path = doc_ingest.resolve_contained(
            company_code, job_id, f"a{attempt}", "figures.json"
        )
    except Exception as exc:  # noqa: BLE001 - a document with no figures is normal
        logger.debug("figure manifest unavailable for job %s: %s", job_id, exc)
        return []
    manifest = load_figures_manifest(manifest_path)
    out: list[dict[str, Any]] = []
    for figure in manifest.get("figures") or []:
        if isinstance(figure, dict) and figure.get("figure_id"):
            out.append(figure)
    return out


def select_figures_for_answer(
    *,
    query: str,
    jobs: list[Any],
    hits: Optional[list[dict[str, Any]]] = None,
    max_figures: int = MAX_FIGURES_PER_ANSWER,
) -> list[dict[str, Any]]:
    """The figures worth showing with an answer.

    Two ways in:

    - The question asks to *see* something. Then the figures whose text
      overlaps the question's distinctive terms are shown -- and if none
      overlap, the document's figures are shown anyway, because the user
      asked for a picture and any picture beats none.
    - The question does not ask for a picture. Then only figures that a
      retrieved passage points at are shown, so an answer about a diagram
      still comes with the diagram.

    The returned records carry the URL the client fetches the PNG from.
    """
    if not jobs:
        return []

    selected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def add(figure: dict[str, Any], job: Any) -> None:
        figure_id = str(figure.get("figure_id") or "")
        if not figure_id or figure_id in seen_ids:
            return
        seen_ids.add(figure_id)
        connection_id = getattr(job, "connection_id", None)
        selected.append(
            {
                "figure_id": figure_id,
                "page_number": figure.get("page_number"),
                "page_start": figure.get("page_start") or figure.get("page_number"),
                "page_end": figure.get("page_end") or figure.get("page_number"),
                "kind": figure.get("kind") or "vector",
                "source": figure.get("source") or "",
                "caption": figure.get("caption") or "",
                "heading": figure.get("heading") or "",
                "description": figure.get("description") or "",
                "url": (
                    f"/connections/{int(connection_id)}/documents/{getattr(job, 'id', '')}"
                    f"/figures/{figure_id}"
                    if connection_id is not None
                    else ""
                ),
                "job_id": str(getattr(job, "id", "") or ""),
                "connection_id": int(connection_id) if connection_id is not None else None,
                "filename": getattr(job, "filename", None),
            }
        )

    wants_picture = asks_for_a_figure(query)
    query_stems = _query_terms(query)

    for job in jobs:
        figures = load_figures_for_job(job)
        if not figures:
            continue
        if wants_picture:
            matched = [
                f
                for f in figures
                if query_stems and (_stem_set(_figure_text(f)) & query_stems)
            ]
            if matched:
                for figure in matched:
                    add(figure, job)
            else:
                # The user asked to be shown a picture and this document has
                # some. Any of them beats none at all.
                for figure in figures:
                    add(figure, job)
        else:
            for figure in figures:
                if figure_matches_query(figure, query):
                    add(figure, job)

        if len(selected) >= max_figures:
            break

    return selected[:max_figures]
