"""
PDF generation service using ReportLab.
Generates dashboard PDFs with charts, tables, metrics, and AI insights.
"""
import os
import re
from io import BytesIO
from typing import Dict, List, Optional, Sequence, Tuple
import json
import asyncio
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from config.settings import DB_USER, DB_PASSWORD, DB_HOST, DB_PORT, DB_NAME
from models import (
    Dashboard,
    DashboardChatMessage,
    DashboardChatSession,
    DashboardWidget,
    ReportChatMessage,
    User,
)
from routers.insights import get_widget_insight_text
from services.email import send_dashboard_pdf_email, send_failure_notification
from reportlab.lib import colors
from reportlab.lib.units import inch
from reportlab.lib.pagesizes import letter
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, 
    CondPageBreak, PageBreak, KeepTogether, Image, Preformatted
)
from reportlab.graphics.shapes import Drawing, Line
from reportlab.graphics.widgets.markers import makeMarker
from reportlab.graphics.charts.barcharts import VerticalBarChart
from reportlab.graphics.charts.piecharts import Pie
from reportlab.graphics.charts.lineplots import LinePlot
from reportlab.graphics import renderPDF
from reportlab.pdfbase.pdfmetrics import stringWidth


def _sanitize_label(text: str) -> str:
    """Sanitize a chart label so ReportLab's built-in Helvetica can render it cleanly.

    Helvetica covers ISO-8859-1 printable characters only:
      0x20–0x7E  (printable ASCII)
      0xA0–0xFF  (printable extended Latin-1)

    The C1 control range 0x80–0x9F is used by Windows-1252 for symbols like
    bullets (0x95 = •) and em-dash (0x97 = —). These have no Helvetica glyph
    and render as filled black rectangles.  Unicode characters above U+00FF
    have the same problem.

    Strategy:
      1. Map common Unicode typographic characters to ASCII equivalents.
      2. Drop every remaining character outside the two printable ranges above.
    """
    _replacements = {
        '\u2022': '', '\u2023': '', '\u25cf': '', '\u25a0': '', '\u25aa': '',  # bullets / squares → drop
        '\u2013': '-', '\u2014': '-',                   # en/em dash
        '\u2018': "'", '\u2019': "'",                   # curly single quotes
        '\u201c': '"', '\u201d': '"',                   # curly double quotes
        '\u2026': '...',                                # ellipsis …
        '\u00ae': '(R)', '\u2122': '(TM)',              # ® ™
        '\u00a0': ' ',                                  # non-breaking space
    }
    for ch, replacement in _replacements.items():
        text = text.replace(ch, replacement)
    # Keep only printable ASCII (0x20–0x7E) and printable extended Latin-1 (0xA0–0xFF).
    # Drop C1 controls (0x80–0x9F) and all characters above U+00FF.
    return ''.join(
        c for c in text if (0x20 <= ord(c) <= 0x7E) or (0xA0 <= ord(c) <= 0xFF)
    ).strip()


def render_widget_content(
    widget: dict,
    styles,
    available_width: float,
    include_all_table_rows: bool = False,
    max_chart_items: Optional[int] = None,
    table_detail_anchor: Optional[str] = None,
) -> list:
    """
    Render a single widget's content (title + chart/metric/table).
    Returns a list of reportlab flowables.
    """
    widget_title = widget.get('title', 'Untitled Widget')
    chart_data = widget.get('chart_data', {}) or {}
    widget_type = widget.get('widget_type') or chart_data.get('type') or widget.get('chart_type', 'table')
    
    content = []
    
    # Widget title style
    widget_title_style = ParagraphStyle(
        'WidgetTitle',
        parent=styles['Heading2'],
        fontSize=12,
        textColor=colors.HexColor('#333333'),
        spaceAfter=8,
        spaceBefore=8,
        alignment=TA_LEFT
    )
    
    if not chart_data:
        content.append(Paragraph(widget_title, widget_title_style))
        return content
    
    def _build_internal_link(label: str, anchor: str) -> Paragraph:
        link_style = ParagraphStyle(
            "TableAppendixLink",
            parent=styles["Normal"],
            fontSize=8,
            textColor=colors.HexColor("#1a73e8"),
            alignment=TA_LEFT,
            spaceBefore=4,
            spaceAfter=0,
        )
        return Paragraph(f'<link href="#{anchor}">{label}</link>', link_style)

    # Handle different widget types
    if widget_type == 'metric':
        # Truncate long widget titles dynamically based on available width
        # Estimate available width in points (use available_width passed to function)
        title_font_size = 8
        title_font = 'Helvetica'
        
        if isinstance(widget_title, str):
            text_width = stringWidth(widget_title, title_font, title_font_size)
            # Use available_width - 10 as buffer
            max_title_width = available_width - 10
            
            if text_width > max_title_width:
                 # Iteratively truncate
                 current_title = widget_title
                 while stringWidth(current_title + "..", title_font, title_font_size) > max_title_width and len(current_title) > 0:
                     current_title = current_title[:-1]
                 widget_title = current_title + ".."
        
        # Better title style for metrics - smaller and centered
        metric_title_style = ParagraphStyle(
            'MetricTitle',
            parent=styles['Normal'],
            fontSize=8,
            textColor=colors.HexColor('#5f6368'),
            spaceAfter=6,
            spaceBefore=0,
            alignment=TA_CENTER,
            fontName='Helvetica'
        )
        content.append(Paragraph(widget_title, metric_title_style))
        # Display metric value
        value = chart_data.get('value')
        
        if value is None:
            data = chart_data.get('data')
            y_key = chart_data.get('y_axis') or chart_data.get('x_axis')
            
            if isinstance(data, list) and data:
                first_row = data[0]
                if isinstance(first_row, dict):
                    if y_key and y_key in first_row:
                        value = first_row.get(y_key)
                    else:
                        for v in first_row.values():
                            if isinstance(v, (int, float)) or (isinstance(v, str) and v.replace('.', '', 1).isdigit()):
                                value = v
                                break
                elif isinstance(first_row, (int, float, str)):
                    value = first_row
            elif isinstance(data, dict):
                y_key = y_key or next(iter(data.keys()), None)
                if y_key:
                    value = data.get(y_key)
        
        if value is not None:
            # Format the value nicely
            try:
                if isinstance(value, str):
                    # Try to convert string to number for formatting
                    if value.replace('.', '', 1).replace('-', '', 1).isdigit():
                        numeric_value = float(value)
                    else:
                        numeric_value = None
                else:
                    numeric_value = float(value)
                
                # Format based on value type
                if numeric_value is not None:
                    # Check if it's a percentage (between 0-100 typically)
                    if 0 <= numeric_value <= 100 and numeric_value != int(numeric_value):
                        formatted_value = f"{numeric_value:.1f}%"
                    elif abs(numeric_value) >= 1000:
                        # Large numbers: add comma separators
                        formatted_value = f"{numeric_value:,.0f}" if numeric_value == int(numeric_value) else f"{numeric_value:,.2f}"
                    elif abs(numeric_value) < 1 and numeric_value != 0:
                        # Small decimals: show more precision
                        formatted_value = f"{numeric_value:.4f}".rstrip('0').rstrip('.')
                    else:
                        # Regular numbers: show 1-2 decimal places if needed
                        formatted_value = f"{numeric_value:.2f}".rstrip('0').rstrip('.') if numeric_value != int(numeric_value) else f"{int(numeric_value)}"
                else:
                    formatted_value = str(value)
            except (ValueError, TypeError):
                formatted_value = str(value)
            
            # Create a styled metric card with background
            metric_value_style = ParagraphStyle(
                'MetricValue',
                parent=styles['Normal'],
                fontSize=24,
                textColor=colors.HexColor('#1a73e8'),
                alignment=TA_CENTER,
                fontName='Helvetica-Bold',
                leading=28,
                spaceAfter=0
            )
            
            # Create a table to act as a card with background
            metric_card_data = [
                [Paragraph(formatted_value, metric_value_style)]
            ]
            
            metric_table = Table(metric_card_data, colWidths=[available_width])
            metric_table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f8f9fa')),
                ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('LEFTPADDING', (0, 0), (-1, -1), 10),
                ('RIGHTPADDING', (0, 0), (-1, -1), 10),
                ('TOPPADDING', (0, 0), (-1, -1), 15),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 15),
                ('GRID', (0, 0), (-1, -1), 1, colors.HexColor('#e0e0e0')),
                ('ROWBACKGROUNDS', (0, 0), (-1, -1), [colors.HexColor('#f8f9fa')]),
            ]))
            
            content.append(metric_table)
    
    elif widget_type == 'table':
        # Add title for table widgets
        content.append(Paragraph(widget_title, widget_title_style))
        table_data = _extract_table_data(widget)

        if len(table_data) > 0:
            if not include_all_table_rows:
                # Apply record limit: show a dashboard-style preview and link to the full table appendix.
                num_cols = len(table_data[0])
                header_row = table_data[0]
                data_rows = table_data[1:]

                max_records = 6
                display_rows = [header_row]
                display_rows.extend(data_rows[:max_records])

                if len(data_rows) > max_records:
                    notice_text = "Preview only in dashboard view"
                    notice_row = [notice_text] + [""] * (num_cols - 1)
                    display_rows.append(notice_row)

                table_data = display_rows

            content.extend(
                _build_table_flowables(
                    table_data,
                    styles,
                    available_width,
                    preview_mode=not include_all_table_rows,
                )
            )
            if table_detail_anchor and not include_all_table_rows:
                content.append(_build_internal_link("View complete table below", table_detail_anchor))
    
    elif widget_type == 'bar':
        # Add title for bar chart widgets
        content.append(Paragraph(widget_title, widget_title_style))
        raw_data = chart_data.get('data', []) or []
        x_key = chart_data.get('x_axis')
        y_key = chart_data.get('y_axis')
        
        x_axis = []
        y_axis = []
        
        if isinstance(raw_data, list) and raw_data and isinstance(raw_data[0], dict) and (x_key or y_key):
            for row in raw_data:
                if not isinstance(row, dict):
                    continue
                x_val = row.get(x_key) if x_key else None
                y_val = row.get(y_key) if y_key else None
                if x_val is not None and y_val is not None:
                    x_axis.append(str(x_val))
                    try:
                        y_axis.append(float(y_val))
                    except (TypeError, ValueError):
                        continue
        
        if not x_axis or not y_axis:
            if isinstance(raw_data, list) and raw_data:
                if isinstance(raw_data[0], dict):
                    x_axis = [str(item.get('x', item.get('label', item.get('name', '')))) for item in raw_data]
                    y_axis = [float(item.get('y', item.get('value', 0))) for item in raw_data]
                elif isinstance(raw_data[0], (list, tuple)):
                    x_axis = [str(item[0]) for item in raw_data]
                    y_axis = [float(item[1]) for item in raw_data]
        
        if x_axis and y_axis and len(x_axis) == len(y_axis):
            # Limit chart size to prevent it from being too large, but allow it to expand
            chart_width = available_width - 20  
            chart_height = min(300, chart_width * 0.75)  
            drawing = Drawing(chart_width, chart_height)
            chart_item_count = len(x_axis) if max_chart_items is None else min(len(x_axis), max_chart_items)
            inner_chart_width = chart_width - 50  # matches chart.width (chart.x=40, right pad=10)
            num_labels = chart_item_count

            # Step 1: Decide rotation and step based on label density.
            # At 45° each bar slot needs ~15pt to display a legible label.
            # At 90° (vertical text) each label occupies only font_size (6pt) horizontally.
            if num_labels == 0 or inner_chart_width / num_labels >= 15:
                label_angle = 45
                box_anchor = 'ne'
                step = 1
            else:
                label_angle = 90
                box_anchor = 'e'
                max_showable_90 = int(inner_chart_width / 6)  # 6 = font_size in pts
                # Ceiling division without math import
                step = (num_labels + max_showable_90 - 1) // max(1, max_showable_90)

            # Step 2: Set max_chars based on rotation — 90° labels are vertical so
            # character count doesn't consume horizontal space; allow longer text.
            if label_angle == 45:
                per_label_width = inner_chart_width / max(1, num_labels)
                max_chars = min(20, max(8, int(per_label_width / 3)))
            else:
                max_chars = 12  # vertical text: show up to 10 chars before ".."

            def shorten(label):
                label_str = _sanitize_label(str(label))
                return label_str if len(label_str) <= max_chars else label_str[:max_chars - 2] + ".."

            category_names = [shorten(x) for x in x_axis[:chart_item_count]]

            # Step 3: Blank labels not on a step boundary; all bars still render.
            if step > 1:
                category_names = [
                    name if i % step == 0 else ''
                    for i, name in enumerate(category_names)
                ]

            # Step 4: Recalculate bottom margin for chosen rotation and visible label lengths.
            displayed_names = [n for n in category_names if n]
            max_label_len = max([len(n) for n in displayed_names] + [0])
            if label_angle == 45:
                # Vertical drop of diagonal label at 45°
                bottom_margin = max(40, int(max_label_len * 3.6 * 0.707) + 15)
            else:
                # At 90°: label hangs straight down; each char is ~6 pts tall
                bottom_margin = max(50, int(max_label_len * 6) + 15)

            chart = VerticalBarChart()
            chart.x = 40
            chart.y = bottom_margin
            chart.width = chart_width - 50
            chart.height = chart_height - bottom_margin - 10
            chart.data = [y_axis[:chart_item_count]]
            chart.categoryAxis.categoryNames = category_names
            chart.categoryAxis.labels.fontSize = 6

            chart.categoryAxis.labels.angle = label_angle
            chart.categoryAxis.labels.boxAnchor = box_anchor
            chart.categoryAxis.labels.dx = 0
            chart.categoryAxis.labels.dy = -2
            chart.bars[0].fillColor = colors.HexColor('#4472C4')
            chart.valueAxis.valueMin = 0
            if y_axis:
                chart.valueAxis.valueMax = max(y_axis) * 1.1
            
            # Improve Y-Axis formatting
            def y_label_formatter(val):
                if abs(val) >= 1000000: return f'{val/1000000:.1f}M'
                if abs(val) >= 1000: return f'{val/1000:.1f}K'
                return f'{val:.0f}'
            
            chart.valueAxis.labelTextFormat = y_label_formatter
            
            drawing.add(chart)
            content.append(drawing)
    
    elif widget_type in ['line', 'area']:
        # Add title for line/area chart widgets
        content.append(Paragraph(widget_title, widget_title_style))
        raw_data = chart_data.get('data', []) or []
        x_key = chart_data.get('x_axis')
        y_key = chart_data.get('y_axis')
        
        x_axis = []
        y_axis = []
        
        if isinstance(raw_data, list) and raw_data and isinstance(raw_data[0], dict) and (x_key or y_key):
            for row in raw_data:
                if not isinstance(row, dict):
                    continue
                x_val = row.get(x_key) if x_key else None
                y_val = row.get(y_key) if y_key else None
                if x_val is not None and y_val is not None:
                    x_axis.append(str(x_val))
                    try:
                        y_axis.append(float(y_val))
                    except (TypeError, ValueError):
                        continue
        
        if not x_axis or not y_axis:
            if isinstance(raw_data, list) and raw_data:
                if isinstance(raw_data[0], dict):
                    x_axis = [str(item.get('x', item.get('label', item.get('name', '')))) for item in raw_data]
                    y_axis = [float(item.get('y', item.get('value', 0))) for item in raw_data]
                elif isinstance(raw_data[0], (list, tuple)):
                    x_axis = [str(item[0]) for item in raw_data]
                    y_axis = [float(item[1]) for item in raw_data]
        
        if x_axis and y_axis and len(x_axis) == len(y_axis):
            # Limit chart size to prevent it from being too large, but allow it to expand
            chart_width = available_width - 20  # Use full available width
            chart_height = min(300, chart_width * 0.75)  
            drawing = Drawing(chart_width, chart_height)
            
            # Use LinePlot for both line and area charts
            chart = LinePlot()
            chart.x = 40
            chart.y = 40
            chart.width = chart_width - 50
            chart.height = chart_height - 50
            
            # Prepare data points as list of (x, y) tuples
            data_points = []
            numeric_x_values = []
            chart_item_count = min(len(x_axis), len(y_axis))
            if max_chart_items is not None:
                chart_item_count = min(chart_item_count, max_chart_items)

            for i in range(chart_item_count):  
                try:
                    # Try to convert x to numeric if possible, otherwise use index
                    try:
                        x_val = float(x_axis[i])
                    except (ValueError, TypeError):
                        x_val = float(i)
                    numeric_x_values.append(x_val)
                    data_points.append((x_val, float(y_axis[i])))
                except (ValueError, TypeError):
                    continue
            
            if data_points:
                chart.data = [data_points]
                chart.joinedLines = True
                
                # Style the line
                chart.lines[0].strokeColor = colors.HexColor('#1a73e8') # Google Blue
                chart.lines[0].strokeWidth = 2
                
                # Add markers to match dashboard look
                chart.lines[0].symbol = makeMarker('Circle')
                chart.lines[0].symbol.size = 4
                chart.lines[0].symbol.fillColor = colors.HexColor('#1a73e8')
                chart.lines[0].symbol.strokeColor = colors.HexColor('#1a73e8')
                
                # For area charts, fill under the line
                if widget_type == 'area':
                    chart.lines[0].fillColor = colors.HexColor('#1a73e8')
                    chart.lines[0].fillColor.alpha = 0.1 # Lighter fill
                
                # Set axis ranges and style
                if numeric_x_values and y_axis:
                    chart.xValueAxis.valueMin = min(numeric_x_values)
                    chart.xValueAxis.valueMax = max(numeric_x_values)
                    chart.yValueAxis.valueMin = min(y_axis) * 0.9 if min(y_axis) >= 0 else min(y_axis) * 1.1
                    chart.yValueAxis.valueMax = max(y_axis) * 1.1

                    # Custom X-Axis Label Formatter to show original strings/dates
                    def x_label_formatter(val):
                        idx = int(val)
                        if 0 <= idx < len(x_axis):
                            # Truncate long labels
                            label = str(x_axis[idx])
                            return label if len(label) <= 20 else label[:18] + ".."
                        return ""

                    chart.xValueAxis.labelTextFormat = x_label_formatter
                    chart.xValueAxis.forceZero = 0  # Allow chart to start from non-zero x
                    
                    # Improve Y-Axis formatting
                    def y_label_formatter(val):
                        if abs(val) >= 1000000: return f'{val/1000000:.1f}M'
                        if abs(val) >= 1000: return f'{val/1000:.1f}K'
                        return f'{val:.0f}'
                    
                    chart.yValueAxis.labelTextFormat = y_label_formatter

                # Add grid lines
                chart.yValueAxis.visibleGrid = 1
                chart.yValueAxis.gridStrokeColor = colors.HexColor('#e0e0e0')
                chart.yValueAxis.gridStrokeWidth = 0.5
                chart.xValueAxis.visibleGrid = 0 
                
                # Rotate X-Axis labels
                chart.xValueAxis.labels.angle = 30
                chart.xValueAxis.labels.boxAnchor = 'ne'
                chart.xValueAxis.labels.dx = 0
                chart.xValueAxis.labels.dy = -2
                
                # Dynamically calculate bottom margin to accommodate rotated labels
                max_label_len = 0
                for i in range(chart_item_count):
                    try:
                        label = str(x_axis[i])
                        max_label_len = max(max_label_len, min(20, len(label)))
                    except:
                        pass
                bottom_margin = max(40, int(max_label_len * 3.6 * 0.5) + 15)
                
                # Adjust internal chart margins to make room for labels
                chart.x = 40  
                chart.y = bottom_margin  
                chart.width = chart_width - 50 
                chart.height = chart_height - bottom_margin - 10 

                drawing.add(chart)
                content.append(drawing)

    elif widget_type == 'pie':
        # Add title for pie chart widgets
        content.append(Paragraph(widget_title, widget_title_style))
        data = chart_data.get('data', [])
        labels = []
        values = []
        
        # Prefer explicit x/y axis keys when data is a list of dicts
        x_key = chart_data.get('x_axis')
        y_key = chart_data.get('y_axis')
        
        # Extract labels and values from common data shapes
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    # Use configured axes first (e.g. CustomerSegment / NumberOfCustomers)
                    if x_key and y_key and x_key in item and y_key in item:
                        label = str(item.get(x_key))
                        value = item.get(y_key, 0)
                    else:
                        label = str(item.get('label', item.get('name', item.get('x', ''))))
                        value = item.get('value', item.get('y', 0))
                elif isinstance(item, (list, tuple)) and len(item) >= 2:
                    label, value = str(item[0]), item[1]
                else:
                    continue
                try:
                    value = float(value)
                except (TypeError, ValueError):
                    continue
                # Allow zero values; we'll handle the all-zero case separately
                if value >= 0:
                    labels.append(label)
                    values.append(value)
        
        # Fallback to x/y axes if no explicit label/value pairs
        if not labels:
            x_axis = chart_data.get('x_axis', [])
            y_axis = chart_data.get('y_axis', [])
            if x_axis and y_axis and len(x_axis) == len(y_axis):
                for x, y in zip(x_axis, y_axis):
                    try:
                        y_val = float(y)
                    except (TypeError, ValueError):
                        continue
                    if y_val >= 0:
                        labels.append(str(x))
                        values.append(y_val)
        
        if labels and values and len(labels) == len(values):
            # If all values are zero, show a friendly message instead of an empty pie
            if sum(values) == 0:
                content.append(Paragraph("No data available for this pie chart", styles['Normal']))
                return content
            # Limit number of slices to keep chart readable
            slice_count = len(labels) if max_chart_items is None else min(len(labels), max_chart_items)
            labels = labels[:slice_count]
            values = values[:slice_count]
            
            # Standardize height with Line Charts to ensure alignment
            chart_width = available_width - 20 
            chart_height = min(300, chart_width * 0.75)
            
            # Use chart_height for the drawing height
            drawing_width = available_width
            drawing_height = chart_height
            drawing = Drawing(drawing_width, drawing_height)
            
            # Calculate pie diameter based on height 
            pie_diameter = chart_height * 0.8 / 1.1 
            pie_diameter = min(drawing_width, drawing_height) * 0.7

            pie = Pie()
            # Center the pie chart horizontally and vertically
            pie.x = (drawing_width - pie_diameter) / 2
            pie.y = (drawing_height - pie_diameter) / 2
            pie.width = pie_diameter
            pie.height = pie_diameter

            pie.data = values
            # Sanitize and shorten long labels so they don't overlap too much
            pie.labels = [
                s if len(s) <= 15 else s[:12] + '...'
                for lbl in labels
                for s in [_sanitize_label(lbl)]
            ]
            pie.slices.strokeWidth = 0.5
            pie.sideLabels = True
            
            colors_list = [
                colors.HexColor('#4472C4'), colors.HexColor('#ED7D31'),
                colors.HexColor('#A5A5A5'), colors.HexColor('#FFC000'),
                colors.HexColor('#5B9BD5'), colors.HexColor('#70AD47'),
                colors.HexColor('#7030A0'), colors.HexColor('#C00000'),
                colors.HexColor('#0070C0'), colors.HexColor('#00B050')
            ]
            for i, color in enumerate(colors_list[:len(pie.data)]):
                pie.slices[i].fillColor = color
            
            drawing.add(pie)
            content.append(drawing)
    
    else:
        # Fallback for any other chart types (scatter, doughnut, radar, etc.)
        # Add title for other chart types
        content.append(Paragraph(widget_title, widget_title_style))
        # Render as a simple table showing the data
        data = chart_data.get('data', [])
        if isinstance(data, list) and len(data) > 0:
            table_data = []
            if isinstance(data[0], dict):
                headers = list(data[0].keys())
                table_data.append(headers)
                for row in data[:6]:  # Limit to 6 rows
                    table_data.append([str(row.get(k, '')) for k in headers])
            elif isinstance(data[0], list):
                table_data = data[:7]  # Limit to 7 rows (including header if first row is header)
            else:
                x_axis = chart_data.get('x_axis', [])
                y_axis = chart_data.get('y_axis', [])
                if x_axis and y_axis:
                    table_data = [['X', 'Y']]
                    for i in range(min(len(x_axis), len(y_axis), 6)):
                        table_data.append([str(x_axis[i]), str(y_axis[i])])
            
            if len(table_data) > 0:
                # Apply same record limit as table type
                num_cols = len(table_data[0])
                has_header = True
                header_row = table_data[0] if has_header else None
                data_rows = table_data[1:] if has_header else table_data
                
                max_records = 6
                display_rows = []
                
                if header_row is not None:
                    display_rows.append(header_row)
                
                records_to_show = min(len(data_rows), max_records)
                display_rows.extend(data_rows[:records_to_show])
                
                if len(data_rows) > max_records:
                    notice_text = "this pdf may not contain all records"
                    notice_row = [notice_text] + [""] * (num_cols - 1)
                    display_rows.append(notice_row)
                
                table_data = display_rows
                
                content.extend(
                    _build_table_flowables(
                        table_data,
                        styles,
                        available_width,
                        preview_mode=True,
                    )
                )

    return content


def _extract_table_data(widget: dict) -> list[list[str]]:
    chart_data = widget.get("chart_data", {}) or {}
    data = chart_data.get("data", [])
    if not isinstance(data, list) or not data:
        x_axis = chart_data.get("x_axis", [])
        y_axis = chart_data.get("y_axis", [])
        if x_axis and y_axis:
            table_data = [["X", "Y"]]
            for index in range(min(len(x_axis), len(y_axis))):
                table_data.append([str(x_axis[index]), str(y_axis[index])])
            return table_data
        return []

    if isinstance(data[0], dict):
        headers = list(data[0].keys())
        table_data = [headers]
        for row in data:
            table_data.append([str(row.get(key, "")) for key in headers])
        return table_data

    if isinstance(data[0], list):
        return [[str(cell) for cell in row] for row in data]

    x_axis = chart_data.get("x_axis", [])
    y_axis = chart_data.get("y_axis", [])
    if x_axis and y_axis:
        table_data = [["X", "Y"]]
        for index in range(min(len(x_axis), len(y_axis))):
            table_data.append([str(x_axis[index]), str(y_axis[index])])
        return table_data
    return []


def _estimate_table_column_widths(
    table_data: Sequence[Sequence[str]],
    available_width: float,
    *,
    min_width: float = 52,
    max_width: float = 150,
) -> list[float]:
    if not table_data or not table_data[0]:
        return [available_width]

    raw_widths: list[float] = []
    sample_rows = list(table_data[: min(len(table_data), 12)])
    for column_index in range(len(table_data[0])):
        max_length = max(
            len(str(row[column_index])) if column_index < len(row) else 0
            for row in sample_rows
        )
        estimated = min(max_width, max(min_width, (max_length * 4.8) + 18))
        raw_widths.append(estimated)

    total = sum(raw_widths)
    if total <= available_width:
        return raw_widths

    scale = available_width / total
    scaled = [max(min_width, width * scale) for width in raw_widths]
    scaled_total = sum(scaled)
    if scaled_total <= available_width:
        return scaled

    fallback_width = max(36.0, available_width / len(raw_widths))
    return [fallback_width] * len(raw_widths)


def _build_table_chunk_indices(column_count: int, max_columns_per_chunk: int) -> list[list[int]]:
    if column_count <= max_columns_per_chunk:
        return [list(range(column_count))]

    if max_columns_per_chunk <= 1:
        max_columns_per_chunk = 2

    chunks: list[list[int]] = []
    remaining_per_chunk = max_columns_per_chunk - 1
    start = 0
    while start < column_count:
        if start == 0:
            end = min(column_count, max_columns_per_chunk)
            chunks.append(list(range(0, end)))
            start = end
            continue
        end = min(column_count, start + remaining_per_chunk)
        chunks.append([0, *list(range(start, end))])
        start = end
    return chunks


def _format_table_chunk_label(chunk: Sequence[int], total_columns: int) -> str:
    if not chunk:
        return ""
    if chunk[0] == 0 and len(chunk) > 1 and chunk[1] > 1:
        return f"Showing key column plus columns {chunk[1] + 1}-{chunk[-1] + 1} of {total_columns}"
    return f"Showing columns {chunk[0] + 1}-{chunk[-1] + 1} of {total_columns}"


def _build_table_flowables(
    table_data: Sequence[Sequence[str]],
    styles,
    available_width: float,
    *,
    preview_mode: bool = False,
) -> list:
    if not table_data or not table_data[0]:
        return []

    max_columns_per_chunk = max(2, int(available_width // 72))
    chunk_indices = _build_table_chunk_indices(len(table_data[0]), max_columns_per_chunk)
    if preview_mode and chunk_indices:
        chunk_indices = chunk_indices[:1]

    header_style = ParagraphStyle(
        "PdfTableHeaderCell",
        parent=styles["Normal"],
        fontSize=8,
        leading=10,
        textColor=colors.whitesmoke,
        alignment=TA_CENTER,
        fontName="Helvetica-Bold",
    )
    body_style = ParagraphStyle(
        "PdfTableBodyCell",
        parent=styles["Normal"],
        fontSize=7,
        leading=9,
        textColor=colors.black,
        alignment=TA_LEFT,
    )
    chunk_label_style = ParagraphStyle(
        "PdfTableChunkLabel",
        parent=styles["Normal"],
        fontSize=8,
        leading=10,
        textColor=colors.HexColor("#5f6368"),
        spaceAfter=4,
    )

    flowables: list = []
    total_columns = len(table_data[0])
    for chunk_index, indices in enumerate(chunk_indices):
        chunk_data: list[list[object]] = []
        for row_index, row in enumerate(table_data):
            cell_style = header_style if row_index == 0 else body_style
            chunk_row = []
            for column_index in indices:
                value = str(row[column_index]) if column_index < len(row) else ""
                chunk_row.append(Paragraph(value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"), cell_style))
            chunk_data.append(chunk_row)

        if len(chunk_indices) > 1:
            flowables.append(Paragraph(_format_table_chunk_label(indices, total_columns), chunk_label_style))

        col_widths = _estimate_table_column_widths(
            [[str(row[column_index]) if column_index < len(row) else "" for column_index in indices] for row in table_data],
            available_width,
        )
        table = Table(chunk_data, colWidths=col_widths, repeatRows=1)
        table.hAlign = "LEFT"
        table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#4472C4")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
                    ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 4),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                    ("TOPPADDING", (0, 0), (-1, -1), 3),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                    ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.lightgrey]),
                ]
            )
        )
        flowables.append(table)
        if chunk_index < len(chunk_indices) - 1:
            flowables.append(Spacer(1, 0.12 * inch))

    return flowables


def _build_pdf_section_header(title: str, styles, doc_width: float):
    section_title_style = ParagraphStyle(
        f"{title}SectionTitle",
        parent=styles["Heading1"],
        fontSize=28,
        textColor=colors.HexColor("#1a1a1a"),
        alignment=TA_LEFT,
        fontName="Helvetica-Bold",
    )

    logo_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "src", "proactiveai_full.png")
    try:
        logo_img = Image(logo_path, width=115, height=45)
        logo_img.hAlign = "RIGHT"
        logo_cell = logo_img
    except Exception:
        logo_cell = Paragraph("COMPANY LOGO", styles["Normal"])

    header_table = Table(
        [[Paragraph(title, section_title_style), logo_cell]],
        colWidths=[doc_width * 0.7, doc_width * 0.3],
    )
    header_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ALIGN", (0, 0), (0, 0), "LEFT"),
                ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
                ("TOPPADDING", (0, 0), (-1, -1), 10),
            ]
        )
    )

    divider = Drawing(doc_width, 10)
    divider.add(Line(0, 5, doc_width, 5, strokeColor=colors.black, strokeWidth=1))
    return [header_table, divider, Spacer(1, 0.3 * inch)]


def _build_widget_insights_markdown(
    *,
    widgets: Sequence[dict],
    widget_insights: Dict[int, str],
) -> str:
    widget_id_to_title = {widget.get("id"): widget.get("title", "Untitled Widget") for widget in widgets if "id" in widget}
    insights_items = [(wid, txt) for wid, txt in widget_insights.items() if txt]
    insights_items.sort(key=lambda item: item[0])

    sections: list[str] = []
    for index, (widget_id, insight_text) in enumerate(insights_items, start=1):
        widget_title = widget_id_to_title.get(widget_id, f"Widget {widget_id}")
        sections.append(f"## {index}. {widget_title}\n{insight_text.strip()}")
    return "\n\n".join(sections)


def _append_markdown_section(
    *,
    story: list,
    title: str,
    markdown_text: str,
    styles,
    doc_width: float,
    heading_style,
    body_style,
    bullet_style,
) -> None:
    if not markdown_text or not markdown_text.strip():
        return

    story.append(PageBreak())
    story.extend(_build_pdf_section_header(title, styles, doc_width))
    story.extend(
        _markdown_to_flowables(
            markdown_text.strip(),
            styles,
            body_style,
            heading_style,
            bullet_style,
        )
    )


async def get_latest_dashboard_summary_markdown(
    db: AsyncSession,
    *,
    dashboard_id: int,
    user_id: int,
) -> Optional[str]:
    stmt = (
        select(DashboardChatMessage.content)
        .join(DashboardChatSession, DashboardChatSession.id == DashboardChatMessage.session_id)
        .where(
            DashboardChatSession.dashboard_id == dashboard_id,
            DashboardChatSession.user_id == user_id,
            DashboardChatMessage.message_type == "assistant",
        )
        .order_by(DashboardChatMessage.created_at.desc(), DashboardChatMessage.id.desc())
        .limit(1)
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def get_latest_report_summary_markdown(
    db: AsyncSession,
    *,
    report_id: int,
) -> Optional[str]:
    stmt = (
        select(ReportChatMessage.content)
        .where(
            ReportChatMessage.report_id == report_id,
            ReportChatMessage.message_type == "assistant",
        )
        .order_by(ReportChatMessage.created_at.desc(), ReportChatMessage.id.desc())
        .limit(1)
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


def _estimate_widget_min_page_space(widget: dict) -> float:
    widget_type = (
        widget.get("widget_type")
        or (widget.get("chart_data", {}) or {}).get("type")
        or widget.get("chart_type", "table")
    )

    if widget_type == "metric":
        return 1.8 * inch
    if widget_type == "table":
        return 2.8 * inch
    if widget_type in {"bar", "line", "area", "pie"}:
        return 4.2 * inch
    return 3.2 * inch


def _estimate_row_min_page_space(row_widgets: Sequence[dict]) -> float:
    if not row_widgets:
        return 1.0 * inch
    return max(_estimate_widget_min_page_space(widget) for widget in row_widgets) + (0.35 * inch)


def _build_widget_card(
    widget: dict,
    *,
    styles,
    available_width: float,
    include_all_table_rows: bool,
    max_chart_items: Optional[int],
    table_detail_anchor: Optional[str] = None,
):
    card_actual_width = available_width
    widget_content = render_widget_content(
        widget,
        styles,
        card_actual_width - 12,
        include_all_table_rows=include_all_table_rows,
        max_chart_items=max_chart_items,
        table_detail_anchor=table_detail_anchor,
    )
    card_table = Table([[widget_content]], colWidths=[card_actual_width])
    card_table.setStyle(
        TableStyle(
            [
                ("BOX", (0, 0), (-1, -1), 1, colors.HexColor("#e0e0e0")),
                ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        )
    )
    return card_table


def _append_full_table_sections(
    *,
    story: list,
    widgets: Sequence[dict],
    styles,
    doc_width: float,
) -> None:
    table_widgets = [
        widget for widget in widgets
        if (widget.get("widget_type") or (widget.get("chart_data", {}) or {}).get("type") or widget.get("chart_type", "table")) == "table"
    ]
    if not table_widgets:
        return

    section_title_style = ParagraphStyle(
        "FullTableSectionTitle",
        parent=styles["Heading2"],
        fontSize=16,
        textColor=colors.HexColor("#2c3e50"),
        alignment=TA_LEFT,
        fontName="Helvetica-Bold",
        spaceBefore=6,
        spaceAfter=10,
    )
    table_note_style = ParagraphStyle(
        "FullTableNote",
        parent=styles["Normal"],
        fontSize=9,
        leading=13,
        textColor=colors.HexColor("#5f6368"),
        spaceAfter=8,
    )

    story.append(PageBreak())
    story.extend(_build_pdf_section_header("Full Table Data", styles, doc_width))

    for index, widget in enumerate(table_widgets, start=1):
        table_data = _extract_table_data(widget)
        if not table_data:
            continue

        anchor = f"table-widget-{widget.get('id', index)}"
        story.append(Paragraph(f'<a name="{anchor}"/>{index}. {widget.get("title", "Untitled Table")}', section_title_style))
        story.append(Paragraph("Complete table export for this dashboard widget.", table_note_style))
        story.extend(
            _build_table_flowables(
                table_data,
                styles,
                doc_width,
                preview_mode=False,
            )
        )
        story.append(Spacer(1, 0.25 * inch))

def generate_pdf_from_widgets(
    widgets: List[dict],
    dashboard_name: str = "Dashboard",
    widget_insights: Optional[Dict[int, str]] = None,
    *,
    appendix_sections: Optional[Sequence[Tuple[str, str]]] = None,
    include_all_table_rows: bool = False,
    max_chart_items: Optional[int] = None,
    render_full_tables_in_appendix: bool = False,
) -> BytesIO:
    """
    Generate a PDF from widget data using a dashboard-preserving grid layout.
    After the dashboard pages, adds AI insights for each widget if provided.
    
    Args:
        widgets: List of widget dictionaries
        dashboard_name: Name of the dashboard
        widget_insights: Optional dictionary mapping widget_id -> insight_text
        appendix_sections: Optional ordered markdown sections appended after widgets
        include_all_table_rows: when True, export full table rows instead of truncating
        max_chart_items: optional cap for chart series points/slices; None means export the full series
        render_full_tables_in_appendix: when True, dashboard pages show table previews and the full table is appended later
    """
    buffer = BytesIO()
    pdf_title = (dashboard_name or "").strip() or "Dashboard"
    # Use letter size with REDUCED margins for wider content
    doc = SimpleDocTemplate(buffer, pagesize=letter, topMargin=0.5*inch, bottomMargin=0.5*inch, 
                            leftMargin=0.3*inch, rightMargin=0.3*inch)
    doc.title = pdf_title
    story = []
    styles = getSampleStyleSheet()
    
    # Custom Header with Logo
    # Title style
    title_style = ParagraphStyle(
        'CustomTitle',
        parent=styles['Heading1'],
        fontSize=28, 
        textColor=colors.HexColor('#1a1a1a'),
        alignment=TA_LEFT,
        fontName='Helvetica-Bold'
    )
    
    
    # Placeholder for company logo
    logo_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "src", "proactiveai_full.png")
    try:
        logo_img = Image(logo_path, width=115, height=45) 
        logo_img.hAlign = 'RIGHT'
        logo_cell = logo_img
    except Exception:
        # Fallback if image not found
        logo_cell = Paragraph("COMPANY LOGO", styles['Normal'])

    # create a Table for the header: Title on Left, Logo on Right
    header_data = [
        [Paragraph(dashboard_name, title_style), logo_cell]
    ]
    
    header_table = Table(header_data, colWidths=[doc.width * 0.7, doc.width * 0.3])
    header_table.setStyle(TableStyle([
        ('VALIGN', (0,0), (-1,-1), 'MIDDLE'), 
        ('ALIGN', (0,0), (0,0), 'LEFT'),   
        ('ALIGN', (1,0), (1,0), 'RIGHT'),  
        ('BOTTOMPADDING', (0,0), (-1,-1), 10), 
        ('TOPPADDING', (0,0), (-1,-1), 10),   
    ]))

    story.append(header_table)
    
    # Add a horizontal line separator
    d = Drawing(doc.width, 10)
    from reportlab.graphics.shapes import Line
    d.add(Line(0, 5, doc.width, 5, strokeColor=colors.black, strokeWidth=1))
    story.append(d)
    story.append(Spacer(1, 0.3*inch))
    
    
    # Calculate available width (page width minus margins)
    available_width = letter[0] - doc.leftMargin - doc.rightMargin

    # Determine grid size based on actual widget content
    max_x_pos = 0
    for widget in widgets:
        pos_x = int(widget.get('position_x', 0))
        width = int(widget.get('width', 6))
        max_x_pos = max(max_x_pos, pos_x + width)

    num_columns = max(max_x_pos, 1)
    col_width = available_width / num_columns

    # Preserve the dashboard ordering and collision placement.
    sorted_widgets = sorted(widgets, key=lambda w: (int(w.get('position_y', 0)), int(w.get('position_x', 0))))

    occupied_cells = set()
    effective_rows = {}

    for widget in sorted_widgets:
        width = int(widget.get('width', 6))
        pos_x = int(widget.get('position_x', 0))
        target_y = int(widget.get('position_y', 0))

        if width > num_columns:
            width = num_columns
        if pos_x >= num_columns:
            pos_x = 0

        placed = False
        current_y = target_y

        while not placed:
            collision = False
            for column_index in range(pos_x, pos_x + width):
                if (current_y, column_index) in occupied_cells:
                    collision = True
                    break

            if not collision:
                for column_index in range(pos_x, pos_x + width):
                    occupied_cells.add((current_y, column_index))

                widget["_pdf_row"] = current_y
                effective_rows.setdefault(current_y, []).append(widget)
                placed = True
            else:
                current_y += 1

    sorted_row_indices = sorted(effective_rows.keys())

    for row_num in sorted_row_indices:
        row_widgets = sorted(effective_rows[row_num], key=lambda w: w.get('position_x', 0))
        row_cells = [None] * num_columns

        for widget in row_widgets:
            pos_x = int(widget.get('position_x', 0))
            width = int(widget.get('width', 6))

            if pos_x + width > num_columns:
                width = num_columns - pos_x
            if width <= 0:
                continue

            card_actual_width = (col_width * width) * 0.96
            show_full_rows_in_widget = include_all_table_rows and not render_full_tables_in_appendix
            table_detail_anchor = None
            if render_full_tables_in_appendix:
                widget_type = (
                    widget.get("widget_type")
                    or (widget.get("chart_data", {}) or {}).get("type")
                    or widget.get("chart_type", "table")
                )
                if widget_type == "table":
                    table_detail_anchor = f"table-widget-{widget.get('id', row_num)}"

            card_table = _build_widget_card(
                widget,
                styles=styles,
                available_width=card_actual_width,
                include_all_table_rows=show_full_rows_in_widget,
                max_chart_items=max_chart_items,
                table_detail_anchor=table_detail_anchor,
            )

            start_col = pos_x
            end_col = pos_x + width - 1

            for index in range(start_col):
                if row_cells[index] is None:
                    row_cells[index] = Paragraph("", styles['Normal'])

            row_cells[start_col] = card_table

            for index in range(start_col + 1, min(end_col + 1, num_columns)):
                row_cells[index] = ""

        for index in range(num_columns):
            if row_cells[index] is None:
                row_cells[index] = Paragraph("", styles['Normal'])

        row_table = Table([row_cells], colWidths=[col_width] * num_columns)
        style_commands = [
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('LEFTPADDING', (0, 0), (-1, -1), 5),
            ('RIGHTPADDING', (0, 0), (-1, -1), 5),
            ('TOPPADDING', (0, 0), (-1, -1), 5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
            ('BACKGROUND', (0, 0), (-1, -1), colors.white),
        ]

        for widget in row_widgets:
            pos_x = int(widget.get('position_x', 0))
            width = int(widget.get('width', 6))
            if pos_x + width > num_columns:
                width = num_columns - pos_x
            if width > 1 and pos_x < num_columns:
                start_col = pos_x
                end_col = min(pos_x + width - 1, num_columns - 1)
                if end_col > start_col:
                    style_commands.append(('SPAN', (start_col, 0), (end_col, 0)))

        row_table.setStyle(TableStyle(style_commands))

        story.append(CondPageBreak(_estimate_row_min_page_space(row_widgets)))
        story.append(KeepTogether([row_table, Spacer(1, 0.2 * inch)]))

    if render_full_tables_in_appendix:
        _append_full_table_sections(
            story=story,
            widgets=sorted_widgets,
            styles=styles,
            doc_width=doc.width,
        )
    
    summary_heading_style = ParagraphStyle(
        "AppendixHeading",
        parent=styles["Heading2"],
        fontSize=14,
        textColor=colors.HexColor("#2c3e50"),
        alignment=TA_LEFT,
        fontName="Helvetica-Bold",
        spaceBefore=10,
        spaceAfter=8,
    )
    summary_body_style = ParagraphStyle(
        "AppendixBody",
        parent=styles["Normal"],
        fontSize=10,
        leading=14,
        textColor=colors.HexColor("#34495e"),
        alignment=TA_LEFT,
        spaceAfter=4,
    )
    summary_bullet_style = ParagraphStyle(
        "AppendixBullet",
        parent=summary_body_style,
        leftIndent=12,
        firstLineIndent=0,
        spaceAfter=3,
    )

    ordered_sections: list[tuple[str, str]] = []
    if widget_insights:
        insights_markdown = _build_widget_insights_markdown(
            widgets=widgets,
            widget_insights=widget_insights,
        )
        if insights_markdown:
            ordered_sections.append(("Widget Insights", insights_markdown))
    if appendix_sections:
        ordered_sections.extend(
            (title, body)
            for title, body in appendix_sections
            if body and body.strip()
        )

    for title, body in ordered_sections:
        _append_markdown_section(
            story=story,
            title=title,
            markdown_text=body,
            styles=styles,
            doc_width=doc.width,
            heading_style=summary_heading_style,
            body_style=summary_body_style,
            bullet_style=summary_bullet_style,
        )
    
    # Build PDF
    doc.build(story)
    buffer.seek(0)
    return buffer


def generate_pdf_from_chat_message(
    *,
    message_content: str,
    message_type: str,
    session_name: str,
    created_at: Optional[object] = None,
    chart_data: Optional[str] = None,
    title: str = "Chat Message Export",
) -> BytesIO:
    """Generate a PDF for a single chat message."""
    buffer = BytesIO()
    pdf_title = (title or "").strip() or "Chat Message Export"
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        topMargin=0.5 * inch,
        bottomMargin=0.5 * inch,
        leftMargin=0.5 * inch,
        rightMargin=0.5 * inch,
    )
    doc.title = pdf_title
    story = []
    styles = getSampleStyleSheet()

    heading_style = ParagraphStyle(
        "ChatMessageHeading",
        parent=styles["Heading1"],
        fontSize=24,
        textColor=colors.HexColor("#1a1a1a"),
        alignment=TA_LEFT,
        fontName="Helvetica-Bold",
    )
    label_style = ParagraphStyle(
        "ChatMessageLabel",
        parent=styles["Normal"],
        fontSize=10,
        textColor=colors.HexColor("#555555"),
        alignment=TA_LEFT,
    )
    content_style = ParagraphStyle(
        "ChatMessageContent",
        parent=styles["BodyText"],
        fontSize=11,
        leading=16,
        textColor=colors.HexColor("#202124"),
        alignment=TA_LEFT,
    )

    logo_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "src", "proactiveai_full.png")
    try:
        logo_cell = Image(logo_path, width=115, height=45)
    except Exception:
        logo_cell = Paragraph("COMPANY LOGO", styles["Normal"])

    header_table = Table(
        [[Paragraph(title, heading_style), logo_cell]],
        colWidths=[doc.width * 0.7, doc.width * 0.3],
    )
    header_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ALIGN", (0, 0), (0, 0), "LEFT"),
                ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    story.append(header_table)

    divider = Drawing(doc.width, 10)
    divider.add(Line(0, 5, doc.width, 5, strokeColor=colors.black, strokeWidth=1))
    story.append(divider)
    story.append(Spacer(1, 0.2 * inch))

    created_text = ""
    if created_at is not None:
        if hasattr(created_at, "strftime"):
            created_text = created_at.strftime("%Y-%m-%d %H:%M:%S")
        else:
            created_text = str(created_at)

    meta_data = [
        ["Session", session_name or "Untitled Session"],
        ["Message Type", message_type or "unknown"],
        ["Created At", created_text or "N/A"],
    ]
    meta_table = Table(meta_data, colWidths=[doc.width * 0.2, doc.width * 0.8])
    meta_table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
                ("FONTNAME", (1, 0), (1, -1), "Helvetica"),
                ("FONTSIZE", (0, 0), (-1, -1), 10),
                ("TEXTCOLOR", (0, 0), (0, -1), colors.HexColor("#333333")),
                ("TEXTCOLOR", (1, 0), (1, -1), colors.HexColor("#202124")),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    story.append(meta_table)
    story.append(Spacer(1, 0.15 * inch))

    story.append(Paragraph("Message Content", label_style))
    safe_content = (message_content or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    safe_content = safe_content.replace("\n", "<br/>")
    content_card = Table([[Paragraph(safe_content or "No content", content_style)]], colWidths=[doc.width])
    content_card.setStyle(
        TableStyle(
            [
                ("BOX", (0, 0), (-1, -1), 1, colors.HexColor("#e0e0e0")),
                ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                ("TOPPADDING", (0, 0), (-1, -1), 10),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
            ]
        )
    )
    story.append(content_card)

    if chart_data:
        chart_preview = chart_data if len(chart_data) <= 2000 else f"{chart_data[:2000]}..."
        safe_chart = chart_preview.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        safe_chart = safe_chart.replace("\n", "<br/>")
        story.append(Spacer(1, 0.2 * inch))
        story.append(Paragraph("Chart Data (Preview)", label_style))
        story.append(Paragraph(safe_chart, styles["Code"]))

    doc.build(story)
    buffer.seek(0)
    return buffer


def _apply_inline_markdown(text: str) -> str:
    """Convert a small markdown subset to ReportLab-friendly markup."""
    if not text:
        return ""

    escaped = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    escaped = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r'<a href="\2" color="blue">\1</a>', escaped)
    escaped = re.sub(r"`([^`]+)`", r"<font name='Courier'>\1</font>", escaped)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", escaped)
    escaped = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<i>\1</i>", escaped)
    return escaped


def _markdown_to_flowables(markdown_text: str, styles, body_style, heading_style, bullet_style):
    """Render markdown text into paragraph flowables."""
    flowables = []
    code_style = ParagraphStyle(
        "ChatSummaryCode",
        parent=styles["Code"],
        fontName="Courier",
        fontSize=8,
        leading=10,
        backColor=colors.HexColor("#f6f8fa"),
        borderColor=colors.HexColor("#e1e4e8"),
        borderWidth=0.5,
        borderPadding=6,
    )

    in_code_block = False
    code_lines = []
    lines = (markdown_text or "").splitlines()

    for raw_line in lines:
        line = raw_line.rstrip()

        if line.strip().startswith("```"):
            if in_code_block:
                if code_lines:
                    flowables.append(Preformatted("\n".join(code_lines), code_style))
                    flowables.append(Spacer(1, 0.08 * inch))
                code_lines = []
                in_code_block = False
            else:
                in_code_block = True
                code_lines = []
            continue

        if in_code_block:
            code_lines.append(line)
            continue

        if not line.strip():
            flowables.append(Spacer(1, 0.07 * inch))
            continue

        if line.startswith("### "):
            flowables.append(Paragraph(_apply_inline_markdown(line[4:]), heading_style))
            continue
        if line.startswith("## "):
            flowables.append(Paragraph(_apply_inline_markdown(line[3:]), heading_style))
            continue
        if line.startswith("# "):
            flowables.append(Paragraph(_apply_inline_markdown(line[2:]), heading_style))
            continue

        bullet_match = re.match(r"^(\s*[-*]\s+|\s*\d+\.\s+)(.+)$", line)
        if bullet_match:
            bullet_text = _apply_inline_markdown(bullet_match.group(2).strip())
            flowables.append(Paragraph(f"• {bullet_text}", bullet_style))
            continue

        flowables.append(Paragraph(_apply_inline_markdown(line), body_style))

    if in_code_block and code_lines:
        flowables.append(Preformatted("\n".join(code_lines), code_style))

    return flowables


def generate_pdf_from_chat_chart_and_summary(
    *,
    message_id: int,
    session_name: str,
    chart_data: Optional[dict],
    summary_markdown: str,
    chart_title: str,
) -> BytesIO:
    """Generate chat-message PDF with chart first, markdown summary below."""
    buffer = BytesIO()
    pdf_heading = (chart_title or "").strip() or f"Chat Message #{message_id}"
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        topMargin=0.5 * inch,
        bottomMargin=0.5 * inch,
        leftMargin=0.3 * inch,
        rightMargin=0.3 * inch,
    )
    doc.title = pdf_heading
    story = []
    styles = getSampleStyleSheet()

    title_style = ParagraphStyle(
        "ChatExportTitle",
        parent=styles["Heading1"],
        fontSize=24,
        textColor=colors.HexColor("#1a1a1a"),
        alignment=TA_LEFT,
        fontName="Helvetica-Bold",
    )
    summary_section_title_style = ParagraphStyle(
        "SummarySectionTitle",
        parent=styles["Heading1"],
        fontSize=20,
        textColor=colors.HexColor("#1a1a1a"),
        alignment=TA_LEFT,
        fontName="Helvetica-Bold",
        spaceBefore=12,
        spaceAfter=10,
    )
    summary_heading_style = ParagraphStyle(
        "SummaryHeading",
        parent=styles["Heading2"],
        fontSize=14,
        textColor=colors.HexColor("#2c3e50"),
        alignment=TA_LEFT,
        fontName="Helvetica-Bold",
        spaceBefore=10,
        spaceAfter=8,
    )
    summary_body_style = ParagraphStyle(
        "SummaryBody",
        parent=styles["Normal"],
        fontSize=10,
        leading=14,
        textColor=colors.HexColor("#34495e"),
        alignment=TA_LEFT,
        spaceAfter=4,
    )
    summary_bullet_style = ParagraphStyle(
        "SummaryBullet",
        parent=summary_body_style,
        leftIndent=12,
        firstLineIndent=0,
        spaceAfter=3,
    )

    logo_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "src", "proactiveai_full.png")
    try:
        logo_img = Image(logo_path, width=115, height=45)
        logo_img.hAlign = "RIGHT"
        logo_cell = logo_img
    except Exception:
        logo_cell = Paragraph("COMPANY LOGO", styles["Normal"])

    header_table = Table(
        [[Paragraph(pdf_heading, title_style), logo_cell]],
        colWidths=[doc.width * 0.7, doc.width * 0.3],
    )
    header_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ALIGN", (0, 0), (0, 0), "LEFT"),
                ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
                ("TOPPADDING", (0, 0), (-1, -1), 10),
            ]
        )
    )
    story.append(header_table)

    divider = Drawing(doc.width, 10)
    divider.add(Line(0, 5, doc.width, 5, strokeColor=colors.black, strokeWidth=1))
    story.append(divider)
    story.append(Spacer(1, 0.15 * inch))

    if session_name:
        safe_session = _apply_inline_markdown(session_name)
        story.append(Paragraph(f"<b>Session:</b> {safe_session}", summary_body_style))
        story.append(Paragraph(f"<b>Message:</b> Chat Message #{message_id}", summary_body_style))
        story.append(Spacer(1, 0.1 * inch))

    widget_type = (chart_data or {}).get("type") if isinstance(chart_data, dict) else None
    widget = {
        "id": message_id,
        "title": chart_title or f"Message {message_id} Chart",
        "widget_type": widget_type or "table",
        "chart_type": widget_type or "table",
        "chart_data": chart_data or {},
    }
    # Keep chat content page-breakable: wrapping long tables inside a single-cell
    # outer table makes the whole block unsplittable and causes "Flowable too large".
    chart_content = render_widget_content(
        widget,
        styles,
        doc.width - 12,
        include_all_table_rows=True,
    )
    story.extend(chart_content)
    story.append(Spacer(1, 0.18 * inch))

    story.append(Paragraph("Summary", summary_section_title_style))
    story.extend(
        _markdown_to_flowables(
            summary_markdown or "No summary available.",
            styles,
            summary_body_style,
            summary_heading_style,
            summary_bullet_style,
        )
    )

    doc.build(story)
    buffer.seek(0)
    return buffer

async def process_dashboard_pdf_share(
    dashboard_id: int,
    recipient_emails: List[str],
    sender_user_id: int,
    sender_name: str,
    sender_email: str,
    custom_message: Optional[str] = None,
    custom_subject: Optional[str] = None
):
    """
    Background task to generate PDF and send emails.
    This runs asynchronously without blocking the API response.
    Uses the EXISTING generate_pdf_from_widgets() function.
    
    Args:
        dashboard_id: ID of dashboard to share
        recipient_emails: List of validated email addresses
        sender_user_id: ID of user initiating the share
        sender_name: Name of sender
        sender_email: Email of sender
        custom_message: Optional custom message
        custom_subject: Optional custom subject
    """
    print(f"🔄 Starting PDF generation for dashboard {dashboard_id}")
    
    # Create new DB session for background task
    async_engine = create_async_engine(
        f"mysql+aiomysql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}",
        echo=False,
        pool_pre_ping=False
    )
    async_session_factory = async_sessionmaker(
        async_engine,
        class_=AsyncSession,
        expire_on_commit=False
    )
    
    async with async_session_factory() as db:
        try:
            # 1. Fetch dashboard data (same logic as export-pdf endpoint)
            print(f"📄 Fetching dashboard {dashboard_id} data...")
            stmt = (
                select(Dashboard)
                .options(selectinload(Dashboard.widgets).selectinload(DashboardWidget.chart))
                .where(Dashboard.id == dashboard_id)
            )
            result = await db.execute(stmt)
            dashboard = result.scalar_one_or_none()
            
            if not dashboard:
                raise HTTPException(status_code=404, detail=f"Dashboard {dashboard_id} not found")
            
            # 2. Prepare widget data (same as export-pdf endpoint)
            widgets_data = []
            for widget in dashboard.widgets:
                chart_data = None
                if widget.chart and widget.chart.chart_data:
                    try:
                        chart_data = json.loads(widget.chart.chart_data)
                    except (json.JSONDecodeError, TypeError):
                        chart_data = widget.chart.chart_data
                
                widget_config = None
                if widget.widget_config:
                    try:
                        widget_config = json.loads(widget.widget_config)
                    except (json.JSONDecodeError, TypeError):
                        widget_config = widget.widget_config
                
                # Determine effective widget type
                effective_type = widget.widget_type
                if effective_type == "chart":
                    effective_type = (chart_data or {}).get("type") or getattr(widget.chart, "chart_type", None) or "table"
                
                widgets_data.append({
                    "id": widget.id,
                    "title": widget.title,
                    "widget_type": effective_type,
                    "chart_type": getattr(widget.chart, "chart_type", None),
                    "position_x": widget.position_x,
                    "position_y": widget.position_y,
                    "width": widget.width,
                    "height": widget.height,
                    "chart_data": chart_data,
                    "widget_config": widget_config
                })
            
            # 3. Fetch AI insights for all widgets in parallel (same as export-pdf)
            print(f"🧠 Fetching AI insights for widgets...")
            widget_insights = {}
            widgets_with_charts = [w for w in dashboard.widgets if w.chart_id]
            
            # Fetch the sender User object for RBAC permission checks
            user_stmt = select(User).where(User.id == sender_user_id)
            user_result = await db.execute(user_stmt)
            sender_user = user_result.scalar_one_or_none()
            
            async def fetch_insight_safe(widget):
                """Fetch insight with error handling, returns (widget_id, insight_text or None)"""
                try:
                    # sender_user may be None if user was deleted - skip insights in that case
                    if not sender_user:
                        return (widget.id, None)
                    insight_text = await get_widget_insight_text(
                        dashboard_id=dashboard_id,
                        widget_id=widget.id,
                        user=sender_user,
                        force_refresh=False  # Use cached insights if available
                    )
                    return (widget.id, insight_text)
                except Exception as e:
                    print(f"Error fetching insight for widget {widget.id}: {e}")
                    return (widget.id, None)
            
            if widgets_with_charts:
                results = await asyncio.gather(*[fetch_insight_safe(w) for w in widgets_with_charts])
                widget_insights = {wid: text for wid, text in results if text}
                print(f"✅ Fetched {len(widget_insights)} insights")

            dashboard_summary = await get_latest_dashboard_summary_markdown(
                db,
                dashboard_id=dashboard_id,
                user_id=sender_user_id,
            )
            if not dashboard_summary:
                dashboard_summary = dashboard.description or ""
            
            # 4. Generate PDF using EXISTING function with insights
            print(f"📊 Generating PDF with insights...")
            pdf_buffer = generate_pdf_from_widgets(
                widgets=widgets_data,
                dashboard_name=dashboard.name,
                widget_insights=widget_insights if widget_insights else None,
                appendix_sections=[("Dashboard Summary", dashboard_summary)] if dashboard_summary else None,
                include_all_table_rows=True,
                render_full_tables_in_appendix=True,
            )
            
            file_size_kb = round(pdf_buffer.getbuffer().nbytes / 1024, 2)
            print(f"✅ PDF generated successfully: {file_size_kb} KB")
            
            # 5. Send email
            print(f"📧 Sending email to {len(recipient_emails)} recipient(s)...")
            email_result = await send_dashboard_pdf_email(
                recipient_emails=recipient_emails,
                dashboard_name=dashboard.name,
                pdf_buffer=pdf_buffer,
                sender_name=sender_name,
                sender_email=sender_email,
                custom_message=custom_message,
                custom_subject=custom_subject
            )
            
            print(f"✅ Email sent successfully to: {', '.join(recipient_emails)}")
            print(f"📊 Task completed: {email_result}")
            
        except Exception as e:
            print(f"❌ Background task failed for dashboard {dashboard_id}: {str(e)}")
            # Optional: Send failure notification email to sender
            try:
                await send_failure_notification(sender_email, sender_name, dashboard_id, str(e))
            except:
                pass  # Fail silently if notification fails
        
        finally:
            await async_engine.dispose()
