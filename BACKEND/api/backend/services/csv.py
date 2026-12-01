"""
CSV generation service for reports.
"""
import csv
import json
from datetime import datetime
from io import StringIO

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.orm import selectinload

from config.settings import DB_USER, DB_PASSWORD, DB_HOST, DB_PORT, DB_NAME
from models import Report, ReportWidget


async def generate_report_csv(report_id: int, user_id: int, db: AsyncSession = None) -> tuple:
    """
    Generate CSV content for a report.
    
    Args:
        report_id: ID of the report
        user_id: ID of the user (for permission check)
        db: Optional existing AsyncSession (avoids creating new engine if provided)
    
    Returns:
        Tuple of (csv_content: str, report_name: str)
    
    Raises:
        HTTPException if report not found or unauthorized
    """
    async_engine = None
    should_dispose_engine = False
    
    # Only create new engine if no session provided (avoids redundant pool creation)
    if db is None:
        async_engine = create_async_engine(
            f"mysql+aiomysql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}",
            echo=False,
            pool_pre_ping=True
        )
        async_session_factory = async_sessionmaker(
            async_engine,
            class_=AsyncSession,
            expire_on_commit=False
        )
        should_dispose_engine = True
    
    try:
        # Use provided session or create new one
        if db is not None:
            # Fetch report with widgets
            result = await db.execute(
                select(Report)
                .options(selectinload(Report.widgets).selectinload(ReportWidget.chart))
                .where(Report.id == report_id)
            )
            report = result.scalar_one_or_none()
            
            if not report:
                raise HTTPException(status_code=404, detail="Report not found")
            
            if report.user_id != user_id:
                raise HTTPException(status_code=403, detail="Not authorized")
            
            return _generate_csv_content(report)
        else:
            async with async_session_factory() as session:
                result = await session.execute(
                    select(Report)
                    .options(selectinload(Report.widgets).selectinload(ReportWidget.chart))
                    .where(Report.id == report_id)
                )
                report = result.scalar_one_or_none()
                
                if not report:
                    raise HTTPException(status_code=404, detail="Report not found")
                
                if report.user_id != user_id:
                    raise HTTPException(status_code=403, detail="Not authorized")
                
                return _generate_csv_content(report)
            
    finally:
        if should_dispose_engine and async_engine:
            await async_engine.dispose()


def _generate_csv_content(report) -> tuple:
    """
    Generate CSV content from a report object.
    Extracted to reduce code duplication.
    """
    csv_buffer = StringIO()
    csv_writer = csv.writer(csv_buffer)
    
    # Add report header
    csv_writer.writerow([f"Report: {report.name}"])
    csv_writer.writerow([f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"])
    csv_writer.writerow([])  # Empty row for spacing
    
    # Sort widgets by position
    sorted_widgets = sorted(report.widgets, key=lambda w: w.position or 0)
    
    for widget in sorted_widgets:
        # Add widget title
        csv_writer.writerow([f"Widget: {widget.title}"])
        csv_writer.writerow([])
        
        chart_data = None
        if widget.chart and widget.chart.chart_data:
            try:
                chart_data = json.loads(widget.chart.chart_data)
            except (json.JSONDecodeError, TypeError):
                chart_data = widget.chart.chart_data
        
        # Extract tabular data from chart_data
        if chart_data and isinstance(chart_data, dict):
            if 'data' in chart_data:
                data = chart_data['data']
                
                if isinstance(data, list) and len(data) > 0:
                    if isinstance(data[0], dict):
                        # Write headers
                        headers = list(data[0].keys())
                        csv_writer.writerow(headers)
                        
                        # Write rows
                        for row in data:
                            csv_writer.writerow([row.get(h, '') for h in headers])
                    else:
                        # Simple list of values
                        csv_writer.writerow(['Value'])
                        for value in data:
                            csv_writer.writerow([value])
                elif isinstance(data, dict):
                    # Handle key-value pairs
                    csv_writer.writerow(['Key', 'Value'])
                    for key, value in data.items():
                        csv_writer.writerow([key, value])
            
            elif 'labels' in chart_data and 'datasets' in chart_data:
                labels = chart_data['labels']
                datasets = chart_data['datasets']
                
                headers = ['Label']
                for dataset in datasets:
                    dataset_label = dataset.get('label', 'Data')
                    headers.append(dataset_label)
                
                csv_writer.writerow(headers)
                
                for i, label in enumerate(labels):
                    row = [label]
                    for dataset in datasets:
                        data_values = dataset.get('data', [])
                        value = data_values[i] if i < len(data_values) else ''
                        row.append(value)
                    csv_writer.writerow(row)
            
            else:
                csv_writer.writerow(['Key', 'Value'])
                for key, value in chart_data.items():
                    if key not in ['type', 'options']:
                        csv_writer.writerow([key, value])
        else:
            csv_writer.writerow(['No data available for this widget'])
        
        # Add spacing between widgets
        csv_writer.writerow([])
        csv_writer.writerow([])
    
    csv_content = csv_buffer.getvalue()
    return csv_content, report.name
