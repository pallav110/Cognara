"""Noise detection and quality multipliers for academic PDF chunks."""
from __future__ import annotations

import re
from typing import Optional

_PAD_EOS_RE = re.compile(r"<\s*(?:pad|eos)\s*>", re.I)
_FIGURE_HEADING_RE = re.compile(
    r"\b(attention\s+visualizations?|figure\s+\d+)\b",
    re.I,
)
_BROAD_QUERY_RE = re.compile(
    r"\b(what|why|how|introduce|architecture|overview|describe|explain)\b",
    re.I,
)
_STRUCTURAL_RE = re.compile(
    r"\b(abstract|introduction|conclusion|why\s+self[- ]attention|"
    r"encoder\s+and\s+decoder|model\s+architecture)\b",
    re.I,
)
_CONFIG_QUERY_RE = re.compile(
    r"\b(how\s+many|how\s+much|what\s+is|what\s+are|number\s+of|"
    r"base\s+model|configuration|hyperparameters?|d[_\s-]*model|"
    r"layers?|heads?)\b",
    re.I,
)
_CONFIG_EVIDENCE_RE = re.compile(
    r"\b(model\s+architecture|base\s+model|configuration|hyperparameters?|"
    r"encoder|decoder|layers?|heads?|d[_\s-]*model|n\s*=\s*\d+|"
    r"\d+\s+(?:identical\s+)?layers?)\b",
    re.I,
)
_ENCODER_LAYER_QUERY_RE = re.compile(r"\bencoder\s+layers?\b", re.I)
_ENCODER_LAYER_EVIDENCE_RE = re.compile(
    r"\bencoder\b.*\b(?:n\s*=\s*\d+|\d+\s+layers?|layers?)\b|"
    r"\b(?:n\s*=\s*\d+|\d+\s+layers?|layers?)\b.*\bencoder\b",
    re.I | re.S,
)
_SINGLE_TOKEN_LINE_RE = re.compile(r"^\S+$")


def _line_stats(text: str) -> tuple[int, int, int]:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return 0, 0, 0
    single = sum(1 for ln in lines if _SINGLE_TOKEN_LINE_RE.match(ln))
    pads = len(_PAD_EOS_RE.findall(text or ""))
    return len(lines), single, pads


def figure_noise_ratio(text: str, *, heading_text: str = "") -> float:
    """0.0 = clean prose; 1.0 = almost certainly figure/OCR token grid."""
    lines, single_line, pads = _line_stats(text or "")
    if pads >= 4:
        return 1.0
    score = 0.0
    if _FIGURE_HEADING_RE.search(heading_text or ""):
        score += 0.55
    if lines > 0 and single_line / lines >= 0.45:
        score += 0.35
    if pads:
        score += min(0.5, pads * 0.12)
    stripped = re.sub(r"\s+", " ", (text or "").strip())
    half = len(stripped) // 2
    if half > 40 and stripped[:half] == stripped[half : half * 2]:
        score += 0.25
    return min(1.0, score)


def is_noisy_index_chunk(text: str, *, heading_text: str = "") -> bool:
    """Exclude from BM25 index when overwhelmingly figure/token garbage."""
    return figure_noise_ratio(text, heading_text=heading_text) >= 0.75


def chunk_quality_multiplier(
    text: str,
    *,
    heading_text: str = "",
    query: str = "",
    page_start: Optional[int] = None,
    is_figure: bool = False,
) -> float:
    """Rerank/evidence multiplier. Down-rank noise; boost structural prose.

    A figure chunk (a caption plus a model-written description of the
    picture) is exempt from the noise penalty. The noise heuristics exist to
    drop OCR token grids that happen to sit under a "Figure N" heading --
    but a real figure description is prose that names the diagram, and when
    someone asks to *see* a diagram it is the most relevant passage in the
    document. Applying the penalty to it meant the description could never
    out-rank the surrounding paragraph.
    """
    if is_figure:
        return 1.35

    noise = figure_noise_ratio(text, heading_text=heading_text)
    mult = max(0.08, 1.0 - noise * 0.92)
    if query and _BROAD_QUERY_RE.search(query):
        blob = f"{heading_text}\n{text}"
        if _STRUCTURAL_RE.search(blob):
            mult *= 1.75
        if _FIGURE_HEADING_RE.search(heading_text or ""):
            mult *= 0.2
        if page_start is not None and page_start <= 2:
            mult *= 1.25
        if re.search(r"\babout\b", query, re.I) and not _STRUCTURAL_RE.search(blob):
            stripped = re.sub(r"\s+", " ", (text or "").strip())
            if len(stripped) < 120 and not re.search(
                r"\b(we|this paper|propose|present|introduce)\b", blob, re.I
            ):
                mult *= 0.35
    if query and _CONFIG_QUERY_RE.search(query):
        blob = f"{heading_text}\n{text}"
        if _CONFIG_EVIDENCE_RE.search(blob):
            mult *= 1.8
        if _ENCODER_LAYER_QUERY_RE.search(query) and _ENCODER_LAYER_EVIDENCE_RE.search(blob):
            mult *= 2.0
    return mult
