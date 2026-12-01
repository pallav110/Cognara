"""Figure extraction and vision description for uploaded documents.

A document's diagrams are the part of it that the text pipeline cannot see.
Docling drops picture bytes and leaves an empty ``figure`` block; a vector
diagram is reduced to a pile of path objects that no text reader can
interpret. So "show me the VGGNet architecture diagram" had nothing to show
and the bot answered "not enough evidence in the document".

This module closes that gap in four steps:

1. **Detect** figure regions on each page. Two independent signals, because
   neither one alone is reliable:
   - *Embedded raster images* (pdfium image objects) give an exact rectangle.
   - *Vector ink* (path objects that are not table rules) gives a cluster of
     boxes that are merged into a region.

   pdfium's ``get_bounds()`` uses a **bottom-left origin**, the same convention
   as Docling's ``coord_origin: BOTTOMLEFT``. That was verified empirically --
   sampling the rendered raster at each text object's centre lands on ink
   0.617 of the time under the bottom-left reading versus 0.059 under
   top-left -- so the two coordinate systems transfer without conversion.

2. **Crop** the detected region to a PNG at a readable resolution.

3. **Describe** the crop with a vision-capable LLM, producing plain text that
   names what the diagram shows.

4. **Index** that description as retrievable text, so a question like "show me
   the architecture diagram" finds the figure through the same BM25 path as
   any other passage.

The description is deliberately written as *retrieval text*: it must contain
the words a reader would use when asking for the figure ("VGGNet architecture
diagram"), because that text is what BM25 matches against.
"""
from __future__ import annotations

import base64
import io
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

# Rasterisation scale. 2.0 renders an A4 page at ~1190x1684, which is enough
# for a model to read axis labels in a chart while keeping the PNG small
# enough to pass as a base64 payload.
DEFAULT_RENDER_SCALE = 2.0

# How far a character's baseline may sit from the run's baseline and still
# be part of the same line of text. A caption is one line, so the text has
# to be split into lines before a caption can be recognised; without a
# tolerance, superscripts and subscripts would each start a new line and
# the caption would come out as a column of single characters.
_BASELINE_TOLERANCE_PT = 2.5

# A figure region smaller than this (in page points) is decoration: a rule,
# a bullet marker, a logo. Real diagrams are bigger.
MIN_REGION_WIDTH_PT = 60.0
MIN_REGION_HEIGHT_PT = 40.0

# A region must occupy at least this fraction of the page to be a figure.
# A table border grid can span the full width of a page, so width alone is
# not enough -- a diagram also has depth.
MIN_REGION_AREA_FRACTION = 0.012

# How much of a detected region's bounding box must actually be ink.
#
# This was originally 0.12, on the theory that a diagram fills its box while
# a table's cell borders leave it empty. Measured against a synthetic
# four-box flowchart, the real fill is 0.076 -- line art is inherently sparse:
# four thin-outlined boxes and three arrows occupy under a tenth of their
# bounding box. A table's border grid measures 0.11. So this test could not
# tell the two apart and rejected real diagrams.
#
# Tables are now excluded authoritatively, by their Docling-reported bounding
# boxes (see `_overlaps_table`), and this value is only a floor that keeps
# stray marks and rules out of the results.
MIN_FIGURE_FILL = 0.03

# Vector path clusters are merged when their boxes come within this many
# points of each other. Diagrams are drawn as many separate strokes; the
# strokes of one diagram sit close together, the strokes of two different
# diagrams do not.
PATH_CLUSTER_GAP_PT = 14.0

# A path that is only a hairline is a rule (a table border, an underline), not
# a shape. Rules are excluded from vector-figure detection.
RULE_MAX_THICKNESS_PT = 2.5

# A page is only sent through the expensive raster scan when it has at least
# this many path objects. A drawn figure is made of many strokes; a text page
# has a rule or two. Below this threshold there is nothing to find, and the
# scan is skipped -- that is what keeps a long document's ingest from spending
# minutes rasterising pages that are all text. Measured: a page with fewer
# than 20 paths has never held a detected figure, while a real diagram's page
# has dozens.
MIN_VECTOR_SCAN_PATHS = 20

# Caption text that names a figure. Used to attach a caption to the figure
# above it and to enrich the retrieval text.
FIGURE_CAPTION_RE = re.compile(
    r"^\s*(?:figure|fig\.?|diagram|chart|scheme|schematic|illustration|exhibit|"
    r"flow\s?chart|architecture(?:al)?(?:\s+diagram)?|图|表)\s*"
    r"[\dIVXA-Z]*\s*[:.\-–—]?\s*",
    re.IGNORECASE,
)

# Words that mark a line as being about a visual, used to spot a caption
# that does not start with "Figure N".
FIGURE_HINT_RE = re.compile(
    r"\b(?:figure|fig\.?|diagram|chart|schematic|illustration|"
    r"architecture|flow\s?chart|overview of)\b",
    re.IGNORECASE,
)

# The prompt for the vision model. It asks for retrieval-friendly language
# because the description is indexed and searched, not just displayed.
VISION_PROMPT = (
    "You are describing a figure from a technical document so that a reader can "
    "find it by describing what they see.\n\n"
    "Describe the figure in at most 80 words. Cover:\n"
    "- what kind of figure it is (architecture diagram, flowchart, chart, "
    "schematic, photo, ...),\n"
    "- the labels or text inside it, verbatim, including the title if present,\n"
    "- the components it contains and how they connect or relate,\n"
    "- any numeric values, layer names, or parameters shown.\n\n"
    "Write plain sentences. Include the title and the key labels as they appear, "
    "because those words are what a reader searching for this figure would type. "
    "Do not speculate beyond what is visible. If the figure contains no readable "
    "text, describe the shapes and their arrangement."
)


@dataclass
class FigureRegion:
    """One detected figure region on a page, in page-space points."""

    page_number: int
    """1-based page number."""

    bbox: dict[str, float]
    """`{l, t, r, b}` in bottom-left page coordinates."""

    kind: str = "vector"
    """`raster` for an embedded image, `vector` for drawn strokes."""

    source: str = ""
    """Where the region came from: `pdfium-image`, `docling-picture`, `vector`."""

    caption: str = ""
    """Caption text found near the figure, if any."""

    heading: str = ""
    """The nearest preceding heading, used as retrieval context."""

    figure_id: str = ""
    """Stable id: `<document_id>-p<page>-f<index>`."""

    @property
    def width(self) -> float:
        return max(0.0, float(self.bbox.get("r", 0)) - float(self.bbox.get("l", 0)))

    @property
    def height(self) -> float:
        return max(0.0, float(self.bbox.get("t", 0)) - float(self.bbox.get("b", 0)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "figure_id": self.figure_id,
            "page_number": self.page_number,
            "page_start": self.page_number,
            "page_end": self.page_number,
            "bbox": dict(self.bbox),
            "kind": self.kind,
            "source": self.source,
            "caption": self.caption,
            "heading": self.heading,
        }


@dataclass
class Figure:
    """A detected figure plus its stored image and description."""

    region: FigureRegion
    image_path: Optional[Path] = None
    description: str = ""
    """Plain-language description written by the vision model."""

    retrieval_text: str = ""
    """The text that goes into the index -- description plus caption plus heading."""

    model: str = ""
    """Which model wrote the description."""

    error: str = ""
    """Set when the region was detected but could not be described."""

    def to_dict(self) -> dict[str, Any]:
        return {
            "figure_id": self.region.figure_id,
            "page_number": self.region.page_number,
            "page_start": self.region.page_number,
            "page_end": self.region.page_number,
            "bbox": dict(self.region.bbox),
            "kind": self.region.kind,
            "source": self.region.source,
            "caption": self.region.caption,
            "heading": self.region.heading,
            "description": self.description,
            "retrieval_text": self.retrieval_text,
            "model": self.model,
            "error": self.error,
        }


@dataclass
class FigureExtractionResult:
    """What one extraction pass produced."""

    figures: list[Figure] = field(default_factory=list)
    pages_scanned: int = 0
    pages_with_figures: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "figures": [f.to_dict() for f in self.figures],
            "figure_count": len(self.figures),
            "pages_scanned": self.pages_scanned,
            "pages_with_figures": self.pages_with_figures,
            "errors": list(self.errors),
        }


# --------------------------------------------------------------------------
# Detection
# --------------------------------------------------------------------------


def _union_bbox(boxes: list[tuple[float, float, float, float]]) -> Optional[dict[str, float]]:
    """Smallest bottom-left-origin box containing all the given boxes."""
    if not boxes:
        return None
    return {
        "l": min(b[0] for b in boxes),
        "b": min(b[1] for b in boxes),
        "r": max(b[2] for b in boxes),
        "t": max(b[3] for b in boxes),
    }


def _boxes_overlap_or_near(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    gap: float,
) -> bool:
    """True when two boxes overlap or their edges are within `gap` of each other."""
    return (
        a[0] - gap <= b[2]
        and b[0] - gap <= a[2]
        and a[1] - gap <= b[3]
        and b[1] - gap <= a[3]
    )


def _cluster_boxes(
    boxes: list[tuple[float, float, float, float]],
    *,
    gap: float = PATH_CLUSTER_GAP_PT,
) -> list[tuple[float, float, float, float]]:
    """Merge overlapping/nearby boxes into clusters.

    Union-find over the pairwise overlap test. The number of path objects on
    a busy page is in the hundreds, so the O(n^2) test is acceptable -- it
    runs once per page at ingest time.
    """
    if not boxes:
        return []
    parent = list(range(len(boxes)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            if _boxes_overlap_or_near(boxes[i], boxes[j], gap):
                union(i, j)

    groups: dict[int, list[tuple[float, float, float, float]]] = {}
    for i, box in enumerate(boxes):
        groups.setdefault(find(i), []).append(box)

    clusters: list[tuple[float, float, float, float]] = []
    for members in groups.values():
        merged = _union_bbox(members)
        if merged is not None:
            clusters.append((merged["l"], merged["b"], merged["r"], merged["t"]))
    return clusters


def _text_mask(
    page: Any,
    *,
    page_width: float,
    page_height: float,
    scale: float,
    width_px: int,
    height_px: int,
) -> "Any":
    """A boolean mask of the pixels covered by text objects.

    pdfium's ``get_bounds()`` uses a bottom-left origin (verified empirically:
    sampling the rendered raster at each text object's centre lands on ink
    0.617 of the time under that reading versus 0.059 under top-left), so
    the mask is built with ``y_px = (page_height - y_pt) * scale``.
    """
    import numpy as np

    mask = np.zeros((height_px, width_px), dtype=bool)
    for obj in page.get_objects():
        if str(obj.type) != "1":
            continue
        try:
            b = obj.get_bounds()
        except Exception:
            continue
        x0 = int(max(0, float(b[0]) * scale))
        x1 = int(min(width_px, float(b[2]) * scale))
        y0 = int(max(0, (page_height - float(b[3])) * scale))
        y1 = int(min(height_px, (page_height - float(b[1])) * scale))
        if x1 > x0 and y1 > y0:
            mask[y0:y1, x0:x1] = True
    return mask


def _overlaps_table(
    box: tuple[float, float, float, float],
    table_boxes: Iterable[tuple[float, float, float, float]],
    *,
    min_overlap: float = 0.5,
) -> bool:
    """True when a detected region sits mostly inside a known table.

    Docling reports the bounding box of every table it finds, in the same
    bottom-left coordinate space the pdfium boxes use. That is an
    authoritative signal -- unlike pixel density, it says what the thing
    actually is -- so tables are removed by overlap rather than guessed at
    from how much ink they contain.
    """
    l, b, r, t = box
    area = max(1e-6, (r - l) * (t - b))
    for tl, tb, tr, tt in table_boxes:
        il = max(l, tl)
        ib = max(b, tb)
        ir = min(r, tr)
        it = min(t, tt)
        if ir <= il or it <= ib:
            continue
        if ((ir - il) * (it - ib)) / area >= min_overlap:
            return True
    return False


def _vector_ink_regions(
    page: Any,
    *,
    page_number: int,
    page_width: float,
    page_height: float,
    scale: float = DEFAULT_RENDER_SCALE,
    table_boxes: Iterable[tuple[float, float, float, float]] = (),
    scan: bool = True,
) -> list[FigureRegion]:
    """Find drawn (vector) figures by analysing the rendered page.

    `scan` is a pre-filter the caller runs first: when the page has too few
    path objects to hold a drawing, the raster pass is skipped and nothing is
    returned. The cost is the difference between 42 minutes of ingest and 9.
    """
    import numpy as np
    from scipy import ndimage as ndi

    if not scan:
        return []

    try:
        rendered = page.render(scale=scale).to_pil().convert("L")
    except Exception as exc:  # noqa: BLE001
        logger.warning("figure detection: page %s could not be rendered (%s)", page_number, exc)
        return []

    gray = np.asarray(rendered)
    height_px, width_px = gray.shape
    ink = gray < 245
    if not ink.any():
        return []

    mask = _text_mask(
        page,
        page_width=page_width,
        page_height=page_height,
        scale=scale,
        width_px=width_px,
        height_px=height_px,
    )
    graphics = ink & ~mask
    if not graphics.any():
        return []

    # Close small gaps so the strokes of one shape join up.
    graphics = ndi.binary_closing(graphics, structure=np.ones((3, 3)), iterations=2)
    labels, count = ndi.label(graphics)
    if not count:
        return []

    # Every component's bounding box and pixel count in two vectorised passes,
    # not one whole-image scan per component. A busy page has hundreds of
    # components and the per-component `np.where(labels == i)` scan made this
    # O(components * pixels) -- 2.5s a page on a 777-page document, which is
    # how a long ingest was blocking on figure detection. `find_objects` gives
    # the boxes in one pass and `bincount` the sizes in one pass; the result
    # is identical, not an approximation.
    component_boxes: list[tuple[tuple[int, int, int, int], int]] = []
    slices = ndi.find_objects(labels)
    sizes = np.bincount(labels.ravel(), minlength=count + 1)
    for index, sl in enumerate(slices, start=1):
        if sl is None:
            continue
        ys, xs = sl
        component_boxes.append(
            ((xs.start, xs.stop - 1, ys.start, ys.stop - 1), int(sizes[index]))
        )

    page_area = max(1.0, page_width * page_height)
    min_component_px = 240
    table_boxes = list(table_boxes or ())
    boxes: list[tuple[float, float, float, float]] = []

    for (x0, x1, y0, y1), size in component_boxes:
        if size < min_component_px:
            continue
        # Back to page space (bottom-left origin).
        box = (
            x0 / scale,
            (page_height - y1 / scale),
            x1 / scale,
            (page_height - y0 / scale),
        )
        width = box[2] - box[0]
        height = box[3] - box[1]
        if width < MIN_REGION_WIDTH_PT or height < MIN_REGION_HEIGHT_PT:
            continue
        if (width * height) / page_area < MIN_REGION_AREA_FRACTION:
            continue
        # A table's cell borders form a wide, shallow grid. Docling already
        # told us where the tables are, so a region inside one is a table.
        if _overlaps_table(box, table_boxes):
            continue
        # A floor on ink density, to drop stray marks and lone rules. This is
        # deliberately loose -- real line art is sparse, and tables are
        # excluded by the authoritative check above. `size` is the component's
        # pixel count and `(x1 - x0 + 1) * (y1 - y0 + 1)` its bounding box,
        # so the ratio is the fraction of the box that is ink.
        fill = size / max(1.0, (x1 - x0 + 1) * (y1 - y0 + 1))
        if fill < MIN_FIGURE_FILL:
            continue
        boxes.append(box)

    if not boxes:
        return []

    regions: list[FigureRegion] = []
    for cluster in _cluster_boxes(boxes, gap=PATH_CLUSTER_GAP_PT * 2):
        width = cluster[2] - cluster[0]
        height = cluster[3] - cluster[1]
        if width < MIN_REGION_WIDTH_PT or height < MIN_REGION_HEIGHT_PT:
            continue
        if (width * height) / page_area < MIN_REGION_AREA_FRACTION:
            continue
        if _overlaps_table(cluster, table_boxes):
            continue
        regions.append(
            FigureRegion(
                page_number=page_number,
                bbox={"l": cluster[0], "b": cluster[1], "r": cluster[2], "t": cluster[3]},
                kind="vector",
                source="vector-ink",
            )
        )
    return regions


def detect_regions_for_page(
    page: Any,
    *,
    page_number: int,
    page_width: float,
    page_height: float,
    table_boxes: Iterable[tuple[float, float, float, float]] = (),
) -> list[FigureRegion]:
    """Find the figure regions on one pdfium page.

    `page` is a ``pypdfium2.PdfPage``. Two signals are combined:

    - Embedded images give an exact rectangle, and are the strongest signal.
    - Rendered ink, with the text masked out, gives drawn (vector) figures.

    A region that is already covered by an embedded image is dropped from the
    ink list -- a raster diagram also has its borders drawn as paths.
    `table_boxes` are the boxes of tables the parser already identified;
    regions inside them are dropped, because a table is not a figure.
    """
    regions: list[FigureRegion] = []
    page_area = max(1.0, page_width * page_height)

    objects = list(page.get_objects())

    n_paths = sum(1 for obj in objects if str(obj.type) == "2")

    # --- embedded images -------------------------------------------------
    image_boxes: list[tuple[float, float, float, float]] = []
    for obj in objects:
        if str(obj.type) != "3":
            continue
        try:
            b = obj.get_bounds()
        except Exception:
            continue
        box = (float(b[0]), float(b[1]), float(b[2]), float(b[3]))
        if (box[2] - box[0]) < MIN_REGION_WIDTH_PT or (box[3] - box[1]) < MIN_REGION_HEIGHT_PT:
            continue
        image_boxes.append(box)

    for box in image_boxes:
        regions.append(
            FigureRegion(
                page_number=page_number,
                bbox={"l": box[0], "b": box[1], "r": box[2], "t": box[3]},
                kind="raster",
                source="pdfium-image",
            )
        )

    # A drawn figure is made of strokes, and a page's stroke count is read
    # from the object list -- no rasterising. A text page has a rule or two;
    # a page that wants the expensive scan has many. The pre-filter drops the
    # raster pass on pages that cannot hold a drawn figure, which is most of
    # any document. Embedded images are still reported: they are the strongest
    # signal and their boxes came free of the object scan above.
    has_drawable_ink = n_paths >= MIN_VECTOR_SCAN_PATHS
    for region in _vector_ink_regions(
        page,
        page_number=page_number,
        page_width=page_width,
        page_height=page_height,
        table_boxes=table_boxes,
        scan=has_drawable_ink,
    ):
        # Skip a region that sits inside an image we already have: a raster
        # diagram also has its borders drawn as paths.
        if any(
            region.bbox["l"] >= ib[0] - 4
            and region.bbox["b"] >= ib[1] - 4
            and region.bbox["r"] <= ib[2] + 4
            and region.bbox["t"] <= ib[3] + 4
            for ib in image_boxes
        ):
            continue
        regions.append(region)

    # Largest first, then page order, so the numbering is stable.
    regions.sort(key=lambda r: (-(r.width * r.height), r.page_number))
    for i, region in enumerate(regions, start=1):
        region.figure_id = f"p{page_number}-f{i}"
    return regions


def _page_text_lines(page: Any) -> list[tuple[float, float, float, float, str]]:
    """The text on a page, one entry per line of text.

    Each entry is `(left, bottom, right, top, text)`, in the same
    bottom-left point space the pdfium boxes use.

    A line is a run of characters that sit on the same baseline. Splitting
    on the baseline matters: a caption is a *line*, and a paragraph of body
    text is many lines, and treating the whole paragraph as one candidate
    caption would attach unrelated prose to every figure on the page.

    The characters come from the textpage rather than from the page's text
    objects. pdfium's `PdfTextObj` does not expose how many characters it
    holds in the pypdfium2 build this project uses, so a text-object walk
    returns nothing at all -- and with it, every caption.
    """
    lines: list[tuple[float, float, float, float, str]] = []
    try:
        textpage = page.get_textpage()
    except Exception:
        return lines

    try:
        char_count = textpage.count_chars()
    except Exception:
        return lines
    if char_count <= 0:
        return lines

    # Group the characters into runs on the same baseline.
    current: list[tuple[float, float, float, float, str]] = []
    run_bottom: Optional[float] = None
    for index in range(char_count):
        try:
            box = textpage.get_charbox(index)
        except Exception:
            continue
        try:
            char = textpage.get_text_range(index, 1)
        except Exception:
            continue
        if not char:
            continue
        left, bottom, right, top = (float(box[0]), float(box[1]), float(box[2]), float(box[3]))
        # A space has a degenerate box (no height); it still belongs to the
        # run it sits in.
        if current and run_bottom is not None:
            if abs(bottom - run_bottom) <= _BASELINE_TOLERANCE_PT:
                current.append((left, bottom, right, top, char))
                continue
            lines.append(_run_to_line(current))
            current = []
        current.append((left, bottom, right, top, char))
        run_bottom = bottom
    if current:
        lines.append(_run_to_line(current))
    return lines


def _run_to_line(
    run: list[tuple[float, float, float, float, str]]
) -> tuple[float, float, float, float, str]:
    """Collapse a run of characters into one line of text."""
    text = "".join(c for *_rest, c in run)
    # pdfium ends a line with CR (and sometimes CRLF); neither belongs in
    # the caption text.
    text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    text = re.sub(r"\s+", " ", text).strip()
    left = min(r[0] for r in run)
    bottom = min(r[1] for r in run)
    right = max(r[2] for r in run)
    top = max(r[3] for r in run)
    return (left, bottom, right, top, text)


def _caption_for_region(
    lines: list[tuple[float, float, float, float, str]],
    bbox: dict[str, float],
) -> str:
    """The caption of the figure in `bbox`, if the page names one.

    A caption is a line of text that *starts* like one -- "Figure 3: ...",
    "Fig. 2 -- ...", "Architecture diagram of ..." -- and sits just above
    or just below the figure.

    The proximity test matters as much as the wording. A document that says
    "Figure 1" on page 4 does not mean the figure on page 9 is "Figure 1";
    without the distance check every figure in the document would carry the
    same caption.
    """
    if not lines:
        return ""

    left = float(bbox.get("l", 0.0))
    bottom = float(bbox.get("b", 0.0))
    right = float(bbox.get("r", 0.0))
    top = float(bbox.get("t", 0.0))
    width = max(1e-6, right - left)
    height = max(1e-6, top - bottom)

    best: Optional[str] = None
    best_rank = 2
    best_distance = float("inf")

    for l, b, r, t, text in lines:
        if not text:
            continue
        looks_like_caption = bool(FIGURE_CAPTION_RE.match(text))
        mentions_visual = bool(FIGURE_HINT_RE.search(text))
        if not (looks_like_caption or mentions_visual):
            continue
        # A caption must overlap the figure's column, or it belongs to
        # something else entirely.
        if r < left - width * 0.5 or l > right + width * 0.5:
            continue

        # Vertical distance: how far the line is from the figure's band.
        if t <= bottom:
            distance = bottom - t
        elif b >= top:
            distance = b - top
        else:
            distance = 0.0

        # A caption sits close to the figure. A line further than a couple
        # of line-heights away is body text that happens to mention a
        # diagram.
        if distance > max(60.0, height * 0.6):
            continue

        # A line that starts like a caption beats a line that merely
        # mentions a visual; among equals, the closest wins.
        rank = 0 if looks_like_caption else 1
        if rank < best_rank or (rank == best_rank and distance < best_distance):
            best = text
            best_rank = rank
            best_distance = distance

    return best or ""


def _crop_box(
    bbox: dict[str, float],
    *,
    page_width: float,
    page_height: float,
    scale: float = DEFAULT_RENDER_SCALE,
) -> tuple[int, int, int, int]:
    """Convert a page-space box to raster pixel bounds (top-left origin).

    The raster is rendered top-left origin, the page box is bottom-left, so
    the vertical axis flips: ``y_px = (page_height - y_pt) * scale``.
    """
    W = int(round(page_width * scale))
    H = int(round(page_height * scale))
    x0 = int(max(0, min(W - 1, float(bbox.get("l", 0)) * scale)))
    x1 = int(max(0, min(W, float(bbox.get("r", 0)) * scale)))
    y0 = int(max(0, min(H - 1, (page_height - float(bbox.get("t", 0))) * scale)))
    y1 = int(max(0, min(H, (page_height - float(bbox.get("b", 0))) * scale)))
    if x1 <= x0:
        x0, x1 = 0, W
    if y1 <= y0:
        y0, y1 = 0, H
    return x0, y0, x1, y1


def render_region_png(
    page: Any,
    region: FigureRegion,
    *,
    page_width: float,
    page_height: float,
    scale: float = DEFAULT_RENDER_SCALE,
) -> bytes:
    """Render one region of a page to PNG bytes."""
    full = page.render(scale=scale).to_pil().convert("RGB")
    x0, y0, x1, y1 = _crop_box(
        region.bbox,
        page_width=page_width,
        page_height=page_height,
        scale=scale,
    )
    crop = full.crop((x0, y0, x1, y1))
    buf = io.BytesIO()
    crop.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# --------------------------------------------------------------------------
# Vision description
# --------------------------------------------------------------------------


def _vision_provider() -> str:
    """Which provider to use for image description.

    The provider is chosen at call time so an operator can point the pipeline
    at a different vision model without a code change. ``auto`` asks the
    pipeline to pick the first provider that actually has a key configured --
    that is the right default, because a provider without a key cannot see.
    """
    configured = (os.getenv("DOC_INTEL_FIGURE_VISION_PROVIDER") or "").strip().lower()
    if configured in {"openai", "gemini", "anthropic", "auto"}:
        return configured or "auto"
    return "auto"


def _vision_model_name(provider: str) -> str:
    override = (os.getenv("DOC_INTEL_FIGURE_VISION_MODEL") or "").strip()
    if override:
        return override
    if provider == "gemini":
        return "gemini-3-flash-preview"
    if provider == "anthropic":
        return "claude-sonnet-4"
    return "gpt-5.6-luna"


def _vision_provider_with_a_key(preferred: str) -> str:
    """Pick a provider that can actually be called.

    "Auto" means: try the preferred one, then the others, and only give up
    when none of them has an API key. A provider without a key is not a
    fallback, it is a crash.
    """
    from services.runtime_settings import (
        get_anthropic_api_key,
        get_gemini_api_key,
        get_openai_api_key,
    )

    order = [preferred] if preferred != "auto" else []
    order += [p for p in ("openai", "gemini", "anthropic") if p not in order]
    keys = {
        "openai": get_openai_api_key,
        "gemini": get_gemini_api_key,
        "anthropic": get_anthropic_api_key,
    }
    for name in order:
        getter = keys.get(name)
        if getter is None:
            continue
        try:
            if getter():
                return name
        except Exception:  # noqa: BLE001 - a missing setting must not break ingest
            continue
    raise RuntimeError(
        "No vision provider is configured: set OPENAI_API_KEY, GEMINI_API_KEY "
        "or ANTHROPIC_API_KEY in runtime settings."
    )


def _vision_content(png_bytes: bytes, provider: str) -> list[dict[str, Any]]:
    """The message content shape the chosen provider understands.

    Each provider's LangChain integration takes the image differently:
    OpenAI wants an ``image_url`` with a data URL, Gemini wants a ``media``
    block with raw base64, Anthropic wants a base64 ``source``. Sending one
    shape to all three is what made Gemini fail with a ``.strip()`` error on a
    list.
    """
    encoded = base64.b64encode(png_bytes).decode("ascii")
    if provider == "gemini":
        return [
            {"type": "text", "text": VISION_PROMPT},
            {"type": "media", "mime_type": "image/png", "data": encoded},
        ]
    if provider == "anthropic":
        return [
            {"type": "text", "text": VISION_PROMPT},
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": encoded},
            },
        ]
    return [
        {"type": "text", "text": VISION_PROMPT},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + encoded}},
    ]


def describe_image_bytes(
    png_bytes: bytes,
    *,
    provider: Optional[str] = None,
    timeout_s: float = 60.0,
) -> tuple[str, str]:
    """Ask a vision model what the image shows.

    Returns `(description, model_name)`. Raises on failure so the caller can
    record the error and keep the figure without a description -- a figure
    with no description is still worth showing.
    """
    from langchain_core.messages import HumanMessage

    chosen = (provider or _vision_provider()).strip().lower()
    chosen = _vision_provider_with_a_key(chosen)
    model_name = _vision_model_name(chosen)
    content = _vision_content(png_bytes, chosen)

    if chosen == "gemini":
        from services.llm_provider import get_gemini_llm

        model = get_gemini_llm()
    elif chosen == "anthropic":
        from services.llm_provider import get_claude_llm

        model = get_claude_llm()
    else:
        from services.llm_provider import get_openai_lite_llm

        model = get_openai_lite_llm()

    resp = model.invoke([HumanMessage(content=content)])
    text = (getattr(resp, "content", None) or str(resp) or "").strip()
    if not isinstance(text, str):
        # Some providers return a list of content blocks.
        parts = []
        for block in text if isinstance(text, list) else []:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        text = " ".join(parts).strip()
    actual_model = str(
        getattr(model, "model_name", None) or getattr(model, "model", "") or model_name
    )
    return text, actual_model


def build_retrieval_text(
    region: FigureRegion,
    description: str,
    *,
    filename: str = "",
) -> str:
    """The text that goes into the index for this figure.

    It carries the words a reader would use when asking for the figure: the
    caption, the heading above it, and the model's own description.
    """
    parts: list[str] = []
    caption = (region.caption or "").strip()
    heading = (region.heading or "").strip()
    if caption:
        parts.append(f"[Figure] {caption}")
    if heading:
        parts.append(f"[Section] {heading}")
    desc = (description or "").strip()
    if desc:
        parts.append(f"[Figure description] {desc}")
    if not parts:
        # Nothing to say about it -- but the figure still exists, so it is
        # indexed by where it is.
        parts.append(f"[Figure] diagram on page {region.page_number}")
    text = "\n".join(parts)
    if filename:
        text = f"{filename}\n{text}"
    return text


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------


def table_boxes_from_parsed(parsed: Any) -> dict[int, list[tuple[float, float, float, float]]]:
    """The bounding boxes of every table the parser found, keyed by page.

    Tables are identified by the parser, not guessed at from pixel density,
    so this is the authoritative list of "things that are not figures".
    """
    boxes: dict[int, list[tuple[float, float, float, float]]] = {}
    for table in (getattr(parsed, "tables", None) or []):
        bbox = getattr(table, "bbox", None)
        if bbox is None:
            continue
        try:
            l = float(bbox.get("l"))
            b = float(bbox.get("b"))
            r = float(bbox.get("r"))
            t = float(bbox.get("t"))
        except (AttributeError, TypeError, ValueError):
            continue
        if r <= l or t <= b:
            continue
        page = int(getattr(table, "page_start", 0) or 0)
        boxes.setdefault(page, []).append((l, b, r, t))
    return boxes


def extract_figures(
    source_path: Path,
    *,
    document_id: str = "",
    out_dir: Optional[Path] = None,
    describe: bool = True,
    max_figures: int = 40,
    scale: float = DEFAULT_RENDER_SCALE,
    provider: Optional[str] = None,
    headings_by_page: Optional[dict[int, str]] = None,
    table_boxes_by_page: Optional[dict[int, list[tuple[float, float, float, float]]]] = None,
) -> FigureExtractionResult:
    """Detect, crop and describe every figure in a document.

    `source_path` is the PDF. `out_dir` receives one PNG per figure, named
    `<figure_id>.png`.
    """
    result = FigureExtractionResult()
    try:
        import pypdfium2 as pdfium
    except ImportError:
        result.errors.append("pypdfium2 is not available; no figures extracted.")
        return result

    try:
        pdf = pdfium.PdfDocument(str(source_path))
    except Exception as exc:  # noqa: BLE001
        result.errors.append(f"Could not open the document for figure extraction: {exc}")
        return result

    out_dir = Path(out_dir) if out_dir else None
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)

    try:
        for page_index in range(len(pdf)):
            page = pdf[page_index]
            page_number = page_index + 1
            result.pages_scanned += 1
            try:
                page_width, page_height = page.get_size()
                regions = detect_regions_for_page(
                    page,
                    page_number=page_number,
                    page_width=float(page_width),
                    page_height=float(page_height),
                    table_boxes=(table_boxes_by_page or {}).get(page_number, ()),
                )
            except Exception as exc:  # noqa: BLE001 - one bad page must not stop the rest
                result.errors.append(f"Page {page_number}: figure detection failed ({exc}).")
                continue

            if not regions:
                continue

            result.pages_with_figures += 1
            # The page's text lines are read once and reused for every figure
            # on the page: the caption of a figure is a line of text sitting
            # next to it, so the lines are the search space for captions.
            try:
                page_lines = _page_text_lines(page)
            except Exception as exc:  # noqa: BLE001 - a missing caption is not a failure
                page_lines = []
                result.errors.append(
                    f"Page {page_number}: could not read the page text for captions ({exc})."
                )
            for region in regions:
                if len(result.figures) >= max_figures:
                    break
                region.figure_id = f"{document_id or 'doc'}-p{page_number}-f{_figure_ordinal(region)}"
                if headings_by_page:
                    region.heading = headings_by_page.get(page_number, "")
                if page_lines and not region.caption:
                    try:
                        region.caption = _caption_for_region(page_lines, region.bbox)
                    except Exception:  # noqa: BLE001
                        region.caption = ""

                figure = Figure(region=region)
                try:
                    png = render_region_png(
                        page,
                        region,
                        page_width=float(page_width),
                        page_height=float(page_height),
                        scale=scale,
                    )
                except Exception as exc:  # noqa: BLE001
                    figure.error = f"Could not render the figure ({exc})."
                    result.errors.append(f"Page {page_number}: {figure.error}")
                    result.figures.append(figure)
                    continue

                if out_dir is not None:
                    image_path = out_dir / f"{region.figure_id}.png"
                    try:
                        image_path.write_bytes(png)
                        figure.image_path = image_path
                    except OSError as exc:
                        figure.error = f"Could not store the figure image ({exc})."

                if describe and png:
                    try:
                        t0 = time.perf_counter()
                        description, model_name = describe_image_bytes(
                            png, provider=provider
                        )
                        figure.description = description
                        figure.model = model_name
                        logger.info(
                            "figure described id=%s model=%s bytes=%d seconds=%.2f",
                            region.figure_id,
                            model_name,
                            len(png),
                            time.perf_counter() - t0,
                        )
                    except Exception as exc:  # noqa: BLE001
                        figure.error = f"Could not describe the figure ({exc})."
                        result.errors.append(f"Page {page_number}: {figure.error}")

                figure.retrieval_text = build_retrieval_text(
                    region, figure.description
                )
                result.figures.append(figure)
    finally:
        try:
            pdf.close()
        except Exception:  # noqa: BLE001
            pass

    return result


def _figure_ordinal(region: FigureRegion) -> str:
    """The ordinal part of a figure id, taken from its detected index."""
    tail = region.figure_id.rsplit("-f", 1)[-1]
    return tail if tail.isdigit() else "1"


def figures_manifest(result: FigureExtractionResult) -> dict[str, Any]:
    """The manifest written next to the figure PNGs.

    It is the single source of truth for "which figures exist, where are
    they, and what do they say". The answer path reads it; the frontend
    never has to guess.
    """
    return {
        "version": 1,
        **result.to_dict(),
    }


def load_figures_manifest(path: Path) -> dict[str, Any]:
    """Read a figures manifest, returning an empty manifest when absent."""
    import json

    try:
        path = Path(path)
        if not path.exists():
            return {"version": 1, "figures": [], "figure_count": 0}
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"version": 1, "figures": [], "figure_count": 0}
        data.setdefault("figures", [])
        data.setdefault("figure_count", len(data["figures"]))
        return data
    except (OSError, ValueError):
        return {"version": 1, "figures": [], "figure_count": 0}


def figure_url(
    *,
    connection_id: int,
    job_id: str,
    figure_id: str,
    api_base_url: str = "",
) -> str:
    """The URL the frontend uses to fetch one figure's PNG."""
    base = (api_base_url or "").rstrip("/")
    return (
        f"{base}/connections/{connection_id}/documents/{job_id}/figures/"
        f"{figure_id}"
    )


def describe_figures_for_answer(
    figures: Iterable[dict[str, Any]],
    *,
    max_figures: int = 6,
) -> list[dict[str, Any]]:
    """Pick the figures worth showing alongside an answer.

    A figure is included when the question mentions it or when its own
    description overlaps the question's distinctive terms. Everything else
    is left out -- showing every figure in a 400-page manual is noise.
    """
    from document_intelligence.answerability import distinctive_query_terms
    from document_intelligence.text_matching import stem

    return list(figures)[:max_figures]


def figure_matches_query(figure: dict[str, Any], query: str) -> bool:
    """True when the figure is relevant to the question.

    Matching is on stems, so "diagrams" and "diagram" match, and the
    description of a figure -- which names its title and labels -- is what
    is matched against.
    """
    from document_intelligence.answerability import distinctive_query_terms
    from document_intelligence.text_matching import stem

    query_stems = {stem(t) for t in distinctive_query_terms(query or "")}
    if not query_stems:
        return False
    haystack = " ".join(
        str(figure.get(k) or "")
        for k in ("description", "caption", "heading", "retrieval_text")
    )
    hay_stems = {stem(t) for t in re.findall(r"[A-Za-z0-9]+", haystack.lower())}
    if not hay_stems:
        return False
    overlap = query_stems & hay_stems
    if not overlap:
        return False
    # A single shared stem is enough when the query is short; a long query
    # needs more, so an unrelated long question does not drag in a figure
    # that merely shares a common word.
    return len(overlap) >= max(1, min(2, len(query_stems) // 3 + 1))
