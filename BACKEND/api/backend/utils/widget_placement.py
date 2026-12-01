"""
Widget placement utilities: AI-assisted + algorithmic fallback.
"""
import json
import logging
import math
from dataclasses import dataclass

logger = logging.getLogger(__name__)

_WIDGET_DEFAULT_SIZES: dict[str, tuple[int, int]] = {
    "metric": (3, 2),
    "kpi": (3, 2),
    "number": (3, 2),
    "pie": (4, 4),
    "donut": (4, 4),
    "table": (12, 4),
    "bar": (6, 4),
    "line": (6, 4),
    "area": (6, 4),
    "scatter": (6, 4),
    "heatmap": (6, 4),
}

_WIDGET_MIN_SIZES: dict[str, tuple[int, int]] = {
    "metric": (2, 2),
    "kpi": (2, 2),
    "number": (2, 2),
    "pie": (3, 3),
    "donut": (3, 3),
    "table": (8, 3),
    "bar": (4, 3),
    "line": (4, 3),
    "area": (4, 3),
    "scatter": (4, 3),
    "heatmap": (4, 3),
}

_WIDGET_MAX_HEIGHTS: dict[str, int] = {
    "metric": 3,
    "kpi": 3,
    "number": 3,
    "pie": 5,
    "donut": 5,
    "table": 6,
    "bar": 6,
    "line": 6,
    "area": 6,
    "scatter": 6,
    "heatmap": 6,
}


@dataclass
class _WidgetRect:
    position_x: float
    position_y: float
    width: float
    height: float
    title: str = ""
    widget_type: str = ""


def _to_rects(widgets: list) -> list[_WidgetRect]:
    """Normalise DB ORM objects or canvas_layout dicts into _WidgetRect."""
    rects = []
    for w in widgets:
        if isinstance(w, dict):
            rects.append(_WidgetRect(
                position_x=float(w.get("x", 0)),
                position_y=float(w.get("y", 0)),
                width=float(w.get("w", 6)),
                height=float(w.get("h", 4)),
                title=w.get("title", ""),
                widget_type=w.get("type", ""),
            ))
        else:
            rects.append(_WidgetRect(
                position_x=float(w.position_x or 0),
                position_y=float(w.position_y or 0),
                width=float(w.width or 6),
                height=float(w.height or 4),
                title=getattr(w, "title", "") or "",
                widget_type=getattr(w, "widget_type", "") or "",
            ))
    return rects


def _check_overlap(
    x: int, y: int, w: int, h: int, rects: list[_WidgetRect], grid_cols: int = 12
) -> bool:
    if x < 0 or y < 0 or x + w > grid_cols:
        return True

    new_x1 = float(x)
    new_y1 = float(y)
    new_x2 = float(x + w)
    new_y2 = float(y + h)

    for r in rects:
        rx = float(r.position_x)
        ry = float(r.position_y)
        rw = float(r.width)
        rh = float(r.height)
        if new_x1 < rx + rw and new_x2 > rx and new_y1 < ry + rh and new_y2 > ry:
            return True
    return False


def _first_fit_placement(
    rects: list[_WidgetRect], w: int, h: int, grid_cols: int = 12
) -> tuple[int, int]:
    """Topmost-leftmost cell where a w×h widget fits without overlap."""
    max_y = max((int(math.ceil(r.position_y + r.height)) for r in rects), default=0)
    for row in range(max_y + 1):
        for col in range(grid_cols - w + 1):
            if not _check_overlap(col, row, w, h, rects, grid_cols):
                return col, row
    return 0, max_y


def _max_height_for_width(
    x: int,
    y: int,
    width: int,
    rects: list[_WidgetRect],
    grid_cols: int,
    max_height: int,
) -> int:
    """Maximum contiguous height that fits for a fixed width at (x, y)."""
    if width <= 0:
        return 0
    for candidate_h in range(max_height, 0, -1):
        if not _check_overlap(x, y, width, candidate_h, rects, grid_cols):
            return candidate_h
    return 0


def _best_size_for_position(
    x: int,
    y: int,
    min_w: int,
    min_h: int,
    max_w: int,
    max_h: int,
    rects: list[_WidgetRect],
    grid_cols: int,
) -> tuple[int, int]:
    """
    Pick the largest practical widget size for a fixed position.
    Prefer larger area and then wider charts for readability.
    """
    safe_min_w = max(1, min(min_w, max_w))
    safe_min_h = max(1, min(min_h, max_h))
    safe_max_w = max(safe_min_w, min(max_w, grid_cols - x))
    safe_max_h = max(safe_min_h, max_h)

    best_w = safe_min_w
    best_h = safe_min_h
    best_area = best_w * best_h

    for candidate_w in range(safe_max_w, safe_min_w - 1, -1):
        candidate_h = _max_height_for_width(
            x=x,
            y=y,
            width=candidate_w,
            rects=rects,
            grid_cols=grid_cols,
            max_height=safe_max_h,
        )
        if candidate_h < safe_min_h:
            continue

        area = candidate_w * candidate_h
        if area > best_area or (area == best_area and candidate_w > best_w):
            best_w = candidate_w
            best_h = candidate_h
            best_area = area

    if _check_overlap(x, y, best_w, best_h, rects, grid_cols):
        # Last-chance scan from compact to larger sizes to guarantee non-overlap.
        for candidate_w in range(safe_min_w, safe_max_w + 1):
            for candidate_h in range(safe_min_h, safe_max_h + 1):
                if not _check_overlap(x, y, candidate_w, candidate_h, rects, grid_cols):
                    return candidate_w, candidate_h
        return 0, 0
    return best_w, best_h


async def suggest_widget_placement(
    existing_widgets: list,
    chart_type: str,
    title: str = "",
    canvas_layout: dict | None = None,
    data_point_count: int | None = None,
    grid_cols: int = 12,
) -> dict:
    """
    Ask the LLM where to place a new widget on the dashboard grid.
    Falls back to algorithmic first-fit if the LLM fails or returns invalid coords.
    Returns {x, y, w, h}.
    """
    from services.llm_provider import get_llm_lite

    normalized_chart_type = (chart_type or "bar").lower()
    default_w, default_h = _WIDGET_DEFAULT_SIZES.get(normalized_chart_type, (6, 4))
    compact_min_w, compact_min_h = _WIDGET_MIN_SIZES.get(normalized_chart_type, (4, 3))
    max_w = grid_cols
    max_h = _WIDGET_MAX_HEIGHTS.get(normalized_chart_type, 6)

    # Build a unified list of rects — canvas_layout takes priority when provided
    if canvas_layout and canvas_layout.get("widgets"):
        grid_cols = canvas_layout.get("grid_cols", grid_cols)
        rects = _to_rects(canvas_layout["widgets"])
    else:
        rects = _to_rects(existing_widgets)

    if not rects:
        solo_w = min(max_w, grid_cols)
        solo_h = max_h
        return {"x": 0, "y": 0, "w": solo_w, "h": solo_h}

    occupied_desc = "\n".join(
        f"  - \"{r.title or 'widget'}\" ({r.widget_type or 'chart'}): "
        f"x={int(r.position_x)}, y={int(r.position_y)}, w={int(r.width)}, h={int(r.height)}"
        for r in rects
    )

    widget_label = f'"{title}" ({chart_type})' if title else f'"{chart_type}" chart'
    data_hint = (
        f"The chart has approximately {data_point_count} data points."
        if isinstance(data_point_count, int) and data_point_count >= 0
        else "Data point count is unknown."
    )

    prompt = f"""You are a dashboard layout assistant.

Grid: {grid_cols} columns wide. Row numbers increase downward (row 0 is the top).
The new widget is {widget_label} and should be approximately {default_w} columns wide and {default_h} rows tall.
The preferred size range is width {default_w}-{max_w} and height {default_h}-{max_h}.
{data_hint}

Existing widgets (do NOT move or overlap them):
{occupied_desc}

Rules:
1. The new widget MUST NOT overlap any existing widget.
2. x + w must be <= {grid_cols}.
3. Fill available gaps in the existing layout before adding rows at the bottom.
4. Place the widget near semantically related content when possible (e.g. group sales charts together).
5. Consider visual balance — avoid clustering everything on one side.
6. Expand to the largest available nearby gap up to the preferred max range; avoid tiny widgets when more gap space is available.
7. Use data density to pick size: more data points should generally use larger width/height; fewer points can stay compact.

Respond with ONLY a JSON object, no explanation:
{{"x": <int>, "y": <int>, "w": <int>, "h": <int>}}"""

    logger.info(
        "[PLACEMENT] LLM placement request: chart_type=%s title=%r default=%sx%s existing=%d grid_cols=%d",
        chart_type, title, default_w, default_h, len(rects), grid_cols,
    )

    try:
        response = await get_llm_lite().ainvoke(prompt)
        raw = (response.content if hasattr(response, "content") else str(response)).strip()
        logger.debug("[PLACEMENT] LLM raw response: %s", raw)
        start, end = raw.find("{"), raw.rfind("}")
        if start != -1 and end != -1:
            placement = json.loads(raw[start:end + 1])
            x = int(placement.get("x", 0))
            y = int(placement.get("y", 0))
            w = int(placement.get("w", default_w))
            h = int(placement.get("h", default_h))
            if not _check_overlap(x, y, w, h, rects, grid_cols):
                best_w, best_h = _best_size_for_position(
                    x=x,
                    y=y,
                    min_w=compact_min_w,
                    min_h=compact_min_h,
                    max_w=max_w,
                    max_h=max_h,
                    rects=rects,
                    grid_cols=grid_cols,
                )
                if best_w <= 0 or best_h <= 0:
                    best_w, best_h = w, h
                logger.info(
                    "[PLACEMENT] LLM accepted: x=%d y=%d w=%d h=%d (expanded_to=%dx%d)",
                    x, y, w, h, best_w, best_h,
                )
                return {"x": x, "y": y, "w": best_w, "h": best_h}
            logger.warning("[PLACEMENT] LLM placement failed overlap check — using fallback")
    except Exception as e:
        logger.warning("[PLACEMENT] LLM call failed (%s) — using fallback", e)

    preferred_x, preferred_y = _first_fit_placement(rects, default_w, default_h, grid_cols)
    compact_x, compact_y = _first_fit_placement(rects, compact_min_w, compact_min_h, grid_cols)

    # If a compact slot exists higher in the grid, prefer it over pushing down.
    if compact_y < preferred_y:
        x, y = compact_x, compact_y
        min_w, min_h = compact_min_w, compact_min_h
    else:
        x, y = preferred_x, preferred_y
        min_w, min_h = default_w, default_h

    best_w, best_h = _best_size_for_position(
        x=x,
        y=y,
        min_w=min_w,
        min_h=min_h,
        max_w=max_w,
        max_h=max_h,
        rects=rects,
        grid_cols=grid_cols,
    )
    if best_w <= 0 or best_h <= 0:
        best_w, best_h = min_w, min_h
    logger.info(
        "[PLACEMENT] Fallback first-fit: x=%d y=%d w=%d h=%d (mode=%s)",
        x, y, best_w, best_h, "compact-gap" if compact_y < preferred_y else "preferred",
    )
    return {"x": x, "y": y, "w": best_w, "h": best_h}
